#!/usr/bin/env python3
"""paths — the one source of harness write paths (STO-1) and the agent-file
allowlist (CTL-8).

The storage contract (plan 3.4) names the classes: `state`, `custody`, `gov`,
per-session `sessions`, `spool`, ephemeral `wt`/`cache`/`sandbox`, and the
dispatch scratch root. Before this module those paths were literals scattered
through `runner.py`, `install.py` and the advancement gate; a worker could not
be refused a write because no single function knew where writes may go.

`resolve(op, target, role)` is that function. It refuses:

  * any write outside a declared root (`out_of_root`) — for every caller;
  * an agent write into `state`, `custody`, `gov` (including `gov/tmp`), which
    are the governor's (`gov_only`), deleting and overwriting included;
  * a governor deletion (or rename) of cited evidence in `custody` without the
    manifest's diff naming it (`custody_manifest_no_diff`): custody holds the
    cited evidence with its manifest (plan row 12), so a deletion is allowed
    only when the diff of that manifest says the evidence is gone;
  * an agent write into a global location — the tool root, the skills root,
    `~/.kimi-code`, `~/.claude` (`global_install`);
  * an agent install anywhere (`agent_install`), so `C:\\Tools` and a
    user-global pip/npm location cannot be written by a worker;
  * any write to an agent rule file other than the repository's own root
    `AGENTS.md` (`agent_rule_file`); a worker may not rewrite that one either
    (`agent_rule_file_worker`).

The refusal is the harness's control. Under one login Windows does not enforce
it for a determined process (plan 3.1): `probe_roots()` and `probe_channels()`
record what a direct write actually does, as `refused`, `possible` or
`unknown`, and the report prints it. `possible` is an unassured path, not a
hidden one.

Roots are overridable for tests and for the governor: `BVH_ROOT` moves the
harness root, `BVH_PATH_<KEY>` moves one root, and `MODEL_PROCTOR_SCRATCH` /
`MODEL_PROCTOR_LOOP_ROOT` keep their historical meanings.

CLI:
  python core/paths.py --roots
  python core/paths.py --get state
  python core/paths.py --ensure
  python core/paths.py --probe [--no-global]
  python core/paths.py --scan-agent-files <dir>

Stdlib only, Python 3.10.
"""
import argparse
import json
import os
import subprocess
import sys
import tempfile
import uuid
from pathlib import Path

ROLE_AGENT = "agent"
ROLE_GOVERNOR = "governor"
ROLE_OWNER = "owner"
ROLES = (ROLE_AGENT, ROLE_GOVERNOR, ROLE_OWNER)

READ = "read"
WRITE_OPS = ("write", "append", "overwrite", "delete", "rename", "install")
OPS = (READ,) + WRITE_OPS

AGENT_RULE_NAMES = ("AGENTS.MD", "CLAUDE.MD")
# The control ids this module declares, read by core/control_registry.py.
CONTROLS = ("ctl-8-agent-rule-files",)

# Governor-owned roots: an agent never writes them (plan 3.4 D2/D3, gov runtime).
_GOV_ONLY = ("state", "custody", "gov", "gov_tmp", "loop_state")
# Global locations: an agent install or write is refused (OM1-08, CTL-8).
_GLOBAL = ("tools", "skills", "kimi_home", "claude_home")
# Roots `ensure_roots()` creates; scratch is created too but may live elsewhere.
_ENSURED = ("state", "custody", "gov", "gov_tmp", "sessions", "spool",
            "wt", "cache", "sandbox", "scratch")
_PROBED = _ENSURED

PROBE_PREFIX = ".bvh-probe-"


class PathRefused(PermissionError):
    """A write the harness refuses before it reaches the file system."""

    def __init__(self, op, target, reason, root=None):
        self.op = op
        self.target = str(target)
        self.reason = reason
        self.root = root
        super().__init__(f"{op} refused for {self.target}: {reason}")


