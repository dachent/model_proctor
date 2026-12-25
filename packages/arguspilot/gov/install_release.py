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
     only then — **authorize** it, or, for an upgrade, point the phase at it and
     keep the previous **confirmed** revision;
  7. **one tick from the new release**, through the definition's own command,
     started from a different folder; a tick that does not complete rolls the
     authorization back and the command exits 4.

A repeat is not a failure: a complete and locked release says "installed" (exit
0), a partial folder is checked again (names, hashes, runtime) and goes on where
it stopped, and a folder that is neither (a foreign or changed tree) is refused.
`authorized.json` is only ever written through a temporary file and a replace.

The task definition names an absolute, quoted command — the release's own
interpreter, the release's own entry point, the release's own config — so a space
in the path cannot split it and no interpreter outside the lock is named. Nothing
here registers a scheduled task: that is S11f's act.

CLI (through the shipped installer, `scripts/install.py --governor-release`):
  python scripts/install.py --governor-release <rev> --gov-root <dir>
      [--repo-root <dir>] [--principal <acct>] [--runtime <dir>]
Exit: 0 installed and authorized (or already installed), 2 refused, 3 installed
but the lock is unproven (nothing authorized), 4 the new release's first tick did
not complete and the previous revision is authorized again.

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

import interfaces as ifc  # noqa: E402
import paths as paths_module  # noqa: E402
import release as release_module  # noqa: E402

INTERFACE = "Install"
MANIFEST_NAME = "release-manifest.json"
AUTHORIZED_NAME = "authorized.json"
RELEASES_DIR = "releases"
LOCKS_DIR = "locks"
PARTIAL_SUFFIX = ".partial"
RUNTIME_DIR = "runtime"
CONFIG_NAME = "config.json"
SCHEMA = release_module.SCHEMA
CHUNK = 64 * 1024
ENTRY = os.path.join("packages", "arguspilot", "gov", "tick.py")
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
    """Write the commit's files into `folder`; the hashes are what landed."""
    folder.mkdir(parents=True, exist_ok=True)
    archive = _archive(repo, sha)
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
            with open(str(target), "wb") as stream:
                while True:
                    block = source.read(CHUNK)
                    if not block:
                        break
                    stream.write(block)
    return {"folder": str(folder), "files": _landed(folder),
            "counts": {"found": len(_landed(folder))}}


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


def compare_with_commit(repo, sha, folder):
    """The folder against the commit: names from ls-tree, hashes from the tree."""
    committed = _committed(repo, sha)
    landed = _landed(folder)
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
def copy_runtime(source, folder):
    """A copy of the interpreter under `runtime/`; a missing piece refuses."""
    source = Path(_absolute(str(source), "copy_runtime", "the runtime source"))
    target = Path(folder) / RUNTIME_DIR
    if not (source / "python.exe").is_file():
        raise InstallRefused("copy_runtime", ifc.ARGUMENT_MISSING,
                             "%s holds no python.exe" % (source,))
    target.mkdir(parents=True, exist_ok=True)
    copied = 0
    for name in RUNTIME_NAMES:
        origin = source / name
        if origin.is_dir():
            for dirpath, dirnames, filenames in os.walk(str(origin)):
                dirnames.sort()
                for filename in sorted(filenames):
                    here = Path(dirpath) / filename
                    if os.path.islink(str(here)):
                        continue
                    where = target / Path(os.path.relpath(str(here),
                                                          str(source)))
                    where.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(str(here), str(where))
                    copied += 1
        elif origin.is_file():
            shutil.copy2(str(origin), str(target / name))
            copied += 1
    if not (target / "python.exe").is_file():
        raise InstallRefused("copy_runtime", ifc.CHECK_REFUSED,
                             "the runtime copy holds no python.exe")
    return {"runtime": str(target), "files": copied, "source": str(source)}


