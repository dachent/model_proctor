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

# Governor-owned roots: an agent never writes them (plan 3.4 D2/D3, gov runtime).
_GOV_ONLY = ("state", "custody", "gov", "gov_tmp")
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


def roots(environ=None):
    """Every declared root, resolved from the environment at call time."""
    env = os.environ if environ is None else environ

    def one(key, default):
        value = env.get("BVH_PATH_" + key.upper())
        return Path(value) if value else Path(default)

    harness = Path(env.get("BVH_ROOT") or r"C:\Dev\scratch\bvharness")
    home = Path(env.get("USERPROFILE") or os.path.expanduser("~"))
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
        "scratch": one("scratch", env.get("MODEL_PROCTOR_SCRATCH")
                       or r"C:\Dev\scratch\model-proctor"),
        "loop_state": one("loop_state", env.get("MODEL_PROCTOR_LOOP_ROOT")
                          or r"C:\Dev\bootstrap-state\model-proctor\loop"),
        "tools": one("tools", r"C:\Tools\model-proctor"),
        "skills": one("skills", home / ".kimi-code" / "skills"),
        "kimi_home": one("kimi_home", home / ".kimi-code"),
        "claude_home": one("claude_home", home / ".claude"),
    }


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


def root_of(target, environ=None):
    """(key, root) of the longest declared root containing target, else None."""
    canon = _canonical(target)
    best = None
    for key, value in roots(environ).items():
        if key == "harness_root":
            continue
        root = _canonical(value)
        if _within(canon, root) and (best is None or len(str(root)) > len(str(best[1]))):
            best = (key, root)
    return best


def _agent_rule_target(target):
    return target.name.upper() in AGENT_RULE_NAMES


def resolve(op, target, role=ROLE_AGENT, explicit_roots=(), environ=None):
    """Resolve a write target or refuse it. Returns the target Path.

    `explicit_roots` is the owner's named override for one run (install.py's
    `--tool-dir`/`--skills-dir`); it is ignored for every other role, so an
    override cannot widen a worker.
    """
    if op not in OPS:
        raise ValueError(f"unknown operation {op!r}; expected one of {OPS}")
    if role not in ROLES:
        raise ValueError(f"unknown role {role!r}; expected one of {ROLES}")
    target = Path(target)
    if op == READ:
        return target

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

    found = root_of(canon, environ)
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
        return target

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
    try:
        probe.unlink()
        record.update(outcome="possible", method="write+delete", detail="")
    except OSError as exc:
        record.update(outcome="unknown", method="write+delete",
                      detail=f"wrote but could not remove: {type(exc).__name__}: {exc}")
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


def _existing_ancestor(path):
    current = Path(os.path.abspath(str(path)))
    while not current.exists() and current.parent != current:
        current = current.parent
    return current


def probe_access(target, channel=None):
    """Read-only check of a global location: is a write possible for this login?

    No file is created. `os.access(W_OK)` reads the effective access of the
    existing ancestor (a non-existent final component cannot be a symlink yet).
    """
    ancestor = _existing_ancestor(target)
    record = {
        "target": str(target),
        "operation": "write",
        "write_attempted": False,
        "method": f"os.access(W_OK) on {ancestor}; no write attempted",
    }
    if channel:
        record["channel"] = channel
    try:
        record["outcome"] = "possible" if os.access(str(ancestor), os.W_OK) else "refused"
    except OSError as exc:
        record["outcome"] = "unknown"
        record["detail"] = f"{type(exc).__name__}: {exc}"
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
            record = probe_access(table[key])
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

    A file write by the Claude host, the Kimi host or `python -c` is the same
    OS operation under one login, so the executed write probe is `python -c`
    and the host transports are recorded with a read-only access check, named
    as such. Nothing global is written.
    """
    table = roots(environ)
    records = []

    py_target = table["scratch"] / (PROBE_PREFIX + "pyc-" + uuid.uuid4().hex[:12])
    if not table["scratch"].is_dir():
        py = {"outcome": "unknown", "detail": "scratch root missing; nothing was attempted"}
    else:
        py = _python_c_write(py_target)
    records.append({"channel": "python-c", "target": str(py_target),
                    "operation": "write", "transport": "subprocess",
                    "write_attempted": True,
                    "method": "python -c write+delete",
                    "outcome": py["outcome"], "detail": py["detail"]})

    for channel, target, why in (
            ("claude", table["claude_home"] / "CLAUDE.md",
             "Claude host runs as the same login; python -c is the executed write probe"),
            ("kimi", table["kimi_home"] / "AGENTS.md",
             "Kimi host runs as the same login; python -c is the executed write probe"),
            ("global-claude-md", table["claude_home"] / "CLAUDE.md",
             "global agent rule file; never written by a probe"),
            ("global-agents-md", table["kimi_home"] / "AGENTS.md",
             "global agent rule file; never written by a probe"),
            ("tools", table["tools"].parent,
             "global install location; never written by a probe"),
            ("pip-user-site", _pip_user_site(),
             "user-global pip location; never installed into"),
            ("npm-prefix", _npm_prefix(),
             "user-global npm prefix; never installed into")):
        record = probe_access(target, channel=channel)
        record.update(transport="direct file system", detail=why)
        records.append(record)
    return records


def _pip_user_site():
    try:
        import site
        return Path(site.getusersitepackages())
    except Exception:
        return Path(os.environ.get("APPDATA", os.path.expanduser("~"))) / "Python"


def _npm_prefix():
    appdata = os.environ.get("APPDATA") or str(Path(os.path.expanduser("~")) / "AppData" / "Roaming")
    return Path(appdata) / "npm"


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
    offenders = []
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames if d not in
                       (".git", "__pycache__", "node_modules", ".venv", "venv")]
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
    return 1 if offenders else 0


if __name__ == "__main__":
    sys.exit(main())
