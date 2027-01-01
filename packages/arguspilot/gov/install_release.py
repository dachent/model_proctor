#!/usr/bin/env python3
"""install_release — a release from a revision, its lock and its switch (S7a P6).

One order, and every step is one function so that the installer, `point` and
`confirm` ask the same ones (review 1, rulings 1-7):

  1. **export** the commit into `<gov>/releases/<rev>.partial`: the names come
     from `git ls-tree` and the hashes are taken **from the files that landed**,
     never from the archive's bytes;
  2. **compare the folder with the commit** (names and hashes) — a difference
     refuses and the partial folder stays for the next attempt;
  3. **rename** the complete partial folder to `<gov>/releases/<rev>`;
  4. **the runtime and the config**: a copy of the Python 3.10 runtime under
     `runtime/` (standard library only, no venv) and `config.json`, both in the
     manifest and under the lock;
  5. **lock** the folder (`scripts/lock_release.py`) and prove it: a write, a
     delete and a rename of a real release file, each refused; **only access
     denied (WinError 5) counts**, everything else is inconclusive and the lock
     is not claimed; the state (including the deny entries that existed before)
     is stored beside the release, in `<gov>/locks/<rev>.json`;
  6. **compare the folder with its manifest again** after the lock, then — and
     only then — **authorize** it: one `os.replace` of the release record
     (`<state>/authorized.json`) writes the release, its configuration and its
     store path together, and keeps the previous **confirmed** revision;
  7. **one tick from the new release**, through the definition's own command,
     started from a different folder, on a probe authorization; a tick that does
     not complete writes nothing and the command exits 4 (P4);
  8. **a schema change** runs on a copy beside the old store (LED-1 R24): the
     probe tick reads the copy, under a lock of its own, while the installer
     keeps the state root's mutex; only a completed tick replaces the record.
     The old store file is never moved, overwritten or deleted.

A repeat is not a failure: a complete and locked release whose record and store
are already in force says "installed" and runs nothing (K-4c); a partial folder
is checked again (names, hashes, runtime) and goes on where it stopped; a folder
that is neither (a foreign or changed tree) is refused. The release record is
only ever written through a temporary file and a replace.

The task definition names an absolute, quoted command — the release's own
interpreter, the release's own entry point, the release's own config — so a space
in the path cannot split it and no interpreter outside the lock is named. Nothing
here registers a scheduled task: that is S11f's act.

CLI (through the shipped installer, `scripts/install.py --governor-release`):
  python scripts/install.py --governor-release <rev> --gov-root <dir>
      [--repo-root <dir>] [--principal <acct>] [--runtime <dir>]
Exit: 0 installed and authorized (or already installed), 2 refused, 3 installed
but the lock is unproven (nothing authorized), 4 the new release's first tick did
not complete (the record in force is untouched).

Stdlib only, Python 3.10.
"""
import argparse
import hashlib
import io
import json
import os
import shutil
import subprocess
import sys
import tarfile
from pathlib import Path

_HERE = os.path.dirname(os.path.abspath(__file__))
_REPO = os.path.dirname(os.path.dirname(os.path.dirname(_HERE)))
for _path in (os.path.join(_REPO, "core"), _HERE):
    if _path not in sys.path:
        sys.path.insert(0, _path)

import gate_base  # noqa: E402
import interfaces as ifc  # noqa: E402
import paths as paths_module  # noqa: E402
import release as release_module  # noqa: E402
import state_service  # noqa: E402
import store_upgrade  # noqa: E402

INTERFACE = "Install"
MANIFEST_NAME = "release-manifest.json"
AUTHORIZED_NAME = "authorized.json"
RELEASES_DIR = "releases"
LOCKS_DIR = "locks"
BIN_DIR = "bin"
PARTIAL_SUFFIX = ".partial"
RUNTIME_DIR = "runtime"
CONFIG_NAME = "config.json"
#: The three proofs a lock record must carry, each `refused`: a boolean is not one.
LOCK_ATTEMPTS = ("write", "delete", "rename")
SCHEMA = release_module.SCHEMA
CHUNK = 64 * 1024
ENTRY = os.path.join("packages", "arguspilot", "gov", "tick.py")
#: The off-machine dead-man: a governor command with its own shipped definition.
DEADMAN_ENTRY = os.path.join("packages", "arguspilot", "gov", "deadman.py")
#: STO-1[4]: the folder the interpreter is told to read bytecode from. Nothing
#: writes it (`-B` stops writing), so every import compiles from its source —
#: a `__pycache__` entry planted beside a module is never read, even one whose
#: header matches the source it claims. One constant, in `core/py_start.py`.
import py_start as _py_start  # noqa: E402

NO_BYTECODE = _py_start.NO_BYTECODE
#: What a release carries besides the commit: the interpreter copy and the config.
RUNTIME_NAMES = ("python.exe", "pythonw.exe", "python310.dll", "python3.dll",
                 "vcruntime140.dll", "vcruntime140_1.dll", "Lib", "DLLs")
ACCESS_DENIED = 5


class InstallRefused(RuntimeError):
    """An install, a lock, a readiness check or a switch this module refuses."""

    def __init__(self, call, code, detail=None, record=None):
        self.call = call
        self.code = code
        self.detail = detail
        self.record = record
        super().__init__("%s refused (%s): %s" % (call, code, detail or ""))


def _stamp(at=None):
    return release_module.utc_now(at)


def _absolute(value, call, name):
    if value is None:
        raise InstallRefused(call, ifc.ARGUMENT_MISSING, "no %s" % name)
    text = os.fspath(value) if not isinstance(value, (int, float)) else None
    if not isinstance(text, str) or not text.strip():
        raise InstallRefused(call, ifc.ARGUMENT_MISSING,
                             "%s is text, not %r" % (name, type(value).__name__))
    if not os.path.isabs(text):
        raise InstallRefused(call, ifc.ARGUMENT_MISSING,
                             "%s %r is not an absolute path" % (name, text))
    return text


def _text(value, call, name, required=True):
    if not isinstance(value, str) or not value.strip():
        if required:
            raise InstallRefused(call, ifc.ARGUMENT_MISSING,
                                 "%s is text, not %r"
                                 % (name, type(value).__name__))
        return None
    return value


def _long(path):
    """The extended-length spelling: a release's runtime tree has deep paths."""
    text = os.path.abspath(str(path))
    prefix = chr(92) * 2 + "?" + chr(92)
    if os.name != "nt" or text.startswith(prefix):
        return str(path)
    return prefix + text


def _sha256(path):
    digest = hashlib.sha256()
    with open(_long(path), "rb") as stream:
        for block in iter(lambda: stream.read(CHUNK), b""):
            digest.update(block)
    return digest.hexdigest()


def _git(args, cwd):
    try:
        return subprocess.run(["git", "-c", "core.autocrlf=false"] + list(args),
                              cwd=str(cwd), capture_output=True)
    except OSError as exc:
        raise InstallRefused(
            "git", ifc.CHECK_REFUSED,
            "git cannot be run (%s): a release is cut from a commit and there is "
            "no other source" % (type(exc).__name__,)) from None


# -- the governor root -------------------------------------------------------
def gov_root(value):
    """The governor root this module may write, under `paths.get("gov")`."""
    root = Path(_absolute(value, "gov_root", "the governor root"))
    allowed = Path(os.path.realpath(str(paths_module.get("gov"))))
    canon = Path(os.path.realpath(str(root)))
    if canon != allowed and allowed not in canon.parents:
        raise InstallRefused(
            "gov_root", ifc.POLICY_REFUSED,
            "%s is not under the governor's root %s: a release is only written "
            "inside the tree the lock and the task are allowed to name"
            % (canon, allowed))
    return root


def _state(value, root):
    """The one state root: the one named, or `<gov-root>/state` (never a second)."""
    if value is None:
        return Path(root) / "state"
    return Path(_absolute(str(value), "state_root", "the state root"))


# -- 1. the export -----------------------------------------------------------
def resolve_revision(repo, revision):
    """The commit a revision names; a tag resolves, a path or a number never."""
    repo = _absolute(repo, "resolve_revision", "the repository")
    revision = _text(revision, "resolve_revision", "the revision")
    run = _git(["rev-parse", "--verify", "%s^{commit}" % (revision,)], repo)
    sha = (run.stdout or b"").decode("utf-8", "replace").strip()
    if run.returncode != 0 or len(sha) != 40:
        raise InstallRefused(
            "resolve_revision", ifc.POLICY_REFUSED,
            "%r is not a commit of %s: a release is cut from a revision, never "
            "from a working tree" % (revision, repo))
    return sha


def _committed(repo, sha):
    run = _git(["ls-tree", "-r", "-z", "--name-only", sha], repo)
    if run.returncode != 0:
        raise InstallRefused("export", ifc.SCHEMA_REFUSED,
                             "git ls-tree %s failed" % (sha,))
    text = (run.stdout or b"").decode("utf-8", "replace")
    return {name for name in text.split("\0") if name}


def _archive(repo, sha):
    run = _git(["archive", "--format=tar", sha], repo)
    if run.returncode != 0:
        raise InstallRefused(
            "export", ifc.SCHEMA_REFUSED,
            "git archive %s failed: %s"
            % (sha, (run.stderr or b"").decode("utf-8", "replace")[-300:]))
    return run.stdout


def _members(archive):
    """The commit's regular files and folders; a link or an odd path refuses."""
    safe = []
    try:
        with tarfile.open(fileobj=io.BytesIO(archive), mode="r:") as tar:
            for member in tar.getmembers():
                name = member.name.rstrip("/")
                if not name:
                    continue
                if member.isdir():
                    safe.append(member)
                    continue
                if not member.isreg():
                    raise InstallRefused(
                        "export", ifc.SCHEMA_REFUSED,
                        "%r is not a regular file; a release holds the commit's "
                        "files and nothing a link could point at" % (name,))
                if os.path.isabs(name) or ".." in Path(name).parts:
                    raise InstallRefused("export", ifc.SCHEMA_REFUSED,
                                         "%r is not a path inside the release"
                                         % (name,))
                safe.append(member)
    except (tarfile.TarError, OSError) as exc:
        raise InstallRefused("export", ifc.SCHEMA_REFUSED,
                             "the archive cannot be read (%s)"
                             % (type(exc).__name__,)) from None
    return safe