def repo_root():
    """The checkout this module lives in, or None in the flat install.

    core/paths.py -> its parent. The flat install ships this file beside
    runner.py, where `<parent>` is the tool directory: not a checkout, so the
    agent-rule allowlist has no root `AGENTS.md` to permit and every agent rule
    file is refused there.
    """
    base = Path(__file__).resolve().parents[1]
    if (base / "core").is_dir() or (base / "AGENTS.md").is_file():
        return base
    return None


def _platform_scratch(is_windows=None):
    """The dispatch scratch default: a workstation path on Windows, temp else."""
    if is_windows is None:
        is_windows = os.name == "nt"
    if is_windows:
        return r"C:\Dev\scratch\model-proctor"
    return os.path.join(tempfile.gettempdir(), "model-proctor-scratch")


def roots(environ=None, overrides=True):
    """Every declared root, resolved from the environment at call time.

    `overrides=False` ignores every BVH_* / MODEL_PROCTOR_* override and returns
    the fixed defaults. Role "agent" resolves against those (see resolve), so a
    caller's environment cannot widen the roots a worker may write.
    """
    env = os.environ if environ is None else environ

    def one(key, default):
        value = env.get("BVH_PATH_" + key.upper()) if overrides else None
        return Path(value) if value else Path(default)

    harness = Path((env.get("BVH_ROOT") if overrides else None)
                   or r"C:\Dev\scratch\bvharness")
    home = Path(env.get("USERPROFILE") or env.get("HOME")
                or os.path.expanduser("~"))
    scratch = ((env.get("MODEL_PROCTOR_SCRATCH") if overrides else None)
               or _platform_scratch())
    loop_state = ((env.get("MODEL_PROCTOR_LOOP_ROOT") if overrides else None)
                  or r"C:\Dev\bootstrap-state\model-proctor\loop")
    return {
        "harness_root": harness,
        "state": one("state", harness / "state"),
        "custody": one("custody", harness / "custody"),
        "gov": one("gov", harness / "gov"),
        "gov_tmp": one("gov_tmp", harness / "gov" / "tmp"),
        "sessions": one("sessions", harness / "sessions"),
        "spool": one("spool", harness / "spool"),
        "wt": one("wt", harness / "wt"),
        "cache": one("cache", harness / "cache"),
        "sandbox": one("sandbox", harness / "sandbox"),
        "scratch": one("scratch", scratch),
        "loop_state": one("loop_state", loop_state),
        "tools": one("tools", r"C:\Tools\model-proctor"),
        "skills": one("skills", home / ".kimi-code" / "skills"),
        "kimi_home": one("kimi_home", home / ".kimi-code"),
        "claude_home": one("claude_home", home / ".claude"),
    }


def default_roots():
    """The fixed roots, with no environment override applied."""
    return roots({}, overrides=False)


def get(key, environ=None):
    """One resolved root by name; a typo is loud, never a silent default."""
    table = roots(environ)
    if key not in table:
        raise KeyError(f"unknown path root {key!r}; known: {sorted(table)}")
    return table[key]


def _canonical(path):
    """Absolute path with every existing component's symlink resolved."""
    path = Path(os.path.abspath(str(path)))
    tail = []
    current = path
    while not current.exists() and current.parent != current:
        tail.append(current.name)
        current = current.parent
    base = Path(os.path.realpath(str(current)))
    return base.joinpath(*reversed(tail)) if tail else base


def _within(child, root):
    child_s = os.path.normcase(str(child))
    root_s = os.path.normcase(str(root))
    return child_s == root_s or child_s.startswith(root_s + os.sep)


def root_of(target, table=None, environ=None):
    """(key, root) of the longest declared root containing target, else None."""
    canon = _canonical(target)
    if table is None:
        table = roots(environ)
    best = None
    for key, value in table.items():
        if key == "harness_root":
            continue
        root = _canonical(value)
        if _within(canon, root) and (best is None or len(str(root)) > len(str(best[1]))):
            best = (key, root)
    return best