def write_config(root, folder, at=None, family="kimi-code"):
    """The governor's configuration, with every path absolute and created."""
    root = Path(root)
    body = {"db": str(root / "control.db"), "spool": str(root / "spool"),
            "state": str(root / "state"), "custody": str(root / "custody"),
            "gov": str(root), "sessions": str(root / "sessions"),
            "manifest": str(Path(folder) / MANIFEST_NAME),
            "authorized": str(root / AUTHORIZED_NAME),
            # the host adapter family the tick wires; the release's own config
            "adapters": family}
    for key in ("spool", "state", "custody", "sessions"):
        Path(body[key]).mkdir(parents=True, exist_ok=True)
    import state_schema
    state_schema.open_control(body["db"], create=True).close()
    target = Path(folder) / CONFIG_NAME
    temporal = target.with_suffix(".json.tmp")
    temporal.write_text(json.dumps(body, indent=2, sort_keys=True) + "\n",
                        encoding="utf-8")
    os.replace(str(temporal), str(target))
    return str(target)


def task_definition(folder, principal=None, interval="PT1M", count=999):
    """The task that starts the release's own interpreter on its own entry point.

    Absolute, quoted, and no interpreter outside the release: the command is
    `"<release>/runtime/python.exe" -B "<release>/packages/.../tick.py"
    --config "<release>/config.json"`, with the release as the working folder.
    """
    folder = Path(_absolute(str(folder), "task_definition", "the release folder"))
    python = folder / RUNTIME_DIR / "python.exe"
    entry = folder / ENTRY
    config = folder / CONFIG_NAME
    for path, what in ((python, "the release's interpreter"),
                       (entry, "the release's entry point"),
                       (config, "the release's configuration")):
        if not path.is_file():
            raise InstallRefused("task_definition", ifc.ARGUMENT_MISSING,
                                 "%s is not in the release: %s" % (what, path))
    arguments = '-B "%s" --config "%s"' % (entry, config)
    return {"schema": "bvh.task/1", "registered": False, "action": "python",
            "command": str(python), "arguments": arguments,
            "argv": [str(python), "-B", str(entry), "--config", str(config),
                     "--once"],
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
                       "trigger restart it after it exits, whichever way it left")}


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
              "targets": len(applied.get("targets") or {}),
              "previous": applied.get("previous") or {},
              "attempts": {key: proof[key]
                           for key in ("write", "delete", "rename")},
              "detail": {key: proof[key + "_detail"]
                         for key in ("write", "delete", "rename")},
              "at": proof["at"]}
    record["locked"] = bool(record["acl_applied"]) and proof["locked"]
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
    """The stored lock record, or None; an unreadable one refuses."""
    path = lock_state_path(root, revision)
    if not path.exists():
        return None
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise InstallRefused("lock_state", ifc.SCHEMA_REFUSED,
                             "%s cannot be read (%s)"
                             % (path, type(exc).__name__)) from None


def unlock_release(folder, previous=None, principal=None):
    module = _lock_module()
    return module.remove_lock(_absolute(str(folder), "unlock_release",
                                        "the release folder"),
                              principal, previous)


# -- readiness, the one gate `point` and `confirm` ask ----------------------
def compare_manifest(manifest, folder):
    """The manifest against what is on disk, with the long-path spelling.

    `gov/release.py` reads the manifest; this comparison is the installer's own
    because a full release holds the runtime's deep tree and the plain path
    spelling cannot open it (CTL-2's `\?\` rule).
    """
    folder = Path(folder)
    counts = {"found": 0, "read": 0, "failed": 0}
    changed, missing, failed = [], [], []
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
        if actual != manifest["files"][name]:
            changed.append(name)
    elapsed = __import__("time").perf_counter_ns() - started
    ok = (counts["failed"] == 0 and counts["read"] == counts["found"]
          and not changed and not missing)
    return release_module.Comparison(str(manifest["revision"]), ok,
                                     tuple(changed), tuple(missing),
                                     tuple(failed), counts, int(elapsed),
                                     release_module.utc_now())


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
        if not (folder / CONFIG_NAME).is_file():
            why.append("no %s" % (CONFIG_NAME,))
    state = lock_state(root, revision)
    if state is None:
        why.append("no lock record beside the release")
    elif not state.get("locked"):
        why.append("the lock is not proven (%s)" % (state.get("attempts"),))
    return {"ready": not why, "revision": revision, "folder": str(folder),
            "why": why, "lock": state}