def export_into(repo, sha, folder):
    """Write the commit's files into `folder`, hashing them as they are written.

    One pass: the manifest's hashes and the compare with the commit read what the
    export already produced, so a 3,000-file release is not hashed again (P7).
    """
    folder.mkdir(parents=True, exist_ok=True)
    archive = _archive(repo, sha)
    hashes = {}
    with tarfile.open(fileobj=io.BytesIO(archive), mode="r:") as tar:
        for member in _members(archive):
            if member.isdir():
                (folder / member.name).mkdir(parents=True, exist_ok=True)
                continue
            source = tar.extractfile(member)
            if source is None:
                raise InstallRefused("export", ifc.SCHEMA_REFUSED,
                                     "%r has no content in the archive"
                                     % (member.name,))
            target = folder / member.name
            target.parent.mkdir(parents=True, exist_ok=True)
            digest = hashlib.sha256()
            with open(_long(target), "wb") as stream:
                while True:
                    block = source.read(CHUNK)
                    if not block:
                        break
                    digest.update(block)
                    stream.write(block)
            hashes[member.name] = digest.hexdigest()
    return {"folder": str(folder), "files": hashes,
            "counts": {"found": len(hashes)}}
def _landed(folder):
    """Every regular file under `folder`, relative to it, with its hash."""
    hashes = {}
    for dirpath, dirnames, filenames in os.walk(str(folder)):
        dirnames.sort()
        for name in sorted(filenames):
            path = Path(dirpath) / name
            if os.path.islink(str(path)):
                continue
            hashes[str(path.relative_to(folder)).replace(os.sep, "/")] = \
                _sha256(path)
    return hashes


def compare_with_commit(repo, sha, folder, landed=None):
    """The folder against the commit: names from ls-tree, hashes from the tree.

    `landed` is what the export produced, so the folder is not read again.
    """
    committed = _committed(repo, sha)
    landed = dict(landed) if landed is not None else _landed(folder)
    # the runtime and the config are the release's own, not the commit's
    extra_ok = {name for name in landed
                if name.startswith(RUNTIME_DIR + "/") or name == CONFIG_NAME
                or name == MANIFEST_NAME or name.startswith(LOCKS_DIR + "/")}
    landed_commit = {name for name in landed} - extra_ok
    missing = sorted(committed - landed_commit)
    extra = sorted(landed_commit - committed)
    run = _git(["ls-tree", "-r", sha], repo)
    changed = []
    for line in (run.stdout or b"").decode("utf-8", "replace").splitlines():
        meta, _, name = line.partition("\t")
        parts = meta.split()
        if len(parts) < 3 or parts[1] != "blob" or name not in landed_commit:
            continue
        if _blob_sha(folder / name) != parts[2]:
            changed.append(name)
    return {"ok": not missing and not extra and not changed,
            "revision": sha, "counts": {"found": len(committed),
                                        "read": len(landed_commit),
                                        "failed": len(missing)},
            "missing": missing, "extra": extra, "changed": sorted(changed)}


def _blob_sha(path):
    """git's own blob id of a file: sha1('blob <len>\\0' + bytes)."""
    data = Path(path).read_bytes()
    header = ("blob %d\0" % (len(data),)).encode("ascii")
    return hashlib.sha1(header + data).hexdigest()


# -- 4. the runtime and the config ------------------------------------------
def copy_runtime(source, folder, skip=("test", "idlelib", "tkinter",
                                      "turtledemo", "ensurepip")):
    """A copy of the interpreter under `runtime/`, hashed as it is written (P7).

    The parts the governor never imports are left out (`test`, `idlelib`,
    `tkinter`, `turtledemo`, `ensurepip`): the tick runs without them, and getting
    the hashes while copying saves reading the whole runtime twice.
    """
    source = Path(_absolute(str(source), "copy_runtime", "the runtime source"))
    target = Path(folder) / RUNTIME_DIR
    if not (source / "python.exe").is_file():
        raise InstallRefused("copy_runtime", ifc.ARGUMENT_MISSING,
                             "%s holds no python.exe" % (source,))
    target.mkdir(parents=True, exist_ok=True)
    hashes = {}
    copied = 0
    for name in RUNTIME_NAMES:
        origin = source / name
        if origin.is_dir():
            for dirpath, dirnames, filenames in os.walk(str(origin)):
                dirnames[:] = sorted(d for d in dirnames if d not in skip)
                for filename in sorted(filenames):
                    here = Path(dirpath) / filename
                    if os.path.islink(str(here)):
                        continue
                    relative = "runtime/" + os.path.relpath(str(here),
                                                           str(source))
                    where = Path(folder) / relative
                    where.parent.mkdir(parents=True, exist_ok=True)
                    with open(_long(here), "rb") as stream:
                        data = stream.read()
                    with open(_long(where), "wb") as stream:
                        stream.write(data)
                    hashes[relative.replace(os.sep, "/")] = hashlib.sha256(
                        data).hexdigest()
                    copied += 1
        elif origin.is_file():
            data = Path(origin).read_bytes()
            (target / name).write_bytes(data)
            hashes[("runtime/" + name)] = hashlib.sha256(data).hexdigest()
            copied += 1
    if not (target / "python.exe").is_file():
        raise InstallRefused("copy_runtime", ifc.CHECK_REFUSED,
                             "the runtime copy holds no python.exe")
    return {"runtime": str(target), "files": copied, "hashes": hashes,
            "source": str(source)}
#: The governor settings an owner sets at install (each one is the tick's own key).
SETTINGS = ("targets", "page_ticket", "heartbeat_ticket", "roster", "cap",
            "policy", "installed", "seats", "anchor_issue",
            "anchor_author", "repo_checkout")


def config_path(root):
    """The governor's configuration: `<gov-root>/config.json`, beside the releases.

    STO-1 R9/R21 lock the release files (code, interpreter, venv) against write,
    delete and rename; the configuration is not one of them — the owner edits it
    after the install, and a file inside the release could be neither edited nor
    changed without breaking the manifest. So it stands one level up, in the
    governor's root, and the task's `--config` names it there.
    """
    return Path(root) / CONFIG_NAME


def config_body(root, folder, at=None, family="kimi-code",
                project=None, credentials=None, transports=None,
                settings=None, state_root=None, tracker=None):
    """The governor's configuration as an object; nothing is written here.

    `folder` is the release it names. `state_root` is where the init record, the
    store, the spool and the session records live: **one** state root, the one
    `arguspilot init --state` was run on, so `db` is `<state-root>/control.db` in
    the install as in the document and in `init`. Absent, it is
    `<gov-root>/state`.
    """
    root = Path(root)
    adapters = family
    if family != "fake":
        block = {"family": family}
        if project is not None:
            path = Path(project).absolute()
            try:
                raw = path.read_bytes()
            except OSError as exc:
                raise InstallRefused(
                    "write_config", ifc.ARGUMENT_MISSING,
                    "the project's config cannot be read (%s)"
                    % type(exc).__name__) from None
            # the top-level key is the one `gov/wiring.py` and the family both
            # read: one project, one name in the configuration
            body_project = (str(path), hashlib.sha256(raw).hexdigest())
        block.update(_credential_block(credentials))
        block.update(_transport_block(transports))
        # r24 (13): the tracker's own names, and the profile they name must be in
        # the machine's mapping the credentials file stated
        profiles = (block.get("credential_profiles") or {})
        block.update(_tracker_block(tracker, profiles))
        adapters = block
    body = {"db": str(_state(state_root, root) / "control.db"),
            "spool": str(_state(state_root, root) / "spool"),
            "state": str(_state(state_root, root)),
            "custody": str(root / "custody"),
            "gov": str(root), "sessions": str(_state(state_root, root) / "sessions"),
            "manifest": str(Path(folder) / MANIFEST_NAME),
            # LED-1 R24: the release record this start reads — release,
            # configuration and store in one file — stands beside the store it
            # names, where every command given only a state root finds it.
            "authorized": str(_state(state_root, root) / AUTHORIZED_NAME),
            # the host adapter family the tick wires; the release's own config
            "adapters": adapters}
    body.update(_settings_block(settings))
    if family != "fake" and project is not None:
        body["project"], body["project_sha256"] = body_project
    return body


def write_config(root, folder, at=None, family="kimi-code",
                 project=None, credentials=None, transports=None,
                 settings=None, state_root=None, tracker=None):
    """The governor's configuration; `folder` is the release it names.

    The file is written at `config_path(root)` — the governor's root, beside the
    release folder and outside its lock — and names the release it was built for.

    `state_root` is where the init record, the store, the spool and the session
    records live: **one** state root, the one `arguspilot init --state` was run
    on, so `db` is `<state-root>/control.db` in the install as in the document
    and in `init`. Absent, it is `<gov-root>/state`.

    `project` is the project's own config file (CFG-1): the block names it **and**
    the SHA-256 of the bytes that were accepted, so a later lane-written file is
    refused at start rather than becoming the rule set. `credentials` is the
    machine-local mapping -- the profile's name and the argv lists that print each
    credential (a dict, or a file holding one) -- copied in as names and commands,
    never a value. `transports` names this machine's transports (`module:attr`),
    the same keys an owner may write into the file.
    """
    root = Path(root)
    body = config_body(root, folder, at=at, family=family, project=project,
                       credentials=credentials, transports=transports,
                       settings=settings, state_root=state_root, tracker=tracker)
    _make_state_dirs(body)
    _record_store_point("write_config", body["db"], folder)
    where = config_path(root)
    where.parent.mkdir(parents=True, exist_ok=True)
    temporal = where.with_suffix(".json.tmp")
    try:
        temporal.write_text(json.dumps(body, indent=2, sort_keys=True) + chr(10),
                            encoding="utf-8")
        os.replace(str(temporal), str(where))
    except OSError as exc:
        try:
            temporal.unlink()
        except OSError:
            pass
        raise InstallRefused("write_config", "write_failed",
                             "%s: %s" % (type(exc).__name__, exc)) from None
    return str(where)


def _make_state_dirs(body):
    for key in ("db", "spool", "state", "custody", "sessions"):
        Path(body[key]).parent.mkdir(parents=True, exist_ok=True)
        if key != "db":
            Path(body[key]).mkdir(parents=True, exist_ok=True)


def _record_store_point(call, db, folder):
    """A store of an earlier schema is not opened here; a newer one is refused."""
    found = _store_step(call, lambda: store_upgrade.version(db), None)
    target = store_upgrade.target_version()
    if found is not None and found > target:
        raise InstallRefused(
            call, "schema_newer",
            "%s is at schema version %d; this code writes %d, so only the "
            "newer release can carry it" % (db, found, target))
    if found is None or found >= target:
        _record_no_incident_source(db, folder)


