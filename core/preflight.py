#!/usr/bin/env python3
"""preflight — `versions.lock.json` checked before launch (RUN-1, R115).

RUN-1: "launch only after codified preflight; config fails on surface without
producer". The lock names the four components the harness runs on — Kimi Code,
Superpowers, gitleaks, Python — with their version and licence, and a sha256
where one artifact exists to hash. The preflight reads each one **read-only**
from this machine and refuses the launch when the reading does not match:

  * a different version is a mismatch, named with both values;
  * a locked sha256 with an unreadable or different hash is a mismatch;
  * a component that cannot be read is a mismatch, not a pass (CTL-2);
  * a lock that does not name a component is a broken lock: the preflight
    refuses before it launches anything.

The Kimi Code entry is the host-capability gate: the harness's session adapter
depends on that host version (S3's receipt is void when it changes). Its sha256
is null in the shipped lock because the host is a signed desktop bundle — the
version is what is checked, and that limit is stated in the report rather than
papered over.

CLI:
  python core/preflight.py [--lock PATH] [--json]
Exit 0 = all four match; 4 = refused (every problem printed); 2 = bad usage.
The readings are always taken from this machine; there is no option that lets a
caller state them (r49). A test injects them through `check(lock, observed)`.

Stdlib only, Python 3.10.
"""
import argparse
import hashlib
import json
import os
import subprocess
import sys
from pathlib import Path

SCHEMA = "bvh.versions/v1"
REQUIRED = ("kimi_code", "superpowers", "gitleaks", "python")
# The control ids this module declares, read by core/control_registry.py.
CONTROLS = ("ctl-run-1-preflight-lock",)
EXIT_OK = 0
EXIT_REFUSED = 4
DEFAULT_LOCK_NAME = "versions.lock.json"


class LockRefused(RuntimeError):
    """The launch is refused: the lock, or the machine, does not match it."""

    def __init__(self, problems):
        self.problems = list(problems)
        super().__init__("; ".join(self.problems))


