#!/usr/bin/env python3
"""A planted machine for the launch preflight — the shipped command measures it.

r49 (RUN-1#3, RUN-5#1): `core/preflight.py`, `launch_gate.py` and `run_lease.py`
take no readings from their caller; they read the four components from this
machine. A test that needs a machine the lock matches therefore builds one and
lets the **ship's own observer** read it:

  * `tools/gitleaks.exe` — a copy of this machine's real `git.exe` (every runner
    has one), so the observer's own run (`<tool> version`) answers "git version
    2.x…" and the observer's parser names a version: the command executes a tool
    and reads its answer, it is not told a number, and no cwd matters;
  * `kimi-home/server/instances/host.json` — the host instance file the observer
    reads (`host_version`);
  * `plugins/managed/superpowers/package.json` beside a skills root — the plugin
    manifest the observer reads (`version`).

The lock a test uses is then written from `preflight.observe_all(env)` — the
ship's own reading of the planted machine — so it holds on any runner: nothing
is typed that the command would not measure itself. The roots are the
`BVH_PATH_*` names `core/paths.py` already honours (the seed runner uses them).
"""
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

KIMI = "2.11.0"
SUPERPOWERS = "7.0.1"
LICENCES = {"kimi_code": "proprietary", "superpowers": "MIT",
            "gitleaks": "MIT", "python": "PSF-2.0"}


GIT_CANDIDATES = (
    Path("C:/Program Files/Git/mingw64/bin/git.exe"),
    Path("C:/Program Files/Git/bin/git.exe"),
    Path("C:/Program Files/Git/cmd/git.exe"),
    Path("C:/Program Files (x86)/Git/mingw64/bin/git.exe"),
    Path("C:/Program Files (x86)/Git/cmd/git.exe"),
)


def _answers_version(candidate):
    """Does the file answer `version` with a version-shaped token?"""
    try:
        run = subprocess.run([str(candidate), "version"], capture_output=True,
                             text=True, timeout=60)
    except (OSError, subprocess.SubprocessError):
        return False
    text = ((run.stdout or "") + (run.stderr or "")).replace("\n", " ")
    for token in text.split():
        cleaned = token.strip().lower().lstrip("v")
        if cleaned and cleaned[0].isdigit() and "." in cleaned:
            return True
    return False


def _planted_tool(tools):
    """Copy a real tool into `tools/gitleaks.exe` that answers `version` there.

    `git.exe version` prints "git version 2.43.0.…" whatever the cwd; a copy of
    this interpreter would need a `version` script in the caller's cwd, which the
    command's cwd decides. Every candidate is copied and **the copy is asked**:
    git's wrapper binary answers only inside its own install tree, so a candidate
    that answers where it stands can still fail as a copy. The harness's managed
    shim answers with a sentence, not a version, and fails the same test.
    """
    found = shutil.which("git")
    candidates = list(GIT_CANDIDATES) + ([Path(found)] if found else [])
    for candidate in candidates:
        if not candidate.is_file():
            continue
        try:
            shutil.copyfile(candidate, tools / "gitleaks.exe")
        except OSError:
            continue
        if _answers_version(tools / "gitleaks.exe"):
            return
    raise AssertionError("this machine has no executable that answers `version`")


def plant(root, *, gitleaks=None, kimi=KIMI, superpowers=SUPERPOWERS,
          skills=None):
    """Write the planted machine under `root`; return the environment for it."""
    root = Path(root)
    root.mkdir(parents=True, exist_ok=True)
    tools = root / "tools"
    tools.mkdir(parents=True, exist_ok=True)
    # the observer runs `<tool> version` and reads the first version-shaped token
    # of the answer: a real tool that answers it is the planted gitleaks
    _planted_tool(tools)
    home = root / "kimi-home"
    instances = home / "server" / "instances"
    instances.mkdir(parents=True, exist_ok=True)
    (instances / "host.json").write_text(
        json.dumps({"host_version": kimi, "heartbeat_at": 1}),
        encoding="utf-8")
    skills_root = Path(skills) if skills is not None else root / "skills"
    manifest = skills_root.parent / "plugins" / "managed" / "superpowers"
    manifest.mkdir(parents=True, exist_ok=True)
    (manifest / "package.json").write_text(
        json.dumps({"version": superpowers}), encoding="utf-8")
    return {"BVH_PATH_TOOLS": str(tools),
            "BVH_PATH_KIMI_HOME": str(home),
            "BVH_PATH_SKILLS": str(skills_root)}


def observed(env):
    """What the ship's own observer reads on this planted machine."""
    sys.path.insert(0, str(Path(__file__).resolve().parents[3] / "core"))
    import preflight
    seen = preflight.observe_all(dict(os.environ, **env))
    problems = [name for name in preflight.REQUIRED
                if not isinstance(seen.get(name), dict) or seen[name].get("error")]
    if problems:
        raise AssertionError("the planted machine is unreadable for %s: %r"
                             % (", ".join(problems), seen))
    return seen


def lock(where, env):
    """A versions lock naming exactly what the observer reads on the machine."""
    seen = observed(env)
    body = {"schema": "bvh.versions/v1", "components": {}}
    for name in ("kimi_code", "superpowers", "gitleaks", "python"):
        body["components"][name] = {"version": seen[name]["version"],
                                    "licence": LICENCES[name], "sha256": None}
    path = Path(where)
    path.write_text(json.dumps(body), encoding="utf-8")
    return path


def environ(env):
    """The process environment with the planted roots (never replacing it)."""
    out = dict(os.environ)
    out.update(env)
    return out