def _record_no_incident_source(db, folder):
    """Open `db` (a fresh one is created) and record that nothing was imported.

    A fresh store is "unmigrated" and the gate refuses every outbound write from
    it. The installer runs as the owner (S7a), so it records the one fact a
    machine with no incidents.json has to state: there was nothing to import.
    """
    import state_schema
    try:
        store = state_schema.open_control(db, create=True)
    except Exception as exc:                   # noqa: BLE001 - one named refusal
        raise InstallRefused(
            "write_config", getattr(exc, "code", None) or ifc.SCHEMA_REFUSED,
            "%s cannot be opened as this code's store (%s: %s)"
            % (db, type(exc).__name__, str(exc)[:300])) from None
    try:
        import incidents_migrate
        import incidents_store as incidents_store_module
        try:
            incidents_migrate.import_no_source(
                store, actor="installer",
                source_id="install:" + Path(folder).name, role="owner",
                reason="a release is installed; no JSON incident store existed")
        except incidents_store_module.ImportAlreadyDone:
            # an upgrade over the same root: the store already carries its one
            # record, and the second release must not need a second import
            pass
        except Exception as exc:               # noqa: BLE001 - one named refusal
            raise InstallRefused(
                "write_config",
                getattr(exc, "code", None) or ifc.SCHEMA_REFUSED,
                "the store's incident import could not be recorded (%s): %s; a "
                "JSON store that exists is imported by `python "
                "core/incidents_migrate.py` (import_json) instead of declared "
                "absent" % (type(exc).__name__, str(exc)[:300])) from None
    finally:
        store.close()


def _settings_block(value):
    """The governor settings an owner sets, by the tick's own key."""
    if value is None:
        return {}
    body = value
    if isinstance(value, (str, Path)):
        try:
            body = json.loads(Path(value).read_text(encoding="utf-8-sig"))
        except (OSError, ValueError) as exc:
            raise InstallRefused(
                "write_config", ifc.ARGUMENT_MISSING,
                "the settings cannot be read (%s)" % type(exc).__name__) from None
    if not isinstance(body, dict):
        raise InstallRefused("write_config", ifc.ARGUMENT_MISSING,
                             "settings is an object")
    unknown = sorted(set(body) - set(SETTINGS))
    if unknown:
        raise InstallRefused(
            "write_config", ifc.REQUEST_INVALID,
            "unknown setting(s) %s; the installer writes %s"
            % (unknown, list(SETTINGS)))
    return dict(body)


def _credential_block(value):
    """The profile's name and the commands that print each credential, as names."""
    if value is None:
        return {}
    body = value
    if isinstance(value, (str, Path)):
        try:
            body = json.loads(Path(value).read_text(encoding="utf-8-sig"))
        except (OSError, ValueError) as exc:
            raise InstallRefused(
                "write_config", ifc.ARGUMENT_MISSING,
                "the credential mapping cannot be read (%s)"
                % type(exc).__name__) from None
    if not isinstance(body, dict):
        raise InstallRefused("write_config", ifc.ARGUMENT_MISSING,
                             "the credential mapping is an object")
    out = {}
    profile = body.get("profile")
    if profile is not None:
        if not isinstance(profile, str) or not profile.strip():
            raise InstallRefused("write_config", ifc.ARGUMENT_MISSING,
                                 "profile is a name")
        out["credential_profile"] = profile.strip()
    profiles = body.get("profiles") or {}
    if not isinstance(profiles, dict):
        raise InstallRefused("write_config", ifc.ARGUMENT_MISSING,
                             "profiles maps a name to an argv list")
    checked = {}
    for name, argv in profiles.items():
        if not isinstance(name, str) or not name.strip():
            raise InstallRefused("write_config", ifc.ARGUMENT_MISSING,
                                 "a profile's name is text")
        if isinstance(argv, str) or not isinstance(argv, (list, tuple))                 or not argv or any(not isinstance(part, str) or not part
                                   for part in argv):
            raise InstallRefused(
                "write_config", ifc.ARGUMENT_MISSING,
                "profiles[%r] is an argv list of non-empty texts" % (name,))
        checked[name] = list(argv)
    if checked:
        out["credential_profiles"] = checked
    tracker_profile = body.get("tracker_profile")
    if tracker_profile is not None:
        if not isinstance(tracker_profile, str) or not tracker_profile.strip():
            raise InstallRefused("write_config", ifc.ARGUMENT_MISSING,
                                 "tracker_profile is a name")
        out["tracker_credential_profile"] = tracker_profile.strip()
        if checked and out["tracker_credential_profile"] not in checked:
            raise InstallRefused(
                "write_config", ifc.ARGUMENT_MISSING,
                "tracker_credential_profile %r is named and the mapping holds no "
                "command for it" % (out["tracker_credential_profile"],))
    if out.get("credential_profile") and             out["credential_profile"] not in checked:
        raise InstallRefused(
            "write_config", ifc.ARGUMENT_MISSING,
            "the profile %r is named and the mapping holds no command for it"
            % (out["credential_profile"],))
    return out


#: The tracker's family names (r24 13): names, never a value.
TRACKER_NAMES = ("tracker_site", "tracker_account",
                 "tracker_credential_profile", "tracker_cloud_id",
                 "tracker_owner_account")


def _tracker_block(value, profiles=None):
    """The tracker's own names, from the file the installer is given.

    `tracker_site` is `https://<label>.atlassian.net`; `tracker_account` the API
    account's e-mail; `tracker_credential_profile` a name the machine's mapping
    holds a command for; `tracker_cloud_id` optional (the automation API).
    """
    if value is None:
        return {}
    body = value
    if isinstance(value, (str, Path)):
        try:
            body = json.loads(Path(value).read_text(encoding="utf-8-sig"))
        except (OSError, ValueError) as exc:
            raise InstallRefused(
                "write_config", ifc.ARGUMENT_MISSING,
                "the tracker names cannot be read (%s)"
                % type(exc).__name__) from None
    if not isinstance(body, dict):
        raise InstallRefused("write_config", ifc.ARGUMENT_MISSING,
                             "the tracker names are an object")
    unknown = sorted(set(body) - set(TRACKER_NAMES))
    if unknown:
        raise InstallRefused("write_config", ifc.REQUEST_INVALID,
                             "unknown tracker key(s) %s" % unknown)
    import re as _re
    out = {}
    for name, one in body.items():
        if not isinstance(one, str) or not one.strip():
            raise InstallRefused("write_config", ifc.ARGUMENT_MISSING,
                                 "%s is a non-empty name" % name)
        out[name] = one.strip()
    site = out.get("tracker_site")
    if site and not _re.fullmatch(
            r"https://[A-Za-z0-9][A-Za-z0-9-]*\.atlassian\.net", site):
        raise InstallRefused(
            "write_config", ifc.REQUEST_INVALID,
            "tracker_site is https://<label>.atlassian.net exactly")
    profile = out.get("tracker_credential_profile")
    if profile and profiles is not None and profile not in profiles:
        raise InstallRefused(
            "write_config", ifc.ARGUMENT_MISSING,
            "tracker_credential_profile %r is not in the machine's mapping %s"
            % (profile, sorted(profiles)))
    return out


def _transport_block(value):
    """This machine's transports, by the keys the family block reads."""
    if value is None:
        return {}
    body = value
    if isinstance(value, (str, Path)):
        try:
            body = json.loads(Path(value).read_text(encoding="utf-8-sig"))
        except (OSError, ValueError) as exc:
            raise InstallRefused(
                "write_config", ifc.ARGUMENT_MISSING,
                "the transport names cannot be read (%s)"
                % type(exc).__name__) from None
    if not isinstance(body, dict):
        raise InstallRefused("write_config", ifc.ARGUMENT_MISSING,
                             "the transport names are an object")
    allowed = ("code_transport", "session_transport")
    if "tracker_transport" in body:
        # r24 (13): the tracker's transport is the shipped REST v3 one, and a
        # factory is refused in production (`jira_adapter`'s own guard), so the
        # installer names that refusal rather than writing a dead key
        raise InstallRefused(
            "write_config", ifc.REQUEST_INVALID,
            "tracker_transport is refused: the tracker speaks Jira Cloud REST "
            "v3 through the shipped transport; name tracker_site, "
            "tracker_account and tracker_credential_profile instead")
    unknown = sorted(set(body) - set(allowed))
    if unknown:
        raise InstallRefused("write_config", ifc.REQUEST_INVALID,
                             "unknown transport key(s) %s" % unknown)
    for name, value in body.items():
        if not isinstance(value, str) or ":" not in value:
            raise InstallRefused("write_config", ifc.ARGUMENT_MISSING,
                                 "%s is a module:attr name" % name)
    return dict(body)


def _task_config(folder):
    """The config a release's task names: the pointer's, else the legacy names.

    AJ-4: after a schema change the configuration in force is the one the
    release record names (`config.<sha>.<key>.json`), not `<gov>/config.json`,
    which is the first install's file and names the old store. A caller that
    names no configuration gets the record's own.
    """
    folder = Path(folder)
    root = Path(folder.parent.parent)
    body = _pointer(_state(None, root))
    if body is not None and isinstance(body.get("config"), str) \
            and body["config"].strip():
        return Path(body["config"])
    beside = config_path(root)
    inside = folder / CONFIG_NAME
    return beside if beside.is_file() or not inside.is_file() else inside


def _pointer_config(state_home, fallback):
    """The configuration the record now names, for a definition written after it."""
    try:
        body = _pointer(Path(state_home))
    except InstallRefused:
        return fallback
    named = (body or {}).get("config")
    return named if isinstance(named, str) and named.strip() else fallback


def task_definition(folder, principal=None, interval="PT1M", count=999,
                    config=None):
    """The task that starts the release's own interpreter on its own entry point.

    Absolute, quoted, and no interpreter outside the release: the command is
    `"<release>/runtime/python.exe" -X pycache_prefix="<release>/<NO_BYTECODE>"
    -B "<release>/packages/.../tick.py" --config "<gov-root>/config.json"`, with
    the release as the working folder. The config is the one the release record
    names (AJ-4), and without a record the owner's file beside the release
    (STO-1: the release folder is locked, the config is not); `config` names
    another one for a fixture that builds the pair itself.

    The pycache prefix is STO-1[4]'s half of the start: `-B` stops the
    interpreter *writing* bytecode, not reading it, and a `__pycache__` entry
    planted beside a module is read when its header matches the source (magic,
    mtime, size) — so an agent able to write a governed root could run code in
    the process that holds the owner's credential. The prefix names a folder
    under the release that nothing writes (with `-B` nothing is written there),
    so every import is compiled from the source the manifest hashed.
    """
    folder = Path(_absolute(str(folder), "task_definition", "the release folder"))
    python = folder / RUNTIME_DIR / "python.exe"
    entry = folder / ENTRY
    config = Path(_absolute(str(config), "task_definition",
                            "the release's configuration")) \
        if config is not None else _task_config(folder)
    for path, what in ((python, "the release's interpreter"),
                       (entry, "the release's entry point"),
                       (config, "the release's configuration, which the owner "
                                "edits and no lock holds")):
        if not path.is_file():
            raise InstallRefused("task_definition", ifc.ARGUMENT_MISSING,
                                 "%s is not there: %s" % (what, path))
    prefix = folder / NO_BYTECODE
    import py_start
    argv = py_start.start(python, entry, ["--config", config, "--once"],
                          root=folder)
    arguments = '-X pycache_prefix="%s" -B "%s" --config "%s"' % (
        prefix, entry, config)
    return {"schema": "bvh.task/1", "registered": False, "action": "python",
            "command": str(python), "arguments": arguments,
            "argv": argv,
            "working_directory": str(folder), "principal": principal,
            "environment": {}, "bytecode_off": True,
            "settings": {"restart_on_failure": {"interval": interval,
                                                "count": int(count)},
                         "multiple_instances": "IgnoreNew",
                         "execution_time_limit": "PT0S",
                         "start_when_available": True,
                         "disallow_start_if_on_batteries": False,
                         "stop_if_going_on_batteries": False},
            "triggers": [{"kind": "logon"},
                         {"kind": "repetition", "interval": interval,
                          "forever": True}],
            "detail": ("the tick loops; RestartOnFailure and the repetition "
                       "trigger restart it after it exits, whichever way it "
                       "left; no bytecode is written or read (STO-1)")}