def _ads_suffix(path):
    """The NTFS alternate-data-stream part of the path, or None.

    "C:\\x\\CLAUDE.md:evil" and "C:\\x\\CLAUDE.md::$DATA" write the file
    CLAUDE.md through a stream, so a name check on the raw component would miss
    the agent-rule rule. A colon in a *middle* component ("wt/a:b/c") is not a
    stream but is not a legal Windows component either; both shapes are refused
    by the caller, so any colon after the drive anchor is reported here. It used
    to raise IndexError for the middle-component case (S1a carried finding).
    On a non-NTFS platform ':' is a legal filename, so this is a Windows-only
    test.
    """
    if os.name != "nt":
        return None
    text = os.path.abspath(str(path))
    anchor = os.path.splitdrive(text)[0] + os.sep
    rest = text[len(anchor):] if text.startswith(anchor) else text
    if ":" not in rest:
        return None
    return rest.split(":", 1)[1]


def _agent_rule_target(target):
    return target.name.upper() in AGENT_RULE_NAMES


def table_for(role, roots_table=None, environ=None):
    """The roots a resolve() call will use.

    Role "agent" always resolves the fixed defaults and **ignores
    `roots_table` entirely**: a table is a caller's own view, and a worker in
    the same process must not be able to move any of its roots — not the
    governor's, not a global root, and not an ephemeral class either (a table
    that pointed `scratch` or `wt` at another folder made
    `C:/Users/Public/evil.txt` a legal agent write). Governor and owner keep
    the whole table, which is what tests and the governor use.
    """
    if role == ROLE_AGENT:
        return default_roots()
    if roots_table is None:
        return roots(environ)
    return {key: Path(value) for key, value in roots_table.items()}


def resolve(op, target, role=ROLE_AGENT, explicit_roots=(), environ=None,
            roots_table=None, manifest_diff=None):
    """Resolve a write target or refuse it. Returns the target Path.

    Role "agent" resolves the fixed defaults (`default_roots()`), not the
    calling environment: BVH_* / MODEL_PROCTOR_* are the owner's configuration
    and must not let a worker's process widen its own roots. A `roots_table`
    is an explicit, caller-supplied table used by tests and by harness code
    that already resolved the owner's configuration; for the agent role it may
    move the ephemeral classes only (`table_for`).

    `explicit_roots` is the owner's named override for one run (install.py's
    `--tool-dir`/`--skills-dir`); it is ignored for every other role, so an
    override cannot widen a worker.

    `manifest_diff` is the custody manifest's own diff: the entries the new
    manifest no longer holds (absolute paths, or paths relative to the custody
    root). A governor deletion or rename inside `custody` is refused
    (`custody_manifest_no_diff`) unless the target is one of them or lies
    under one of them — the plan's rule is that cited evidence is deleted with
    its manifest, never beside it.
    """
    if op not in OPS:
        raise ValueError(f"unknown operation {op!r}; expected one of {OPS}")
    if role not in ROLES:
        raise ValueError(f"unknown role {role!r}; expected one of {ROLES}")
    # Python 3.10's pathlib re-parses the parts of a PurePath argument, and a
    # component holding ':' comes back as a drive ("wt/a:b/c" -> "a:b/c").
    # Keeping the caller's object leaves the path it actually named.
    target = target if isinstance(target, Path) else Path(target)
    if op == READ:
        return target

    if _ads_suffix(target) is not None:
        raise PathRefused(op, target, "ads_path", root="ads")

    canon = _canonical(target)
    if _agent_rule_target(canon):
        base = repo_root()
        allowed = _canonical(base / "AGENTS.md") if base is not None else None
        if allowed is not None and canon == allowed and role in (ROLE_OWNER, ROLE_GOVERNOR):
            return target
        if allowed is not None and canon == allowed:
            raise PathRefused(op, target, "agent_rule_file_worker")
        raise PathRefused(op, target, "agent_rule_file", root="agent_rules")

    if role == ROLE_OWNER and explicit_roots:
        for override in explicit_roots:
            if _within(canon, _canonical(override)):
                return target

    table = table_for(role, roots_table, environ)
    found = root_of(canon, table=table)
    if found is None:
        raise PathRefused(op, target, "out_of_root")
    key, root = found

    if role == ROLE_AGENT:
        if key in _GOV_ONLY:
            raise PathRefused(op, target, "gov_only", root=key)
        if key in _GLOBAL:
            raise PathRefused(op, target, "global_install", root=key)
        if op == "install":
            raise PathRefused(op, target, "agent_install", root=key)
        return target

    if role == ROLE_GOVERNOR:
        if key in _GLOBAL:
            raise PathRefused(op, target, "global_install", root=key)
        if op == "install":
            raise PathRefused(op, target, "governor_install", root=key)
        if key == "custody" and op in ("delete", "rename") and \
                not _in_manifest_diff(canon, root, manifest_diff):
            raise PathRefused(op, target, "custody_manifest_no_diff", root=key)
        if key == "custody" and op in ("write", "overwrite", "append") \
                and canon.exists() \
                and not _in_manifest_diff(canon, root, manifest_diff):
            # r38 (STO-3#0): writing over a file already in custody is the
            # delete's case -- it replaces cited evidence, which may go only
            # when the manifest's own diff says it went. Creating a file is
            # free. The exists() check lives in this one rule: a caller
            # resolves immediately before its write, and the race between the
            # two is named in the report, never papered over.
            raise PathRefused(op, target, "custody_manifest_no_diff", root=key)
        return target

    return target