def _paths_module():
    import importlib.util
    path = Path(os.path.dirname(os.path.abspath(__file__))) / "paths.py"
    spec = importlib.util.spec_from_file_location("_preflight_paths", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def default_lock_path():
    """`versions.lock.json` at the repo root, or beside this file (flat install)."""
    here = Path(os.path.dirname(os.path.abspath(__file__)))
    for candidate in (here.parent / DEFAULT_LOCK_NAME, here / DEFAULT_LOCK_NAME):
        if candidate.is_file():
            return candidate
    return here.parent / DEFAULT_LOCK_NAME


def load_lock_from(data):
    """Validate a lock object; raise LockRefused naming what is wrong."""
    problems = []
    if not isinstance(data, dict):
        raise LockRefused(["lock: not an object"])
    if data.get("schema") != SCHEMA:
        problems.append(f"lock: schema is {data.get('schema')!r}, expected {SCHEMA!r}")
    components = data.get("components")
    if not isinstance(components, dict):
        problems.append("lock: components is missing")
        components = {}
    for name in REQUIRED:
        entry = components.get(name)
        if not isinstance(entry, dict):
            problems.append(f"lock: component {name} is missing")
            continue
        if not isinstance(entry.get("version"), str) or not entry["version"]:
            problems.append(f"lock: component {name} has no version")
        if not isinstance(entry.get("licence"), str) or not entry["licence"]:
            problems.append(f"lock: component {name} has no licence")
        sha = entry.get("sha256")
        if sha is not None and (not isinstance(sha, str) or len(sha) != 64):
            problems.append(f"lock: component {name}'s sha256 is not a sha256")
    if problems:
        raise LockRefused(problems)
    return data


def load_lock(path=None):
    path = Path(path) if path is not None else default_lock_path()
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except OSError as exc:
        raise LockRefused([f"lock: {path} cannot be read: {exc}"]) from None
    except ValueError as exc:
        raise LockRefused([f"lock: {path} is not valid JSON: {exc}"]) from None
    return load_lock_from(data)


def _version_matches(locked, seen):
    """A two-part locked version compares major.minor; three parts are exact."""
    locked_parts = str(locked).split(".")
    seen_parts = str(seen).split(".")
    if len(locked_parts) >= 3:
        return locked_parts == seen_parts
    return locked_parts[:2] == seen_parts[:2]


def check(lock, observed):
    """Every mismatch between the lock and the readings, as named problems."""
    problems = []
    components = lock.get("components", {})
    for name in REQUIRED:
        entry = components.get(name)
        if entry is None:
            problems.append(f"{name}: not in the lock")
            continue
        seen = observed.get(name)
        if seen is None:
            problems.append(f"{name}: not observed")
            continue
        if seen.get("error"):
            problems.append(f"{name}: unreadable ({seen['error']})")
            continue
        actual = seen.get("version")
        if not actual:
            problems.append(f"{name}: observed with no version")
            continue
        if not _version_matches(entry["version"], actual):
            problems.append(f"{name}: locked {entry['version']}, observed {actual}")
        locked_sha = entry.get("sha256")
        if locked_sha:
            actual_sha = seen.get("sha256")
            if not actual_sha:
                problems.append(f"{name}: sha256 not read (locked {locked_sha[:12]}...)")
            elif actual_sha != locked_sha:
                problems.append(f"{name}: sha256 locked {locked_sha[:12]}..., "
                                f"observed {actual_sha[:12]}...")
    return problems


def require(lock, observed):
    problems = check(lock, observed)
    if problems:
        raise LockRefused(problems)
    return {"ok": True, "checked": list(REQUIRED)}


def _sha256_file(path):
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _kimi_home(environ):
    paths = _paths_module()
    return Path(paths.get("kimi_home", environ or os.environ))


def _observe_kimi_code(environ):
    home = _kimi_home(environ)
    instances = home / "server" / "instances"
    best = None
    try:
        files = sorted(instances.glob("*.json"))
    except OSError:
        files = []
    for path in files:
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if not isinstance(data, dict) or not data.get("host_version"):
            continue
        stamp = data.get("heartbeat_at") or data.get("started_at") or 0
        if best is None or stamp > best[0]:
            best = (stamp, data)
    if best is None:
        return {"error": f"no readable host instance under {instances}"}
    return {"version": str(best[1]["host_version"]), "sha256": None,
            "sha256_source": "not hashed: the host is a signed app bundle; "
                             "its version is the gate", "source": str(instances)}


def _run_version(candidate):
    """Ask one candidate binary for its version.

    A `.cmd`/`.bat` is run through the command interpreter (Windows does not
    start a batch as an image); every other candidate is started itself. L-5:
    what it answers is checked (exit 0, its own name) before a version is read.
    AF-1: the real gitleaks answers its bare number to `version` and `gitleaks
    version X` to `--version`; the reader needs the name, so it asks the second.
    """
    if candidate.suffix.lower() in (".cmd", ".bat"):
        argv = [os.environ.get("COMSPEC") or "cmd.exe", "/c", str(candidate),
                "--version"]
    else:
        argv = [str(candidate), "--version"]
    return subprocess.run(argv, capture_output=True, text=True, timeout=120)


def _observe_gitleaks(environ):
    paths = _paths_module()
    tools = Path(paths.get("tools", environ or os.environ))
    # Plan 3.4 puts the tools in C:\Tools and the harness's own flat install in
    # C:\Tools\model-proctor, so gitleaks is looked for beside that install
    # (C:\Tools\gitleaks) as well as under it. The configured folders are the
    # operator's: nothing outside them is searched.
    # Deliberately NOT `shutil.which`: a second gitleaks on PATH (this machine
    # has 8.30.1 under WinGet) would shadow the pinned binary and make the
    # check pass on bytes the lock never named.
    candidates = (tools / "gitleaks.exe", tools / "gitleaks",
                  tools / "gitleaks.cmd", tools / "gitleaks.bat",
                  tools.parent / "gitleaks" / "gitleaks.exe",
                  tools.parent / "gitleaks.exe")
    for candidate in candidates:
        if candidate.is_file():
            break
    else:
        return {"error": f"gitleaks is not installed under {tools} or "
                         f"{tools.parent}"}
    try:
        run = _run_version(candidate)
    except OSError as exc:
        return {"error": f"{type(exc).__name__}: {exc}"}
    text = (run.stdout or "") + (run.stderr or "")
    # L-5: the answer must be the program's own. A copied `git.exe` named
    # gitleaks answered `git version 2.53.0...` and was read as gitleaks; a
    # program that fails its own `--version` says nothing about the version.
    if run.returncode != 0:
        return {"error": f"{candidate} did not answer `--version` (exit "
                         f"{run.returncode}): {text.strip()[:120]!r}"}
    if "gitleaks" not in text.lower():
        return {"error": f"{candidate} does not name itself gitleaks: "
                         f"{text.strip()[:120]!r}"}
    version = None
    for token in text.replace("\n", " ").split():
        cleaned = token.strip().lower().lstrip("v")
        if cleaned and cleaned[0].isdigit() and "." in cleaned:
            version = cleaned
            break
    if not version:
        return {"error": f"gitleaks version unreadable from {text.strip()[:120]!r}"}
    try:
        sha = _sha256_file(candidate)
    except OSError as exc:
        sha = None
    return {"version": version, "sha256": sha, "source": str(candidate)}


def _skill_pins_module():
    import importlib.util
    path = Path(os.path.dirname(os.path.abspath(__file__))) / "skill_pins.py"
    spec = importlib.util.spec_from_file_location("_preflight_skill_pins", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _observe_superpowers(environ):
    # One place defines where the plugin lives: `skill_pins.plugin_root`, which
    # the seed uses too, so the preflight and the seed cannot drift apart.
    paths = _paths_module()
    manifest = _skill_pins_module().manifest_path(paths.get("skills", environ or os.environ))
    try:
        data = json.loads(manifest.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        return {"error": f"the Superpowers plugin manifest is unreadable: "
                         f"{type(exc).__name__}"}
    if not isinstance(data, dict) or not data.get("version"):
        return {"error": f"{manifest} has no version"}
    return {"version": str(data["version"]), "sha256": None,
            "source": str(manifest)}


def _observe_python(environ):
    return {"version": "%d.%d.%d" % sys.version_info[:3], "sha256": None,
            "source": "the running interpreter"}


_OBSERVERS = {
    "kimi_code": _observe_kimi_code,
    "superpowers": _observe_superpowers,
    "gitleaks": _observe_gitleaks,
    "python": _observe_python,
}


def observe(kind, environ=None):
    """Read one component from this machine; an error is recorded, not raised."""
    if kind not in _OBSERVERS:
        raise KeyError(f"unknown component {kind!r}; known: {sorted(_OBSERVERS)}")
    return _OBSERVERS[kind](environ)


def observe_all(environ=None):
    return {name: observe(name, environ) for name in REQUIRED}


def main(argv=None):
    argv = sys.argv[1:] if argv is None else list(argv)
    parser = argparse.ArgumentParser(description="Refuse launch on a version mismatch.")
    parser.add_argument("--lock", default=None, help="versions.lock.json to check")
    parser.add_argument("--json", action="store_true", help="print the report as JSON")
    args = parser.parse_args(argv)
    try:
        lock = load_lock(args.lock)
    except LockRefused as exc:
        problems = exc.problems
    else:
        # r49 (RUN-1#3, RUN-5#1): the command measures this machine. A reading
        # handed in by the caller is not a measurement, and the seam tests use
        # is the function's `check(lock, observed)` -- never a command option.
        observed = observe_all()
        problems = check(lock, observed)
    report = {"ok": not problems, "problems": problems,
              # The refusal's code, beside the same problems and exit code: a
              # seed in docs/controls/registry names it (CTL-1 R11).
              "code": None if not problems else "preflight_refused",
              "lock": str(args.lock or default_lock_path())}
    if args.json:
        print(json.dumps(report, indent=2))
    elif problems:
        print("preflight REFUSED:")
        for problem in problems:
            print(f"  {problem}")
    else:
        print(f"preflight ok: {', '.join(REQUIRED)} match {report['lock']}")
    return EXIT_OK if not problems else EXIT_REFUSED


if __name__ == "__main__":
    sys.exit(main())