def deadman_definition(folder, principal=None, interval="PT5M", config=None):
    """The task that starts the off-machine dead-man from the release.

    The command is the same shape as the tick's (`deadman.py --config …`), built
    by the same `py_start.start`: it reads the beat and the owner's credential,
    so a `__pycache__` entry planted beside anything it imports would run in
    that process (STO-1[4]). Built and compared, never registered here: the
    off-machine task is the owner's (GOV-1 S7a).
    """
    folder = Path(_absolute(str(folder), "deadman_definition",
                            "the release folder"))
    python = folder / RUNTIME_DIR / "python.exe"
    entry = folder / DEADMAN_ENTRY
    config = Path(_absolute(str(config), "deadman_definition",
                            "the release's configuration")) \
        if config is not None else _task_config(folder)
    for path, what in ((python, "the release's interpreter"),
                       (entry, "the dead-man's entry point"),
                       (config, "the release's configuration, which the owner "
                                "edits and no lock holds")):
        if not path.is_file():
            raise InstallRefused("deadman_definition", ifc.ARGUMENT_MISSING,
                                 "%s is not there: %s" % (what, path))
    import py_start
    argv = py_start.start(python, entry, ["--config", config], root=folder)
    arguments = '-X pycache_prefix="%s" -B "%s" --config "%s"' % (
        folder / NO_BYTECODE, entry, config)
    return {"schema": "bvh.task/1", "registered": False, "action": "python",
            "command": str(python), "arguments": arguments, "argv": argv,
            "working_directory": str(folder), "principal": principal,
            "environment": {}, "bytecode_off": True,
            "settings": {"multiple_instances": "IgnoreNew",
                         "execution_time_limit": "PT0S",
                         "start_when_available": True,
                         "disallow_start_if_on_batteries": False,
                         "stop_if_going_on_batteries": False},
            "triggers": [{"kind": "repetition", "interval": interval,
                          "forever": True}],
            "detail": ("the off-machine dead-man: every interval it reads the "
                       "beat ticket and pages once per episode; no bytecode is "
                       "written or read (STO-1)")}