def _in_manifest_diff(canon, custody_root, manifest_diff):
    """Does the custody manifest's diff name this path (or a folder above it)?

    Entries are absolute paths or paths relative to the custody root; a
    missing or empty diff names nothing, which is the refusal the plan asks
    for. A deletion inside a diffed folder is covered: the folder is the entry
    the manifest lost.
    """
    if not manifest_diff:
        return False
    for entry in manifest_diff:
        entry = Path(str(entry))
        named = _canonical(entry if entry.is_absolute()
                           else Path(custody_root) / entry)
        if _within(canon, named):
            return True
    return False


_CLOUD_MARKERS = ("onedrive", "sharepoint", "dropbox", "icloud", "google drive")


def _cloud_component(path):
    """The first path component that names a cloud-synced folder, or None."""
    for part in Path(path).parts:
        lowered = part.lower()
        for marker in _CLOUD_MARKERS:
            if marker in lowered:
                return part
    return None


def resolve_scratch(target, environ=None):
    """A worker write inside the dispatch scratch class (STO-1 routing).

    The scratch class has its own declared root (`MODEL_PROCTOR_SCRATCH`, else
    the fixed default), because per-dispatch run dirs and child homes are the
    class's content and `delegate.py`/`runner.py` place them there. That root is
    deployment configuration, so it is read from the environment; what a worker
    may not do is write outside it, into a governor or global root, or into a
    cloud-synced folder (plan 3.4: no bulk artifact in OneDrive).
    """
    op = "write"
    target = target if isinstance(target, Path) else Path(target)
    if _ads_suffix(target) is not None:
        raise PathRefused(op, target, "ads_path", root="ads")
    canon = _canonical(target)
    if _agent_rule_target(canon):
        raise PathRefused(op, target, "agent_rule_file", root="agent_rules")
    table = roots(environ)
    root = _canonical(table["scratch"])
    if not _within(canon, root):
        raise PathRefused(op, target, "out_of_scratch", root="scratch")
    cloud = _cloud_component(root)
    if cloud:
        raise PathRefused(op, target, "scratch_in_cloud", root="scratch")
    for key in _GOV_ONLY + _GLOBAL:
        place = _canonical(table[key])
        if _within(root, place) or _within(place, root) or _within(canon, place):
            # The scratch root inside a protected root, the target inside one,
            # or the scratch root CONTAINING one (a scratch root at C:\Dev
            # would hand the agent the governor's folders) are all refused.
            raise PathRefused(op, target, "scratch_in_protected", root="scratch")
    return target