# -- 6/7. the install, the switch, the first tick ---------------------------
def _authorize(root, revision):
    target = Path(root) / AUTHORIZED_NAME
    target.parent.mkdir(parents=True, exist_ok=True)
    temporal = target.with_suffix(".json.tmp")
    temporal.write_text(json.dumps({"revision": revision}), encoding="utf-8")
    os.replace(str(temporal), str(target))
    return revision


def authorized(root):
    path = Path(_absolute(str(root), "authorized", "the governor root")) \
        / AUTHORIZED_NAME
    if not path.exists():
        return None
    return release_module.read_authorized(str(path))


def _write_manifest(folder, sha, source, at=None):
    landed = _landed(Path(folder))
    body = {"schema": SCHEMA, "revision": sha, "installed_at": _stamp(at),
            "source": source, "files": landed}
    manifest = Path(folder) / MANIFEST_NAME
    temporal = manifest.with_suffix(".json.tmp")
    temporal.write_text(json.dumps(body, indent=2, sort_keys=True) + "\n",
                        encoding="utf-8")
    os.replace(str(temporal), str(manifest))
    return release_module.read_manifest(str(manifest))


def install_release(repo, revision, root, *, principal=None, runtime_source=None,
                    first_tick=True, family="kimi-code", at=None):
    """Export, check, lock, check again, authorize (or point), then one tick.

    A repeat is not a failure: a complete and locked release says "installed".
    """
    root = gov_root(root)
    sha = resolve_revision(repo, revision)
    releases = root / RELEASES_DIR
    releases.mkdir(parents=True, exist_ok=True)
    final = releases / sha
    partial = releases / (sha + PARTIAL_SUFFIX)
    record = {"revision": sha, "root": str(root), "folder": str(final),
              "at": _stamp(at)}
    state = readiness(root, sha)
    if state["ready"]:
        record.update(state="installed", after="ready", ready=state)
        current = authorized(str(root))
        record["previous"] = current
        standing = _standing_switch(root)
        if standing and standing.get("revision") == sha                 and standing.get("switched") is not True:
            # pointed at but never confirmed: the verb runs the first tick it owes
            record["pointed"] = standing
            record["previous"] = standing.get("previous")
            record["task"] = task_definition(final, principal)
            record["definition"] = _write_definition(root, record["task"])
            return _maybe_first_tick(record, root, sha, principal, first_tick,
                                     at)
        if current is not None and current != sha:
            # installed and locked but not yet the authorized one: this is the
            # upgrade, and its first tick decides (the same verb, one order)
            record.update(_point(str(root), sha, current, at=at))
            record["task"] = task_definition(final, principal)
            record["definition"] = _write_definition(root, record["task"])
            return _maybe_first_tick(record, root, sha, principal, first_tick,
                                     at)
        return record

    if final.is_dir() and not partial.is_dir():
        detail = "; ".join(state["why"])
        raise InstallRefused(
            "install_release", ifc.CHECK_REFUSED,
            "%s exists but is not a release this module made (%s): a foreign or "
            "changed folder is not adopted" % (final, detail), record=record)

    # 1-2. the export into <rev>.partial, then the compare with the commit
    if partial.is_dir():
        gone = sorted(_landed(partial))
        if not gone:
            partial.rmdir()
    if not partial.is_dir():
        export_into(repo, sha, partial)
    comparison = compare_with_commit(repo, sha, partial)
    if comparison["missing"] and not comparison["changed"]             and not comparison["extra"]:
        # a partial folder from a killed install: go on where it stopped
        export_into(repo, sha, partial)
        comparison = compare_with_commit(repo, sha, partial)
        record["resumed"] = comparison["missing"]
    record["comparison"] = comparison
    if not comparison["ok"]:
        raise InstallRefused(
            "install_release", ifc.CHECK_REFUSED,
            "the exported folder does not hold the commit (missing %s, extra %s, "
            "changed %s); the partial folder stays for the next attempt"
            % (comparison["missing"][:5], comparison["extra"][:5],
               comparison["changed"][:5]), record=record)

    # 4. the runtime, then the rename, then the files the release writes itself
    record["runtime"] = copy_runtime(runtime_source or sys.base_prefix, partial)
    if final.is_dir():
        raise InstallRefused("install_release", ifc.POLICY_REFUSED,
                             "%s appeared while the release was built" % (final,))
    os.replace(str(partial), str(final))
    record["folder"] = str(final)
    record["config"] = write_config(root, final, at=at, family=family)
    _write_manifest(final, sha, "%s@%s" % (Path(repo).name, sha), at=at)

    # 5. the lock, proven on three attempts; the state beside the release
    record["lock"] = lock_release(root, final, sha, principal, at=at)
    if not record["lock"]["locked"]:
        record.update(state="installed_unlocked", exit_code=3)
        return record                     # nothing authorized, nothing started

    # 6. the folder against its manifest again, then authorize or point
    manifest = release_module.read_manifest(str(final / MANIFEST_NAME))
    after = compare_manifest(manifest, final)
    record["after_lock"] = after.as_dict()
    if not after.ok:
        raise InstallRefused(
            "install_release", ifc.CHECK_REFUSED,
            "the release changed while it was being locked (changed %s); it is "
            "not authorized" % (after.changed,), record=record)
    previous = authorized(str(root))
    record["previous"] = previous
    if previous is None:
        _authorize(str(root), sha)
        record["authorized"] = sha
        record["state"] = "installed"
    else:
        record.update(_point(root, sha, previous, at=at))
    record["task"] = task_definition(final, principal)
    record["definition"] = _write_definition(root, record["task"])
    return _maybe_first_tick(record, root, sha, principal, first_tick, at)


