#!/usr/bin/env python3
"""A planted machine for the launch preflight — the shipped command measures it.

r49 (RUN-1#3, RUN-5#1): `core/preflight.py`, `launch_gate.py` and `run_lease.py`
take no readings from their caller; they read the four components from this
machine. A test that needs a machine the lock matches therefore builds one and
lets the **ship's own observer** read it:

  * `tools/gitleaks.cmd` — a batch that exits 0 and answers as the real program
    does: the bare number to `version`, "gitleaks version 9.9.9" to `--version`
    (L-5: the observer requires the program's own name and exit);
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
import sys
from pathlib import Path

KIMI = "2.11.0"
SUPERPOWERS = "7.0.1"
LICENCES = {"kimi_code": "proprietary", "superpowers": "MIT",
            "gitleaks": "MIT", "python": "PSF-2.0"}


def plant(root, *, gitleaks=None, kimi=KIMI, superpowers=SUPERPOWERS,
          skills=None):
    """Write the planted machine under `root`; return the environment for it."""
    root = Path(root)
    root.mkdir(parents=True, exist_ok=True)
    tools = root / "tools"
    tools.mkdir(parents=True, exist_ok=True)
    # L-5/AF-1: the observer asks `--version` and requires exit 0 and the
    # program's own name; the planted gitleaks is a batch that answers both
    # forms as the real program does.
    version = gitleaks or "9.9.9"
    (tools / "gitleaks.cmd").write_text(
        "@echo off\r\n"
        "if \"%~1\"==\"version\" (echo " + version + ") else "
        "(echo gitleaks version " + version + ")\r\n"
        "@exit /b 0\r\n",
        encoding="ascii", newline="")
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