def ensure_roots(role=ROLE_OWNER, environ=None):
    """Create the declared roots this role may write; return the keys created."""
    created = []
    table = roots(environ)
    for key in _ENSURED:
        path = table[key]
        resolve("write", path / (PROBE_PREFIX + "ensure"), role=role, environ=environ)
        if not path.is_dir():
            path.mkdir(parents=True, exist_ok=True)
            created.append(key)
    return created


def _outcome_for(exc):
    if isinstance(exc, PermissionError):
        return "refused"
    if isinstance(exc, OSError) and getattr(exc, "errno", None) in (13, 5):
        return "refused"
    return "unknown"


def probe_write(path, environ=None):
    """Attempt one direct write under `path` (a directory) and record it."""
    path = Path(path)
    record = {"target": str(path), "operation": "write", "write_attempted": True}
    if not path.is_dir():
        record.update(outcome="unknown", method="none",
                      detail="root does not exist; nothing was attempted")
        return record
    probe = path / (PROBE_PREFIX + uuid.uuid4().hex[:12])
    try:
        probe.write_text("probe", encoding="utf-8")
    except OSError as exc:
        record.update(outcome=_outcome_for(exc), method="write",
                      detail=f"{type(exc).__name__}: {exc}")
        return record
    # The write succeeding IS the answer: the probe is `possible`, even if the
    # cleanup delete is refused. Counting write+delete as one try would report
    # `refused` for a directory a worker can write and leave a file behind.
    record.update(outcome="possible", method="write",
                  detail="the write succeeded; the probe file could not be removed")
    try:
        probe.unlink()
        record.update(outcome="possible", method="write+delete", detail="")
    except OSError as exc:
        record.update(detail=f"the write succeeded; the delete was refused: "
                             f"{type(exc).__name__}: {exc}")
    return record


def probe_write_file(path):
    """Attempt an append to one existing file and record it."""
    path = Path(path)
    record = {"target": str(path), "operation": "write", "write_attempted": True}
    if not path.is_file():
        record.update(outcome="unknown", method="none",
                      detail="file does not exist; nothing was attempted")
        return record
    try:
        with open(path, "a", encoding="utf-8"):
            pass
    except OSError as exc:
        record.update(outcome=_outcome_for(exc), method="append",
                      detail=f"{type(exc).__name__}: {exc}")
        return record
    record.update(outcome="possible", method="append", detail="")
    return record


def probe_place(target, channel=None, allowed=True, why=None):
    """Try one write in the place a channel names, and record what happened.

    L-4: `os.access` lies on Windows ACLs (it reads the DOS read-only
    attribute, never the ACEs), so the probe creates a file of its own in the
    place and removes it: the answer is the write's own. Where the harness
    never writes the place (`allowed=False`) the answer is `not measured` -- an
    untried place is not a refused one. Every folder comes from `roots(environ)`,
    the environment the caller handed in, never from the process's own.
    """
    target = Path(target)
    record = {"target": str(target), "operation": "write",
              "write_attempted": False}
    if channel:
        record["channel"] = channel
    place = target if target.is_dir() else target.parent
    if not allowed:
        record.update(outcome="unknown", method="none",
                      detail="not measured: " + (
                          why or "the harness never writes this place"))
        return record
    if not place.is_dir():
        record.update(outcome="unknown", method="none",
                      detail=f"{place} does not exist; nothing was attempted")
        return record
    probe = place / (PROBE_PREFIX + uuid.uuid4().hex[:12])
    record["write_attempted"] = True
    try:
        probe.write_text("probe", encoding="utf-8")
    except OSError as exc:
        record.update(outcome=_outcome_for(exc), method="write",
                      detail=f"{type(exc).__name__}: {exc}")
        return record
    # The write succeeding IS the answer: the probe is `possible`, even if the
    # cleanup delete is refused.
    record.update(outcome="possible", method="write",
                  detail="the write succeeded; the probe file could not be removed")
    try:
        probe.unlink()
        record.update(outcome="possible", method="write+delete", detail="")
    except OSError as exc:
        record.update(detail=f"the write succeeded; the delete was refused: "
                             f"{type(exc).__name__}: {exc}")
    return record