# -- 5. the lock -------------------------------------------------------------
def _lock_module():
    import importlib.util
    path = os.path.join(_REPO, "scripts", "lock_release.py")
    if not os.path.isfile(path):
        raise InstallRefused("lock", ifc.CHECK_REFUSED,
                             "the release lock script is not beside this module")
    spec = importlib.util.spec_from_file_location("_install_lock_release", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _release_file(folder, sample=None):
    if sample is not None:
        return Path(sample)
    for name in sorted(_landed(Path(folder))):
        if name != MANIFEST_NAME and not name.startswith(RUNTIME_DIR + "/"):
            return Path(folder) / name
    raise InstallRefused("justify_lock", ifc.ARGUMENT_MISSING,
                         "%s holds no release file to probe" % (folder,))


def _attempt(action):
    """One attempted operation: refused (access denied), possible, or unknown."""
    try:
        action()
    except PermissionError as exc:
        winerror = getattr(exc, "winerror", None)
        if winerror == ACCESS_DENIED or (winerror is None
                                         and getattr(exc, "errno", None) == 13):
            return "refused", "access denied: %s" % (exc,)
        return ("unknown",
                "refused for another reason (%r), which is not access denied: %s"
                % (winerror, exc))
    except OSError as exc:
        if getattr(exc, "winerror", None) == ACCESS_DENIED or \
                getattr(exc, "errno", None) == 13:
            return "refused", "access denied: %s" % (exc,)
        return "unknown", "not access denied (%s): %s" % (type(exc).__name__, exc)
    except Exception as exc:                                 # noqa: BLE001
        return "unknown", "%s: %s" % (type(exc).__name__, exc)
    return "possible", "the operation succeeded"


def justify_lock(folder, sample=None, at=None):
    """A write, a delete and a rename on one release file; the file is put back.

    A success is undone byte for byte and the file is re-hashed; a put-back that
    cannot be confirmed refuses the install. Only access denied counts.
    """
    folder = Path(_absolute(str(folder), "justify_lock", "the release folder"))
    target = _release_file(folder, sample)
    try:
        original = target.read_bytes()
    except OSError as exc:
        raise InstallRefused("justify_lock", ifc.CHECK_REFUSED,
                             "%s cannot be read (%s)"
                             % (target, type(exc).__name__)) from None
    record = {"sample": str(target), "at": _stamp(at)}

    def write():
        with open(str(target), "ab") as stream:
            stream.write(b"")

    outcome, detail = _attempt(write)
    record["write"], record["write_detail"] = outcome, detail

    outcome, detail = _attempt(lambda: target.unlink())
    record["delete"], record["delete_detail"] = outcome, detail
    if outcome == "possible":
        _put_back(target, original, "delete")

    renamed = target.with_name(target.name + ".lock-probe")
    outcome, detail = _attempt(lambda: os.replace(str(target), str(renamed)))
    record["rename"], record["rename_detail"] = outcome, detail
    if outcome == "possible":
        try:
            os.replace(str(renamed), str(target))
        except OSError as exc:
            raise InstallRefused(
                "justify_lock", ifc.CHECK_REFUSED,
                "the rename succeeded and %s could not be moved back (%s)"
                % (target, type(exc).__name__)) from None

    if target.is_file() and target.read_bytes() != original:
        raise InstallRefused("justify_lock", ifc.CHECK_REFUSED,
                             "the probe changed %s; a proof that damages the "
                             "release is no proof" % (target,))
    record["locked"] = all(record[key] == "refused"
                           for key in ("write", "delete", "rename"))
    return record


def _put_back(target, original, operation):
    try:
        target.write_bytes(original)
    except OSError as exc:
        raise InstallRefused(
            "justify_lock", ifc.CHECK_REFUSED,
            "the %s succeeded and %s could not be put back (%s); the release is "
            "not usable until it is" % (operation, target,
                                        type(exc).__name__)) from None


def lock_state_path(root, revision):
    return Path(root) / LOCKS_DIR / ("%s.json" % (revision,))


def lock_release(root, folder, revision, principal=None, at=None):
    """Apply the lock, prove it on three attempts, and store the state beside it."""
    root = gov_root(root)
    folder = _absolute(str(folder), "lock_release", "the release folder")
    module = _lock_module()
    applied = module.set_lock(folder, principal)
    proof = justify_lock(folder, at=at)
    record = {"folder": folder, "revision": revision,
              "principal": applied.get("principal"),
              "acl_applied": bool(applied.get("acl_applied")),
              "acl_detail": applied.get("detail") or "",
              # 56: the script's own verdict, both tries (the login's write and
              # the OWNER RIGHTS file's) — the receipt and the script agree.
              # 57: an answer with no verdict is NOT set: only a module that
              # says `set: true` counts.
              "set": bool(applied.get("set", False)),
              "set_reason": applied.get("reason") or "",
              "targets": len(applied.get("targets") or {}),
              "previous": applied.get("previous") or {},
              "attempts": {key: proof[key]
                           for key in ("write", "delete", "rename")},
              "detail": {key: proof[key + "_detail"]
                         for key in ("write", "delete", "rename")},
              "at": proof["at"]}
    record["locked"] = (bool(record["acl_applied"]) and proof["locked"]
                        and record["set"])
    if applied.get("error"):
        record["locked"] = False
        record["acl_detail"] = "the lock was not applied: %s" % (applied["error"],)
    store_lock_state(root, revision, record)
    return record


def store_lock_state(root, revision, record):
    """The lock record beside the release; a fixture's stub writes one too."""
    target = lock_state_path(root, revision)
    target.parent.mkdir(parents=True, exist_ok=True)
    temporal = target.with_suffix(".json.tmp")
    temporal.write_text(json.dumps(record, indent=2, sort_keys=True) + "\n",
                        encoding="utf-8")
    os.replace(str(temporal), str(target))
    return str(target)


def lock_state(root, revision):
    """The stored lock record, or None; an unreadable one refuses.

    A file that is JSON but not an object is refused by name (S3-N5 r12): a
    record that cannot be a record is `schema_refused`, never an AttributeError
    out of the first `.get`.
    """
    path = lock_state_path(root, revision)
    if not path.exists():
        return None
    try:
        body = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise InstallRefused("lock_state", ifc.SCHEMA_REFUSED,
                             "%s cannot be read (%s)"
                             % (path, type(exc).__name__)) from None
    if not isinstance(body, dict):
        raise InstallRefused(
            "lock_state", ifc.SCHEMA_REFUSED,
            "%s is not a lock record: a JSON %s, not an object"
            % (path, type(body).__name__))
    return body


def lock_proof(state, revision=None):
    """(ok, why): the record proves the three attempts, each refused.

    `locked: true` alone is not a proof (S3-N5 r12): the record must carry a
    `write`, a `delete` and a `rename`, each `refused`. A record without them was
    written by an installer that never proved the lock — one made before the
    record carried the attempts — and the way out is named: run the installer
    again for that revision; it repeats at the lock step and writes a proving
    record. Everything that authorizes on the record asks this one function.
    """
    if not isinstance(state, dict):
        raise InstallRefused(
            "lock_state", ifc.SCHEMA_REFUSED,
            "%s is not a lock record: %s, not an object"
            % (revision or "the lock record", type(state).__name__))
    attempts = state.get("attempts")
    if not isinstance(attempts, dict) or sorted(attempts) != sorted(LOCK_ATTEMPTS):
        return False, (
            "lock: not proven (the record carries no write, delete and rename "
            "attempts: %r); an install made before the record carried them is "
            "re-proven by running the installer again for this revision — it "
            "repeats at the lock step" % (attempts,))
    unrefused = {name: attempts.get(name) for name in LOCK_ATTEMPTS
                 if attempts.get(name) != "refused"}
    if state.get("locked") is not True or unrefused:
        return False, "lock: not proven (%s)" % (unrefused or attempts,)
    return True, ""


def unlock_release(folder, previous=None, principal=None):
    module = _lock_module()
    return module.remove_lock(_absolute(str(folder), "unlock_release",
                                        "the release folder"),
                              principal, previous)


# -- readiness, the one gate `point` and `confirm` ask ----------------------
def compare_manifest(manifest, folder):
    """The manifest against what is on disk, extra files included (P3).

    `gov/release.py` reads the manifest; this comparison is the installer's own
    because a full release holds the runtime's deep tree and only the long-path
    spelling can open it (CTL-2's `\?\` rule). An extra file is named as well:
    a locked folder holds only what was installed, and a file added while the
    release was being locked is a way to run code nobody reviewed (P3).
    """
    folder = Path(folder)
    counts = {"found": 0, "read": 0, "failed": 0}
    changed, missing, failed, seen = [], [], [], []
    started = __import__("time").perf_counter_ns()
    for name in sorted(manifest["files"]):
        counts["found"] += 1
        path = folder / name
        try:
            actual = _sha256(path)
        except FileNotFoundError:
            counts["failed"] += 1
            missing.append(name)
            continue
        except OSError as exc:
            counts["failed"] += 1
            failed.append("%s (%s)" % (name, type(exc).__name__))
            continue
        counts["read"] += 1
        seen.append((name, actual))
        if actual != manifest["files"][name]:
            changed.append(name)
    extra = sorted(name for name in _landed(folder)
                   if name not in manifest["files"] and name != MANIFEST_NAME)
    elapsed = __import__("time").perf_counter_ns() - started
    ok = (counts["failed"] == 0 and counts["read"] == counts["found"]
          and not changed and not missing and not extra)
    return release_module.Comparison(str(manifest["revision"]), ok,
                                     tuple(changed), tuple(missing),
                                     tuple(failed), counts, int(elapsed),
                                     release_module.utc_now(), tuple(extra),
                                     tuple(seen), True)
def _tries(entries):
    """How many tries the untried paths of a probe record took (its own words)."""
    seen = [one.get("tries") for one in (entries.get("untried") or ())
            if isinstance(one, dict) and one.get("tries")]
    return max(seen) if seen else 1


def readiness(root, revision):
    """A release that may be authorized: complete, matching its manifest, locked."""
    root = gov_root(root)
    revision = _text(revision, "readiness", "the revision")
    folder = Path(root) / RELEASES_DIR / revision
    why = []
    if not folder.is_dir():
        why.append("no release folder at %s" % (folder,))
    manifest = folder / MANIFEST_NAME
    body = None
    if not manifest.is_file():
        why.append("no %s" % (MANIFEST_NAME,))
    else:
        try:
            body = release_module.read_manifest(str(manifest))
        except release_module.ReleaseRefused as exc:
            why.append("the manifest is not readable: %s" % (exc.detail or exc.code,))
    if body is not None:
        if body.get("revision") != revision:
            why.append("the manifest names %r, not the release" % (body.get("revision"),))
        comparison = compare_manifest(body, folder)
        if not comparison.ok:
            why.append("the folder does not match its manifest (changed %d, "
                       "missing %d, unreadable %d)"
                       % (len(comparison.changed), len(comparison.missing),
                          len(comparison.failed)))
        runtime = folder / RUNTIME_DIR / "python.exe"
        if not runtime.is_file():
            why.append("no interpreter under %s/" % (RUNTIME_DIR,))
    state = lock_state(root, revision)
    if state is None:
        why.append("lock: no record beside the release")
    else:
        proven, lock_why = lock_proof(state)
        if not proven:
            why.append(lock_why)
    # jc-7 (1): the record is history. The manifest hashes contents, so an ACL
    # grant on one file leaves every hash matching; only a fresh probe of the
    # release sees the right that came back. Every start, every file and folder.
    if folder.is_dir():
        try:
            module = _lock_module()
            probed = module.probe_lock(str(folder))
            decision = module.decide_lock(dict(probed))
        except (InstallRefused, release_module.ReleaseRefused) as exc:
            why.append("lock: the release cannot be probed (%s)"
                       % (getattr(exc, "detail", None) or exc,))
        except Exception as exc:                       # noqa: BLE001 - named
            why.append("lock: the release cannot be probed (%s: %s)"
                       % (type(exc).__name__, exc))
        else:
            entries = decision["entries"]
            if not decision["set"]:
                if entries.get("allowed_count"):
                    why.append("lock: the write right came back after the lock: %s"
                               % (decision.get("reason") or "not proven"))
                elif entries.get("untried_count"):
                    # a file held for a moment is not the owner's word given
                    # back, and the two need different words (jc-7 r24)
                    why.append("lock: not proven (%s; tried %d time(s))"
                               % (decision.get("reason") or "not proven",
                                  _tries(entries)))
                else:
                    why.append("lock: not proven (%s)"
                               % (decision.get("reason") or "not proven"))
            state = dict(state or {}, **{"reproved": {
                "set": decision["set"], "reason": decision.get("reason") or "",
                "entries": {key: decision["entries"].get(key)
                            for key in ("probed", "folders", "files", "refused",
                                        "allowed", "allowed_count", "untried",
                                        "untried_count")}}})
    if body is not None:
        comparison = compare_manifest(body, folder)
        if not comparison.ok and comparison.extra:
            why.append("the folder holds files no manifest names: %s"
                       % (list(comparison.extra)[:5],))
    return {"ready": not why, "revision": revision, "folder": str(folder),
            "why": why, "lock": state}


# -- 6/7. the install, the switch, the first tick ---------------------------
def _state_home(root, state_root=None):
    """The state root this run is bound to: the caller's, or `<gov>/state`."""
    if state_root is not None:
        return Path(state_root)
    return Path(_state(None, gov_root(root)))


def _pointer(state_home):
    """The release record in force at a state root, or None; broken refuses."""
    try:
        return state_service.authorized_record(str(state_home))
    except ifc.InterfaceRefused as exc:
        raise InstallRefused("install_release", exc.code, exc.detail) from None


def _store_in_force(state_home):
    """The store the release record names there (the one function's answer)."""
    try:
        return state_service.store_path(str(state_home))
    except ifc.InterfaceRefused as exc:
        raise InstallRefused("install_release", exc.code, exc.detail) from None


def _authorize(root, revision, state_root=None, config=None, store=None):
    """Write the release record: release, configuration and store together."""
    state_home = _state_home(root, state_root)
    body = {"revision": revision}
    if config is not None:
        body["config"] = str(config)
    if store is not None:
        body["store"] = str(store)
    try:
        state_service.write_authorized(
            state_home / state_service.AUTHORIZED_NAME, body)
    except ifc.InterfaceRefused as exc:
        raise InstallRefused("install_release", exc.code, exc.detail) from None
    return revision


def _replace_pointer(state_home, revision, config, store):
    """**The switch**: one `os.replace` of the record, naming all three."""
    return _authorize(None, revision, state_root=state_home, config=config,
                      store=store)


def authorized(root, state_root=None):
    path = _state_home(root, state_root) / state_service.AUTHORIZED_NAME
    if not path.exists():
        return None
    try:
        body = state_service.authorized_record(str(_state_home(root, state_root)))
    except ifc.InterfaceRefused as exc:
        raise InstallRefused("authorized", exc.code, exc.detail) from None
    return None if body is None else body["revision"]


def _write_manifest(folder, sha, source, files=None, at=None,
                    revision_name=None):
    """The manifest, from the hashes taken while the files were written (P7).

    `revision_name` is the name the caller gave (a branch, a tag, or the sha
    itself), written beside the sha (r41): optional in the manifest, so an old
    release reads as it did, and never used to decide anything.
    """
    hashes = dict(files) if files is not None else _landed(Path(folder))
    body = {"schema": SCHEMA, "revision": sha, "installed_at": _stamp(at),
            "source": source, "files": hashes}
    if revision_name:
        body["revision_name"] = str(revision_name)
    manifest = Path(folder) / MANIFEST_NAME
    temporal = manifest.with_suffix(".json.tmp")
    temporal.write_text(json.dumps(body, indent=2, sort_keys=True) + chr(10),
                        encoding="utf-8")
    os.replace(str(temporal), str(manifest))
    return release_module.read_manifest(str(manifest))
def _install_lock(state_root):
    """The governor's own mutex, for the life of this install run (core's)."""
    try:
        return state_service.GovernorLock(state_root)
    except Exception as exc:                   # noqa: BLE001 - one named refusal
        raise InstallRefused(
            "install_lock", getattr(exc, "code", None) or ifc.POLICY_REFUSED,
            "the governor's single-instance lock cannot be built for %s (%s: %s)"
            % (state_root, type(exc).__name__, exc)) from None


def _owes_tick(root, state_home):
    """True when this run has a store a first tick must carry across."""
    try:
        return store_upgrade.older(_store_in_force(state_home))
    except (store_upgrade.StoreRefused, InstallRefused):
        return False


def _held_run(root, revision, at, lock):
    """A run that could not take the governor's lock: named, nothing copied."""
    at = _stamp(at)
    detail = ("a governor holds %s on this state root; no store was copied and "
              "nothing was written" % lock.name)
    return {"state": "rolled_back", "rolled_back": True, "exit_code": 4,
            "revision": str(revision), "root": str(root), "at": at,
            "why": detail,
            "refused": {"call": "install_lock", "code": "governor_running",
                        "detail": detail},
            "first_tick": {"completed": False, "code": "governor_running",
                           "why": detail, "at": at}}


def install_release(repo, revision, root, *, principal=None, runtime_source=None,
                    first_tick=True, family="kimi-code", at=None, project=None,
                    credentials=None, transports=None, settings=None,
                    state_root=None, tracker=None):
    """One install under the governor's own lock, and one record at its end.

    The governor's mutex is taken before anything is read and held to the end
    of the run, the release's first tick included: a running governor (or a
    second installer) is refused by name. A store of an earlier schema is
    carried to a new file beside it and the release is authorized only on the
    same `os.replace` that names the new store; a store newer than this code
    refuses `schema_newer` before any file is written.

    A repeat is not a failure: a release and store already in force say
    "installed" and nothing is run again (K-4c). A folder whose manifest and
    content are right but whose lock was never proven goes on at the lock step
    (P2); a folder that is neither is refused.
    """
    root = gov_root(root)
    state_home = _state_home(root, state_root)
    lock = _install_lock(state_home)
    if not lock.acquire():
        if first_tick and _owes_tick(root, state_home):
            return _held_run(root, revision, at, lock)
        raise InstallRefused(
            "install_lock", "governor_running",
            "a governor holds %s on this state root; nothing was copied"
            % lock.name)
    try:
        return _install_locked(
            repo, revision, root, state_home, lock,
            principal=principal, runtime_source=runtime_source,
            first_tick=first_tick, family=family, at=at, project=project,
            credentials=credentials, transports=transports, settings=settings,
            tracker=tracker)
    finally:
        lock.release()


def _install_locked(repo, revision, root, state_home, lock, *,
                    principal=None, runtime_source=None, first_tick=True,
                    family="kimi-code", at=None, project=None,
                    credentials=None, transports=None, settings=None,
                    tracker=None):
    """The install itself, with the governor's mutex already held."""
    # Y-3: a run binds the state root, the store in force and the revision. The
    # record names the store; a record for another state root is not this
    # run's to carry, and nothing is copied.
    in_force = _pointer(state_home)
    store = _store_in_force(state_home)
    if in_force is not None and in_force.get("store") \
            and not state_service.same_root(Path(in_force["store"]).parent,
                                            state_home):
        raise InstallRefused(
            "install_release", "state_root_mismatch",
            "the release record in force names the store %s under %s, and this "
            "run was given the state root %s; nothing was copied"
            % (in_force["store"], Path(in_force["store"]).parent, state_home))
    found = _store_step("install", lambda: store_upgrade.version(store), None)
    target = store_upgrade.target_version()
    if found is not None and found > target:
        raise InstallRefused(
            "install_release", "schema_newer",
            "%s is at schema version %d; this code writes %d, so only the "
            "newer release can read it" % (store, found, target))
    if first_tick and family != "fake" and project is None:
        raise InstallRefused(
            "install_release", ifc.ARGUMENT_MISSING,
            "the %s family's first tick is built from the project's config (CFG-1) "
            "and none is named: pass --project <config-file>; nothing was copied"
            % (family,))
    # r41 (RUN-5, "from the permitted integration branch"): the NAME the caller
    # gave is kept beside the sha. Free words for a reader, never a decision --
    # the sha stays the one authority; a sha given directly is its own name.
    revision_name = str(revision).strip()
    sha = resolve_revision(repo, revision)
    releases = root / RELEASES_DIR
    releases.mkdir(parents=True, exist_ok=True)
    final = releases / sha
    partial = releases / (sha + PARTIAL_SUFFIX)
    record = {"revision": sha, "revision_name": revision_name,
              "root": str(root), "folder": str(final), "at": _stamp(at)}
    owed = found is not None and found < target
    body = None
    if first_tick or not owed:
        # the owner's configuration as this install would write it; refused
        # before the export if the project's file cannot be read
        body = config_body(root, final, at=at, family=family, project=project,
                           credentials=credentials, transports=transports,
                           settings=settings, state_root=str(state_home),
                           tracker=tracker)
    state = readiness(root, sha)
    if state["ready"]:
        return _finish_ready(record, root, sha, principal, first_tick, at,
                             lock=lock, owed=owed, store=store, body=body,
                             state_home=state_home)
    if final.is_dir():
        if all("lock" in why for why in state["why"]):
            # content right, lock never proven: go on at the lock (P2)
            record["resumed_at"] = "lock"
            record["ready_why"] = state["why"]
            return _lock_and_finish(record, root, sha, principal, first_tick,
                                    at, lock=lock, owed=owed, store=store,
                                    body=body, state_home=state_home)
        raise InstallRefused(
            "install_release", ifc.CHECK_REFUSED,
            "%s exists but is not a release this module made (%s): a foreign or "
            "changed folder is not adopted" % (final, "; ".join(state["why"])),
            record=record)

    # the export into <rev>.partial, then the compare with the commit
    if partial.is_dir():
        comparison = compare_with_commit(repo, sha, partial)
        if comparison["missing"] and not comparison["changed"] \
                and not comparison["extra"]:
            landed = export_into(repo, sha, partial)["files"]
            comparison = compare_with_commit(repo, sha, partial, landed=landed)
            record["resumed"] = comparison["missing"]
        else:
            landed = _landed(partial)
    else:
        landed = export_into(repo, sha, partial)["files"]
        comparison = compare_with_commit(repo, sha, partial, landed=landed)
    record["comparison"] = comparison
    if not comparison["ok"]:
        raise InstallRefused(
            "install_release", ifc.CHECK_REFUSED,
            "the exported folder does not hold the commit (missing %s, extra %s, "
            "changed %s); the partial folder stays for the next attempt"
            % (comparison["missing"][:5], comparison["extra"][:5],
               comparison["changed"][:5]), record=record)

    # everything the release writes itself goes into the partial folder, which is
    # renamed last (P2). The configuration is the one exception: it is the
    # owner's file, written beside the releases and outside the manifest, so it
    # can be edited after the lock without breaking the release (STO-1 R21); the
    # install writes it for the release after its tick (LED-1 R24).
    runtime = copy_runtime(runtime_source or sys.base_prefix, partial)
    record["runtime"] = {key: runtime[key]
                         for key in ("runtime", "files", "source")}
    hashes = dict(landed)              # the commit's files, hashed as they landed
    hashes.update(runtime["hashes"])
    _write_manifest(partial, sha, "%s@%s" % (Path(repo).name, sha), files=hashes,
                    at=at, revision_name=revision_name)
    if final.is_dir():
        raise InstallRefused("install_release", ifc.POLICY_REFUSED,
                             "%s appeared while the release was built" % (final,))
    os.replace(str(partial), str(final))
    record["folder"] = str(final)
    return _lock_and_finish(record, root, sha, principal, first_tick, at,
                            lock=lock, owed=owed, store=store, body=body,
                            state_home=state_home)


def _shim_python(folder):
    """The interpreter the shims name: the release's own copy, when it is there."""
    runtime = Path(folder) / RUNTIME_DIR / "python.exe"
    return runtime if runtime.is_file() else None


def write_shims(root, folder, python=None):
    """The two names OPS-1 writes, as `.cmd` files beside the release (never in it).

    `<gov>/bin/arguspilot.cmd` and `<gov>/bin/runproctor.cmd` name the release's
    own interpreter and `console.py`, so `arguspilot status --state <s>` works in
    a shell without a launcher script. They sit outside the locked release: the
    release is read-only after the lock, the two names must follow the next one.
    A file that already holds the body is not written again, so a repeat install
    that agrees with the record writes nothing (BA-1).
    `root` is the root the caller has already resolved (the install entry is the
    one place the write-path policy applies).
    """
    root = Path(root)
    folder = Path(folder)
    interpreter = Path(python) if python is not None else folder / RUNTIME_DIR / "python.exe"
    console = folder / "packages" / "arguspilot" / "console.py"
    names = {}
    for name in ("arguspilot", "runproctor"):
        target = root / BIN_DIR / (name + ".cmd")
        target.parent.mkdir(parents=True, exist_ok=True)
        body = ('@echo off\r\n"%s" "%s" --as %s %%*\r\n'
                % (interpreter, console, name))
        try:
            same = target.read_bytes() == body.encode("utf-8")
        except OSError:
            same = False
        if not same:
            temporal = target.with_suffix(".cmd.tmp")
            temporal.write_text(body, encoding="utf-8", newline="")
            os.replace(str(temporal), str(target))
        names[name] = str(target)
    return names


def _config_for(root, state_home, sha, body, previous=None):
    """Where the configuration in force for this release is written.

    The first install of the default state root keeps the owner's one name,
    `<gov>/config.json`; every later switch writes a configuration of its own,
    so a kill before the record's replace leaves the old release's file whole
    and the new file is the next run's to overwrite by name.
    """
    root, state_home = Path(root), Path(state_home)
    legacy = config_path(root)
    if previous is None and not legacy.exists() \
            and state_service.same_root(state_home, _state_home(root)):
        return legacy
    if previous is None:
        return state_home / ("config.%s.json" % sha)
    return root / ("config.%s.%s.json"
                   % (sha, state_service.root_key(state_home)[:8]))


def _write_config_for(root, state_home, sha, db, body, previous=None):
    """The configuration in force, its `db` the store this switch names."""
    body = dict(body)
    body["db"] = str(db)
    target = _config_for(root, state_home, sha, body, previous=previous)
    try:
        return store_upgrade.write_config(target, body)
    except store_upgrade.StoreRefused as exc:
        raise InstallRefused("store_upgrade", exc.code, exc.detail) from None


def _write_probe_config(state_home, db, body, revision):
    """The probe configuration and its authorization, beside the store."""
    try:
        return store_upgrade.upgrade_config(state_home, db, body, revision)
    except store_upgrade.StoreRefused as exc:
        raise InstallRefused("store_upgrade", exc.code, exc.detail) from None


def _lock_and_finish(record, root, sha, principal, first_tick, at=None,
                     lock=None, owed=False, store=None, body=None,
                     state_home=None):
    """The lock, the compare again, the authorization, and the first tick.

    With a store to carry across (`owed`), the release is **not** authorized
    here: the one decision `_maybe_first_tick` makes after the completed tick
    names the new store and the release together, so the old release and the
    old store stay in force until then (LED-1 R24).
    """
    state_home = Path(state_home or _state_home(root))
    final = Path(record["folder"])
    record["lock"] = lock_release(root, final, sha, principal, at=at)
    proven, lock_why = lock_proof(record["lock"], sha)
    if not proven:
        record.update(state="installed_unlocked", exit_code=3,
                      lock_why=lock_why)
        return record                  # nothing authorized, nothing started
    manifest = release_module.read_manifest(str(final / MANIFEST_NAME))
    after = compare_manifest(manifest, final)
    record["after_lock"] = after.as_dict()
    if not after.ok:
        raise InstallRefused(
            "install_release", ifc.CHECK_REFUSED,
            "the release changed while it was being locked (changed %s, extra %s)"
            % (after.changed, after.extra), record=record)
    previous = authorized(str(root), state_home)
    record["previous"] = previous
    if not first_tick:
        if owed:
            record["store_deferred"] = {
                "from": _store_step("install",
                                    lambda: store_upgrade.version(store), record),
                "to": store_upgrade.target_version(), "previous": previous,
                "state": "deferred"}
            record["state"] = "installed"
            return record             # installed; the old pair stays
        config_file = _write_config_for(root, state_home, sha, store, body,
                                        previous=previous)
        if not Path(store).is_file():
            # a fixture's install without a tick still leaves a store the
            # release can open (the owner's no-incident record), as it did
            _store_step("store_point", lambda: _record_store_point(
                "write_config", str(store), final), record)
        if previous is None:
            _replace_pointer(state_home, sha, config_file, store)
            record["authorized"] = sha
            record["state"] = "installed"
        else:
            record.update(_point(root, sha, previous, at=at,
                                 state_home=state_home, config=config_file,
                                 store=store))
        # AJ-3: the operator's names and the definition follow the pointer; a
        # failed or deferred run above never reaches this line
        record["config"] = str(config_file)
        _settle_names(record, root, principal, state_home)
        return record
    return _maybe_first_tick(record, root, sha, principal, first_tick, at,
                             lock=lock, owed=owed, store=store, body=body,
                             state_home=state_home)


def _finish_ready(record, root, sha, principal, first_tick, at=None,
                  lock=None, owed=False, store=None, body=None,
                  state_home=None):
    """A release that is already installed and locked: repeat, upgrade, or tick."""
    state_home = Path(state_home or _state_home(root))
    final = Path(record["folder"])
    record.update(state="installed", after="ready")
    current = authorized(str(root), state_home)
    record["previous"] = current
    found = _store_step("install", lambda: store_upgrade.version(store), record)
    target = store_upgrade.target_version()
    if not owed and current == sha \
            and (not first_tick or (found == target and Path(store).is_file())):
        # K-4c: the release and the store it names are in force; a repeat of
        # the same install runs nothing and writes nothing. A fixture's install
        # without a tick ("installed") repeats the same way.
        record["repeat"] = True
        # BA-1: a crash behind the switch can leave the three files on the old
        # release; the repeat compares them with the record and puts right only
        # what differs, so a repeat that agrees still writes nothing
        _settle_names(record, root, principal, state_home)
        return record
    if not first_tick:
        if owed:
            record["store_deferred"] = {
                "from": found, "to": target, "previous": current,
                "state": "deferred"}
            record["state"] = "installed"
            return record             # installed; the old pair stays
        config_file = _write_config_for(root, state_home, sha, store, body,
                                        previous=current)
        if not Path(store).is_file():
            _store_step("store_point", lambda: _record_store_point(
                "write_config", str(store), final), record)
        if current is None:
            _replace_pointer(state_home, sha, config_file, store)
            record["authorized"] = sha
        else:
            record.update(_point(root, sha, current, at=at,
                                 state_home=state_home, config=config_file,
                                 store=store))
        # AJ-3: the operator's names and the definition follow the pointer
        record["config"] = str(config_file)
        _settle_names(record, root, principal, state_home)
        return record
    return _maybe_first_tick(record, root, sha, principal, first_tick, at,
                             lock=lock, owed=owed, store=store, body=body,
                             state_home=state_home)
def _write_definition(root, definition):
    """The task definition beside the release: built and compared, never registered.

    A file that already holds the definition is not written again (BA-1): the
    repeat install compares before it puts anything right. A file that cannot be
    read as UTF-8 is built again, as one that is not JSON already is: the
    comparison has nothing to keep (`_definition_principal` reads it the same way).
    """
    target = Path(root) / "task.json"
    text = json.dumps(definition, indent=2, sort_keys=True) + "\n"
    try:
        if target.read_text(encoding="utf-8") == text:
            return str(target)
    except (OSError, ValueError):
        pass
    temporal = target.with_suffix(".json.tmp")
    temporal.write_text(text, encoding="utf-8")
    os.replace(str(temporal), str(target))
    return str(target)


def _definition_principal(root):
    """The principal the definition beside the release already names, if any."""
    try:
        body = json.loads((Path(root) / "task.json").read_text(
            encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return body.get("principal") if isinstance(body, dict) else None


def _settle_names(record, root, principal, state_home):
    """Put the operator's names and the definition on the release the record names.

    BA-1: a crash behind the switch leaves `arguspilot.cmd`, `runproctor.cmd`
    and `task.json` on the old release, and a repeat of the same install used to
    return before anything looked at them. Every install, a repeat included,
    asks the record and writes only what differs, so a repeat that agrees writes
    nothing (K-4c) and a repeat that does not puts them right. A caller that
    names no principal keeps the one the definition already names.
    """
    body = _pointer(Path(state_home)) or {}
    revision = body.get("revision")
    if not revision:
        return record
    folder = Path(root) / RELEASES_DIR / revision
    if principal is None:
        principal = _definition_principal(root)
    record["shims"] = write_shims(root, folder, python=_shim_python(folder))
    record["task"] = task_definition(
        folder, principal,
        config=_pointer_config(Path(state_home), body.get("config")))
    record["definition"] = _write_definition(root, record["task"])
    return record


def _release_schema(folder):
    """The schema version a release's own `state_schema.py` declares, or None."""
    try:
        text = (Path(folder) / "core" / "state_schema.py").read_text(
            encoding="utf-8")
    except OSError:
        return None
    for line in text.splitlines():
        head = line.strip()
        if head.startswith("CONTROL_VERSION") and "=" in head:
            value = head.split("=", 1)[1].strip()
            if value.isdigit():
                return int(value)
    return None


def point(root, revision, at=None, state_root=None):
    """Authorize `revision` over the store in force, but only a release that
    may be authorized (P1).

    It asks the same `readiness` `confirm` asks: a folder, a manifest that
    matches what is on disk (extra files included) and a **proven** lock. A
    release that was never locked is refused with its reasons. The store and
    the configuration in force stay; the record's revision moves.
    """
    root = gov_root(root)
    state_home = _state_home(root, state_root)
    revision = _text(revision, "point", "the revision")
    state = readiness(str(root), revision)
    if not state["ready"]:
        raise InstallRefused(
            "point", ifc.CHECK_REFUSED,
            "%s is not a release that may be authorized: %s"
            % (revision, "; ".join(state["why"])), record=state)
    lock = _install_lock(state_home)
    if not lock.acquire():
        raise InstallRefused(
            "install_lock", "governor_running",
            "a governor holds %s on this state root; nothing was pointed"
            % lock.name)
    try:
        # the note in the S4 review: point() had no schema check, so an older
        # release could be pointed over a newer store. A record whose release
        # cannot read the store in force is not a pair this module writes. A
        # release that carries no `core/state_schema.py` (a stand-in a fixture
        # builds) cannot be dated, and the old behavior stands for it.
        store = _store_in_force(state_home)
        found = _store_step("point", lambda: store_upgrade.version(store), None)
        declared = _release_schema(state.get("folder") or "")
        if found is not None and declared is not None and found != declared:
            raise InstallRefused(
                "point", "schema_refused",
                "the store in force is at schema version %d and %s declares %d: "
                "pointing it would name a release that cannot read its own "
                "store; use install_release" % (found, revision, declared))
        body = _point(str(root), revision, authorized(str(root), state_home),
                      at=at, state_home=state_home)
    finally:
        lock.release()
    pointed = body.get("pointed") or {}
    return {"state": "pointed", "revision": pointed.get("revision"),
            "previous": pointed.get("previous"), "at": pointed.get("at")}


def _point(root, revision, previous, at=None, state_home=None, config=None,
           store=None):
    """Authorize the new release and keep the previous **confirmed** one.

    Two points in a row keep the release that ran (ruling 6): if the switch
    standing at `previous` was never confirmed, its own previous is the one.
    Without `config` and `store` the record's own pair stays; an install passes
    the configuration it just wrote and the store it is changing to.
    """
    state_home = Path(state_home or _state_home(root))
    if previous is not None:
        standing = _standing_switch(root)
        if isinstance(standing, dict) and standing.get("revision") == previous \
                and standing.get("switched") is not True:
            previous = standing.get("previous")
    confirmed = _confirmed_previous(root, previous)
    body = {"revision": revision, "previous": confirmed, "at": _stamp(at)}
    _write_switch(root, revision, confirmed, switched=False, at=at)
    in_force = _pointer(state_home) or {}
    config = config or in_force.get("config") or str(config_path(root))
    store = store or in_force.get("store") or str(_store_in_force(state_home))
    _replace_pointer(state_home, revision, config, store)
    return {"state": "pointed", "pointed": body, "authorized": revision}


def _confirmed_previous(root, previous):
    """`previous` is only ever a release that was confirmed by a completed tick."""
    if previous is None:
        return None
    state = lock_state(root, previous)
    if state is None:
        return None
    proven, _why = lock_proof(state, previous)
    return previous if proven else None


def run_first_tick(root, revision, definition, at=None):
    """One tick from the new release, through the definition's own argv."""
    argv = list(definition.get("argv") or ())
    if not argv:
        raise InstallRefused("first_tick", ifc.ARGUMENT_MISSING,
                             "the definition names no command")
    started = _stamp(at)
    try:
        run = subprocess.run(argv, cwd=str(Path(root)), capture_output=True,
                             text=True, timeout=600)
    except (OSError, subprocess.TimeoutExpired) as exc:
        return {"completed": False, "why": "the tick could not run (%s)"
                % (type(exc).__name__,), "at": started}
    body = None
    for line in reversed(gate_base.lines_of(run.stdout or "")):
        if line.strip().startswith("{"):
            try:
                body = json.loads(line)
            except ValueError:
                body = None
            break
    completed = (run.returncode == 0 and isinstance(body, dict)
                 and isinstance(body.get("tick"), int) and body["tick"] > 0
                 and (body.get("release") or {}).get("revision") == revision
                 and (body.get("release") or {}).get("ok") is True)
    return {"completed": completed, "exit_code": run.returncode,
            "tick": (body or {}).get("tick"), "report": body,
            "stderr": (run.stderr or "")[-800:], "at": started}


def _maybe_first_tick(record, root, sha, principal, first_tick, at=None,
                      lock=None, owed=False, store=None, body=None,
                      state_home=None):
    """One tick from the new release, then the one switch that names the pair.

    A store of an earlier schema is carried to a new file beside it first
    (LED-1 R24): the tick of the new release reads that **copy**, through a
    probe configuration, while the installer keeps the state root's mutex and
    the child takes a lock of its own on the copy (Y-4). Only a completed tick
    leads to the one `os.replace` of the release record; a tick that did not
    complete, or an old store that changed since its copy, leaves the old
    record in force and drops the copy and the probe files.
    """
    if not first_tick:
        return record
    folder = Path(record["folder"])
    state_home = Path(state_home or _state_home(root))
    store = Path(store if store is not None else _store_in_force(state_home))
    previous = authorized(str(root), state_home)
    copy = None
    plan = None
    if owed:
        plan = _store_step(
            "prepare",
            lambda: store_upgrade.prepare(state_home, store, at=at), record)
        if plan is None:
            owed = False
        else:
            copy = Path(plan["copy"])
            record["store"] = {"from": plan["from"], "to": plan["to"],
                               "copy": str(copy)}
    db = copy if owed else store
    if previous is None:
        # the first install of this state root: the owner's configuration and
        # the fresh store's own record are written before the probe (nothing is
        # in force yet, so a kill here leaves no half pair)
        config_file = _write_config_for(root, state_home, sha, db, body,
                                        previous=None)
        if not owed:
            _store_step("store_point", lambda: _record_store_point(
                "write_config", str(db), folder), record)
    probe = _write_probe_config(state_home, db, body, sha)
    task = task_definition(folder, principal, config=probe)
    tick = run_first_tick(str(root), sha, task, at=at)
    record["first_tick"] = tick
    if not tick["completed"]:
        left = _store_step(
            "rollback",
            lambda: store_upgrade.rollback(state_home, copy, store), record)
        record["store_switch"] = left
        record.update(state="rolled_back", rolled_back=True,
                      authorized=authorized(str(root), state_home), exit_code=4,
                      why="the release's first tick did not complete")
        return record
    if owed:
        now = _store_step("fingerprint",
                          lambda: store_upgrade.fingerprint(store), record)
        if now != plan["fingerprint"]:
            _store_step("rollback", lambda: store_upgrade.rollback(
                state_home, copy, store), record)
            raise InstallRefused(
                "store_upgrade", "store_changed",
                "the old store changed since its copy (events/head/bytes "
                "%r/%r/%r/%r now %r/%r/%r/%r); the copy was thrown away and "
                "the old store is in force"
                % ((plan["fingerprint"] or {}).get("events"),
                   (plan["fingerprint"] or {}).get("head"),
                   (plan["fingerprint"] or {}).get("sha256"),
                   (plan["fingerprint"] or {}).get("wal_sha256"),
                   now.get("events"), now.get("head"), now.get("sha256"),
                   now.get("wal_sha256")), record=record)
    try:
        _store_step("settle", lambda: store_upgrade.settle_copy(db), record)
        if previous is not None:
            config_file = _write_config_for(root, state_home, sha, db, body,
                                            previous=previous)
        _store_step("probe",
                    lambda: store_upgrade.drop_probe(state_home), record)
        _replace_pointer(state_home, sha, config_file, db)
    except InstallRefused:
        # a copy that cannot be verified, a configuration that cannot be
        # written: the old record is still in force, and the copy and the probe
        # files go with the refusal (the next run would sweep them all the same)
        if copy is not None:
            try:
                store_upgrade.rollback(state_home, copy, store)
            except store_upgrade.StoreRefused:
                pass
        else:
            store_upgrade.drop_probe(state_home)
        raise
    # AJ-3: after the pointer, never before it
    try:
        _write_switch(root, sha, previous, switched=True, at=at)
    except OSError as exc:
        # the record is the truth; this file is the report beside it, and a
        # report that cannot be written does not undo the switch
        record["switch_record"] = "unwritten: %s: %s" % (type(exc).__name__, exc)
    record.update(state=("upgraded" if previous is not None else "installed"),
                  config=str(config_file), store=str(db), authorized=sha)
    _settle_names(record, root, principal, state_home)
    return record


def _store_step(call, action, record):
    """One `store_upgrade` step, its refusal by name (`store_unreadable` too).

    A store that cannot be read is a refusal, never "nothing to migrate": the
    installer says which call refused and on what.
    """
    try:
        return action()
    except store_upgrade.StoreRefused as exc:
        raise InstallRefused("store_upgrade", exc.code,
                             "%s: %s" % (call, exc.detail), record=record
                             ) from None


def _standing_switch(root, strict=False):
    """The switch standing at `root`: a pointed release nobody confirmed yet.

    `strict` refuses a file that is there and cannot be read as a switch, naming
    it (P5): a broken switch is not "no switch".
    """
    path = Path(root) / "switch.json"
    if not path.is_file():
        return None
    try:
        body = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        if strict:
            raise InstallRefused("confirm", ifc.SCHEMA_REFUSED,
                                 "%s cannot be read as a switch (%s)"
                                 % (path, type(exc).__name__)) from None
        return None
    if not isinstance(body, dict):
        if strict:
            raise InstallRefused("confirm", ifc.SCHEMA_REFUSED,
                                 "%s is not a switch object" % (path,))
        return None
    if strict and not isinstance(body.get("revision"), str):
        raise InstallRefused("confirm", ifc.SCHEMA_REFUSED,
                             "%s names no revision" % (path,))
    return body
def _write_switch(root, revision, previous, switched, at=None):
    body = {"revision": revision, "previous": previous, "switched": switched,
            "at": _stamp(at)}
    target = Path(root) / "switch.json"
    temporal = target.with_suffix(".json.tmp")
    temporal.write_text(json.dumps(body, sort_keys=True) + "\n", encoding="utf-8")
    os.replace(str(temporal), str(target))
    return body


def confirm(root, revision, report=None, at=None, state_root=None):
    """Report whether a completed tick of `revision` stands. Writes nothing.

    The report is checked by type (P5): `tick` an integer that is not a bool,
    `release` an object, `ok` true; a report of another shape is one refusal, and
    a broken `switch.json` is refused with its own name, never read as "no
    switch". A failing report is **reported**: the record already in force is
    not moved back by this call (Y-5) — the one switch that names the release,
    its configuration and its store is the installer's.
    """
    root = gov_root(root)
    state_home = _state_home(root, state_root)
    state = readiness(root, revision)
    switch_path = Path(root) / "switch.json"
    body = _standing_switch(root, strict=True)
    if body is None:
        raise InstallRefused("confirm", ifc.SCHEMA_REFUSED,
                             "no switch to confirm at %s" % (switch_path,))
    if str(body.get("revision")) != revision:
        raise InstallRefused("confirm", ifc.SCHEMA_REFUSED,
                             "%s switches to %r, not %r"
                             % (switch_path, body.get("revision"),
                                revision))
    if body.get("switched") is True:
        # a kept switch is history: a later report cannot undo the pair
        return {"switched": True, "rolled_back": False, "already": True,
                "revision": revision, "previous": body.get("previous"),
                "at": _stamp(at)}
    if authorized(str(root), state_home) != revision:
        raise InstallRefused(
            "confirm", ifc.POLICY_REFUSED,
            "the authorized revision is %r, not the one being confirmed "
            "(%r): another release was authorized after the switch"
            % (authorized(str(root), state_home), revision))
    ran = _report(report) if report is not None else None
    completed = _completed_tick(ran, revision)
    switched = bool(completed and state["ready"])
    record = {"switched": switched, "confirmed": switched,
              "rolled_back": False, "revision": revision,
              "previous": body.get("previous"),
              "authorized": authorized(str(root), state_home),
              "at": _stamp(at)}
    if isinstance(ran, dict):
        record["tick"] = ran.get("tick")
    if not switched:
        record["why"] = ("; ".join(state["why"])
                         or "the tick did not complete on the new revision")
    return record


def _completed_tick(ran, revision):
    """A report of one completed tick on `revision`, by type (P5)."""
    if not isinstance(ran, dict):
        raise InstallRefused("confirm", ifc.SCHEMA_REFUSED,
                             "the tick report is an object, not %r"
                             % (type(ran).__name__,))
    tick = ran.get("tick")
    if isinstance(tick, bool) or not isinstance(tick, int):
        raise InstallRefused("confirm", ifc.SCHEMA_REFUSED,
                             "the report's `tick` is an integer, not %r"
                             % (type(tick).__name__,))
    release = ran.get("release")
    if not isinstance(release, dict):
        raise InstallRefused("confirm", ifc.SCHEMA_REFUSED,
                             "the report's `release` is an object, not %r"
                             % (type(release).__name__,))
    ok = release.get("ok")
    if not isinstance(ok, bool):
        raise InstallRefused("confirm", ifc.SCHEMA_REFUSED,
                             "the report's release `ok` is a boolean, not %r"
                             % (type(ok).__name__,))
    return tick > 0 and release.get("revision") == revision and ok
def _report(value):
    if isinstance(value, dict):
        return value
    if not isinstance(value, (str, os.PathLike)):
        raise InstallRefused("confirm", ifc.ARGUMENT_MISSING,
                             "the tick report is a path or an object, not %r"
                             % (type(value).__name__,))
    path = Path(_absolute(str(value), "confirm", "the tick report"))
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise InstallRefused("confirm", ifc.SCHEMA_REFUSED,
                             "%s cannot be read (%s)"
                             % (path, type(exc).__name__)) from None


def main(argv=None):
    parser = argparse.ArgumentParser(
        prog="install_release", description="install one governor release")
    parser.add_argument("--governor-release", dest="revision", required=True)
    parser.add_argument("--gov-root", required=True)
    parser.add_argument("--repo-root", default=_REPO)
    parser.add_argument("--principal", default=None)
    parser.add_argument("--runtime", default=None,
                        help="the interpreter to copy into the release "
                             "(default: the running one)")
    parser.add_argument("--project", default=None,
                        help="the project's own config (CFG-1); the block names "
                             "it and the hash of the bytes accepted")
    parser.add_argument("--credentials", default=None,
                        help="the machine-local mapping: a JSON file with "
                             "{\"profile\": name, \"profiles\": {name: [argv]}}")
    parser.add_argument("--transports", default=None,
                        help="a JSON file naming this machine's transports "
                             "(code_transport/session_transport, module:attr); a "
                             "tracker_transport is refused -- the tracker is the "
                             "shipped REST v3 one")
    parser.add_argument("--tracker", default=None,
                        help="a JSON file with the tracker's names "
                             "(tracker_site, tracker_account, "
                             "tracker_credential_profile, tracker_cloud_id)")
    parser.add_argument("--settings", default=None,
                        help="a JSON file of the governor settings an owner "
                             "sets (targets, page_ticket, roster, cap, ...)")
    parser.add_argument("--state-root", default=None,
                        help="the state root the init record, the store and the "
                             "spool live in (the one `arguspilot init --state` "
                             "was run on; default <gov-root>/state)")
    parser.add_argument("--family", default="kimi-code",
                        choices=("kimi-code", "fake"),
                        help="the adapter family the first tick wires; `fake` is "
                             "a fixture's governor and needs no transports")
    parser.add_argument("--no-first-tick", action="store_true",
                        help="build and authorize the release, do not run its "
                             "first tick (a fixture's path; the shipped path "
                             "runs it)")
    args = parser.parse_args(argv)
    try:
        record = install_release(args.repo_root, args.revision, args.gov_root,
                                 principal=args.principal,
                                 runtime_source=args.runtime,
                                 first_tick=not args.no_first_tick,
                                 project=args.project,
                                 credentials=args.credentials,
                                 transports=args.transports,
                                 settings=args.settings,
                                 tracker=getattr(args, "tracker", None),
                                 state_root=args.state_root,
                                 family=args.family)
    except InstallRefused as exc:
        print(json.dumps({"state": "refused", "code": exc.code,
                          "detail": exc.detail}, sort_keys=True))
        return 2
    except release_module.ReleaseRefused as exc:
        print(json.dumps({"state": "refused", "code": exc.code,
                          "detail": exc.detail}, sort_keys=True))
        return 2
    except store_upgrade.StoreRefused as exc:
        print(json.dumps({"state": "refused", "code": exc.code,
                          "detail": exc.detail}, sort_keys=True))
        return 2
    except ifc.InterfaceRefused as exc:
        print(json.dumps({"state": "refused", "code": exc.code,
                          "detail": exc.detail}, sort_keys=True))
        return 2
    print(json.dumps(record, indent=2, sort_keys=True))
    state = record.get("state")
    if state == "installed_unlocked":
        return 3
    if state == "rolled_back":
        return 4
    return 0


if __name__ == "__main__":
    sys.exit(main())