def _write_definition(root, definition):
    """The task definition beside the release: built and compared, never registered."""
    target = Path(root) / "task.json"
    temporal = target.with_suffix(".json.tmp")
    temporal.write_text(json.dumps(definition, indent=2, sort_keys=True) + "\n",
                        encoding="utf-8")
    os.replace(str(temporal), str(target))
    return str(target)


def point(root, revision, at=None):
    """Authorize `revision` and remember the release the phase ran before."""
    root = gov_root(root)
    revision = _text(revision, "point", "the revision")
    if not (Path(root) / RELEASES_DIR / revision).is_dir():
        raise InstallRefused("point", ifc.POLICY_REFUSED,
                             "%s holds no release of %s" % (root, revision))
    previous = authorized(str(root))
    body = _point(str(root), revision, previous, at=at)
    pointed = body.get("pointed") or {}
    return {"state": "pointed", "revision": pointed.get("revision"),
            "previous": pointed.get("previous"), "at": pointed.get("at")}


def _point(root, revision, previous, at=None):
    """Authorize the new release and keep the previous **confirmed** one.

    Two points in a row keep the release that ran (ruling 6): if the switch
    standing at `previous` was never confirmed, its own previous is the one.
    """
    standing = Path(root) / "switch.json"
    if standing.is_file():
        try:
            body = json.loads(standing.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            body = None
        if isinstance(body, dict) and body.get("revision") == previous                 and body.get("switched") is not True:
            previous = body.get("previous")
    confirmed = _confirmed_previous(root, previous)
    body = {"revision": revision, "previous": confirmed, "at": _stamp(at)}
    target = Path(root) / "switch.json"
    temporal = target.with_suffix(".json.tmp")
    temporal.write_text(json.dumps(body, sort_keys=True) + "\n", encoding="utf-8")
    os.replace(str(temporal), str(target))
    _authorize(str(root), revision)
    return {"state": "pointed", "pointed": body, "authorized": revision}


def _confirmed_previous(root, previous):
    """`previous` is only ever a release that was confirmed by a completed tick."""
    if previous is None:
        return None
    state = lock_state(root, previous)
    return previous if (state or {}).get("locked") else None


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
    for line in reversed((run.stdout or "").splitlines()):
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


def _maybe_first_tick(record, root, sha, principal, first_tick, at=None):
    if not first_tick or record.get("state") == "installed_unlocked":
        return record
    previous = record.get("previous")
    if previous is None:
        return record                     # the first install has nothing to switch
    tick = run_first_tick(root, sha, record["task"], at=at)
    record["first_tick"] = tick
    if tick["completed"]:
        record["state"] = "upgraded"
        _write_switch(root, sha, (record.get("pointed") or {}).get("previous"),
                      switched=True, at=at)
        return record
    back = (record.get("pointed") or {}).get("previous")
    if back is not None:
        _authorize(str(root), back)
    elif (Path(root) / AUTHORIZED_NAME).exists():
        (Path(root) / AUTHORIZED_NAME).unlink()
    record.update(state="rolled_back", rolled_back=True, authorized=authorized(str(root)),
                  why="the new release's first tick did not complete")
    _write_switch(root, sha, back, switched=False, at=at)
    return record


def _standing_switch(root):
    """The switch standing at `root`: a pointed release nobody confirmed yet."""
    path = Path(root) / "switch.json"
    if not path.is_file():
        return None
    try:
        body = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return body if isinstance(body, dict) else None


def _write_switch(root, revision, previous, switched, at=None):
    body = {"revision": revision, "previous": previous, "switched": switched,
            "at": _stamp(at)}
    target = Path(root) / "switch.json"
    temporal = target.with_suffix(".json.tmp")
    temporal.write_text(json.dumps(body, sort_keys=True) + "\n", encoding="utf-8")
    os.replace(str(temporal), str(target))
    return body


def confirm(root, revision, report=None, at=None):
    """Keep a switch only on a completed tick of the new revision; else roll back."""
    root = gov_root(root)
    state = readiness(root, revision)
    switch_path = Path(root) / "switch.json"
    body = None
    if switch_path.exists():
        try:
            body = json.loads(switch_path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise InstallRefused("confirm", ifc.SCHEMA_REFUSED,
                                 "%s cannot be read (%s)"
                                 % (switch_path, type(exc).__name__)) from None
    if not isinstance(body, dict) or not body.get("revision"):
        raise InstallRefused("confirm", ifc.SCHEMA_REFUSED,
                             "no switch to confirm at %s" % (switch_path,))
    if body["revision"] != revision:
        raise InstallRefused("confirm", ifc.SCHEMA_REFUSED,
                             "%s switches to %r, not %r"
                             % (switch_path, body["revision"], revision))
    if authorized(str(root)) != revision:
        raise InstallRefused(
            "confirm", ifc.POLICY_REFUSED,
            "the authorized revision is %r, not the one being confirmed (%r): "
            "another release was authorized after the switch"
            % (authorized(str(root)), revision))
    ran = _report(report) if report is not None else None
    completed = bool(ran) and isinstance(ran.get("tick"), int) and ran["tick"] > 0 \
        and (ran.get("release") or {}).get("revision") == revision \
        and (ran.get("release") or {}).get("ok") is True
    if completed and state["ready"]:
        return {"switched": True, "rolled_back": False, "revision": revision,
                "previous": body.get("previous"), "tick": ran["tick"],
                "at": _stamp(at)}
    back = body.get("previous")
    if back is not None:
        _authorize(str(root), back)
    record = {"switched": False, "rolled_back": True, "revision": revision,
              "previous": back, "authorized": authorized(str(root)),
              "why": "; ".join(state["why"]) or
                     "the tick did not complete on the new revision",
              "at": _stamp(at)}
    _write_switch(root, revision, back, switched=False, at=at)
    return record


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
    parser.add_argument("--no-first-tick", action="store_true",
                        help="build and authorize the release, do not run its "
                             "first tick (a fixture's path; the shipped path "
                             "runs it)")
    args = parser.parse_args(argv)
    try:
        record = install_release(args.repo_root, args.revision, args.gov_root,
                                 principal=args.principal,
                                 runtime_source=args.runtime,
                                 first_tick=not args.no_first_tick)
    except InstallRefused as exc:
        print(json.dumps({"state": "refused", "code": exc.code,
                          "detail": exc.detail}, sort_keys=True))
        return 2
    except release_module.ReleaseRefused as exc:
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