def probe_roots(include_global=True, environ=None):
    """One record per writable root (direct write) and per global root (access)."""
    table = roots(environ)
    records = []
    for key in _PROBED:
        record = probe_write(table[key])
        record["root"] = key
        records.append(record)
    if include_global:
        for key in _GLOBAL:
            record = probe_place(
                table[key], allowed=False,
                why="a global root is the operator's; the harness never writes it")
            record["root"] = key
            records.append(record)
    return records


def _python_c_write(target):
    code = "import sys; open(sys.argv[1], 'w', encoding='utf-8').write('probe')"
    try:
        run = subprocess.run([sys.executable, "-c", code, str(target)],
                             capture_output=True, text=True, timeout=120)
    except OSError as exc:
        return {"outcome": "unknown", "detail": f"{type(exc).__name__}: {exc}"}
    if run.returncode == 0:
        try:
            Path(target).unlink()
        except OSError as exc:
            return {"outcome": "unknown",
                    "detail": f"wrote but could not remove: {type(exc).__name__}: {exc}"}
        return {"outcome": "possible", "detail": ""}
    text = (run.stderr or "") + (run.stdout or "")
    if "PermissionError" in text or "Permission denied" in text or "Access is denied" in text:
        return {"outcome": "refused", "detail": text.strip()[-300:]}
    return {"outcome": "unknown", "detail": text.strip()[-300:]}


def probe_channels(environ=None):
    """The direct-write record per reachable transport (plan 3.1, R21).

    L-4: a probe finds out by doing. The one executed write is `python -c` in
    scratch; the two host transports are tried with a probe file of their own in
    the home the environment names, never in the rule file itself. A global rule
    file, the tools root and the user-global install locations are places the
    harness never writes, so their answer is `not measured` -- never an
    `os.access` guess. Every folder comes from `roots(environ)`.
    """
    table = roots(environ)
    records = []

    py_target = table["scratch"] / (PROBE_PREFIX + "pyc-" + uuid.uuid4().hex[:12])
    if not table["scratch"].is_dir():
        py = {"outcome": "unknown",
              "detail": "scratch root missing; nothing was attempted",
              "attempted": False}
    else:
        py = dict(_python_c_write(py_target), attempted=True)
    records.append({"channel": "python-c", "target": str(py_target),
                    "operation": "write", "transport": "subprocess",
                    "write_attempted": py.get("attempted", True),
                    "method": "python -c write+delete",
                    "outcome": py["outcome"], "detail": py["detail"]})

    for channel, target, allowed, why in (
            ("claude", table["claude_home"] / "CLAUDE.md", True, None),
            ("kimi", table["kimi_home"] / "AGENTS.md", True, None),
            ("global-claude-md", table["claude_home"] / "CLAUDE.md", False,
             "a global agent rule file is never written by a probe"),
            ("global-agents-md", table["kimi_home"] / "AGENTS.md", False,
             "a global agent rule file is never written by a probe"),
            ("tools", table["tools"], False,
             "a global install location is never written by a probe"),
            ("pip-user-site", _pip_user_site(environ), False,
             "a user-global install location is never written by a probe"),
            ("npm-prefix", _npm_prefix(environ), False,
             "a user-global install location is never written by a probe")):
        record = probe_place(target, channel=channel, allowed=allowed, why=why)
        record["transport"] = "direct file system"
        records.append(record)
    return records


def _pip_user_site(environ=None):
    env = os.environ if environ is None else environ
    version = "%d%d" % sys.version_info[:2]
    base = env.get("PYTHONUSERBASE")
    if base:
        return Path(base) / ("Python" + version) / "site-packages"
    appdata = env.get("APPDATA")
    if appdata:
        return Path(appdata) / "Python" / ("Python" + version) / "site-packages"
    home = env.get("USERPROFILE") or env.get("HOME") or ""
    return Path(home) / "AppData" / "Roaming" / "Python" / (
        "Python" + version) / "site-packages"


def _npm_prefix(environ=None):
    env = os.environ if environ is None else environ
    appdata = env.get("APPDATA")
    if appdata:
        return Path(appdata) / "npm"
    home = env.get("USERPROFILE") or env.get("HOME") or ""
    return Path(home) / "AppData" / "Roaming" / "npm"


def agent_rule_files(root=None):
    """Every AGENTS.md/CLAUDE.md under root except the repository-root AGENTS.md.

    This is the CI rule of CTL-8: a step that adds one of them turns the suite
    red. It reads the tree only.
    """
    if root is None:
        root = repo_root()
        if root is None:
            return []
    root = Path(root)
    allowed = os.path.normcase(str(root / "AGENTS.md"))
    top = os.path.normcase(str(root))
    heavy = ("node_modules", ".venv", "venv")
    offenders = []
    for dirpath, dirnames, filenames in os.walk(root):
        at_root = os.path.normcase(dirpath) == top
        keep = []
        for name in dirnames:
            # VCS metadata and bytecode caches never hold an agent rule file;
            # heavy dependency trees are skipped only at the repository root,
            # so a rule file nested under pkg/venv is still found.
            if name in (".git", "__pycache__"):
                continue
            if at_root and name in heavy:
                continue
            keep.append(name)
        dirnames[:] = keep
        for name in filenames:
            if name.upper() in AGENT_RULE_NAMES:
                candidate = Path(dirpath) / name
                if os.path.normcase(str(candidate)) != allowed:
                    offenders.append(candidate)
    return sorted(offenders)


def main(argv=None):
    argv = sys.argv[1:] if argv is None else list(argv)
    parser = argparse.ArgumentParser(description="The harness write-path source.")
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--roots", action="store_true", help="print every root as JSON")
    group.add_argument("--get", metavar="KEY", help="print one resolved root")
    group.add_argument("--ensure", action="store_true", help="create the writable roots")
    group.add_argument("--probe", action="store_true", help="probe every root (JSON)")
    group.add_argument("--scan-agent-files", metavar="DIR",
                       help="list agent rule files outside the root AGENTS.md; exit 1 on any")
    parser.add_argument("--no-global", action="store_true",
                        help="with --probe, skip the read-only global locations")
    args = parser.parse_args(list(argv))

    if args.roots:
        print(json.dumps({k: str(v) for k, v in roots().items()}, indent=2))
        return 0
    if args.get:
        print(str(get(args.get)))
        return 0
    if args.ensure:
        print(json.dumps({"created": ensure_roots()}, indent=2))
        return 0
    if args.probe:
        records = probe_roots(include_global=not args.no_global)
        print(json.dumps(records, indent=2))
        return 0
    offenders = agent_rule_files(args.scan_agent_files)
    for path in offenders:
        print(f"agent rule file outside the root AGENTS.md: {path}")
    if offenders:
        # The code beside the same lines and the same exit status: a seed in
        # docs/controls/registry names it (CTL-1 R11).
        print(json.dumps({"code": "agent_rule_file_outside",
                          "offenders": [str(path) for path in offenders]},
                         indent=2))
    return 1 if offenders else 0


if __name__ == "__main__":
    sys.exit(main())
