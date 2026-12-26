"""MRG-2: the pre-push manifest, the cheapest-first run, and what it never does.

A push runs the cheap checks the repository names in `.bvh/prepush.json`, cheapest
first, and stops at the first failure. It never runs the full suite and never
takes the suite lease (R23), so a push never waits for a run and cannot hold a
full run out: a push that goes while a run holds the lease goes through, and says
so in its report.

The Python is the manifest's (3.10 for this repository, R24). A push under
another interpreter is an **environment failure** and no code finding: the
result says so in one field, and nothing is reported as a failing test.
"""
import json
import os
import subprocess
import sys
from typing import NamedTuple

_HERE = os.path.dirname(os.path.abspath(__file__))
_REPO = os.path.dirname(os.path.dirname(os.path.dirname(_HERE)))
_PKG = os.path.dirname(_HERE)
_CORE = os.path.join(_REPO, "core")
for _path in (_CORE, _PKG):
    if _path not in sys.path:
        sys.path.insert(0, _path)

import interfaces as ifc  # noqa: E402
import inventory as inventory_module  # noqa: E402
import refusal  # noqa: E402

INTERFACE = "Manifest"

#: The controls this module is the live implementation of (CTL-1).
CONTROLS = ("ctl-mrg-2-prepush-version",)
#: What a push may spend on one step before it is called hung, not slow.
STEP_TIMEOUT_S = 300
LOG_TAIL = 1200


class ManifestRefused(refusal.BarRefused):
    """The manifest itself cannot be used; nothing is run."""


class Prepush(NamedTuple):
    """What a push ran: the steps, their exits, and what it did not run."""

    ok: bool
    ran: tuple = ()
    failed: str = ""
    problems: tuple = ()
    environment: str = ""
    lease_held: bool = False
    log: str = ""

    @property
    def codes(self):
        return [one.code for one in self.problems]

    def as_dict(self):
        return {"ok": self.ok, "ran": [dict(one) for one in self.ran],
                "failed": self.failed, "environment": self.environment,
                "lease_held": self.lease_held, "log": self.log,
                "problems": [one.as_dict() for one in self.problems]}


def _parts(version):
    out = []
    for part in str(version or "").split("."):
        if not part.isdigit():
            return None
        out.append(int(part))
    return tuple(out)


def python_ok(one, running=None):
    """The manifest's Python against the one running this push, part by part."""
    running = running or "%d.%d.%d" % sys.version_info[:3]
    wanted = str(getattr(one, "python", "") or "").strip()
    if not wanted:
        return refusal.make("manifest_missing", inventory_module.PREPUSH_PATH,
                            "the manifest appoints no Python")
    have, want = _parts(running), _parts(wanted)
    if have is None or want is None:
        return refusal.make("environment_failure", str(running),
                            "a version this module cannot read")
    same = have[:len(want)] == want
    if not same:
        return refusal.make("environment_failure",
                            "python %s, the manifest's %s" % (running, wanted),
                            "an environment failure, not a code finding")
    return None


def reasons(one):
    """Why the manifest cannot drive a push, before anything is run."""
    out = list(inventory_module.reasons(one))
    if one is None:
        return out
    if not getattr(one, "steps", ()):
        out.append(refusal.make("manifest_missing",
                                inventory_module.PREPUSH_PATH,
                                "a project's push runs no cheap step"))
    return out


def run(one, *, runner=None, held=None, cwd=None, timeout_s=STEP_TIMEOUT_S):
    """The steps cheapest first, first failure stops; the lease is never taken."""
    problems = tuple(reasons(one))
    if problems:
        return Prepush(False, problems=problems)
    stop = python_ok(one)
    if stop is not None:
        return Prepush(False, problems=(stop,),
                       environment="%s (%s)" % (stop.subject, stop.detail))
    runner = runner or _subprocess
    lease_held = bool(held() if callable(held) else False)
    ran = []
    for step in one.cheap():
        code, log = runner(step, cwd, timeout_s)
        ran.append({"name": step.name, "job": step.job, "exit": code})
        if code != 0:
            return Prepush(False, tuple(ran), step.name,
                           (refusal.make("step_failed", step.name,
                                         "the step exited %s" % code),),
                           "", lease_held, log[-LOG_TAIL:])
    return Prepush(True, tuple(ran), "", (), "", lease_held, "")


def _subprocess(step, cwd, timeout_s):
    """The shipped runner: one command, one deadline, its tail kept."""
    command = list(step.command)
    if command and command[0] == "python":
        command[0] = sys.executable
    try:
        done = subprocess.run(command, cwd=cwd or os.getcwd(),
                              capture_output=True, text=True,
                              timeout=timeout_s)
    except subprocess.TimeoutExpired:
        return 124, "the step did not finish in %ss" % timeout_s
    except OSError as exc:
        return 127, "%s: %s" % (type(exc).__name__, exc)
    return done.returncode, (done.stdout or "") + (done.stderr or "")


def applied(one):
    """The facts a registry seed states: the cheapest step names and the Python."""
    if one is None:
        return {}
    return {"python": one.python,
            "steps": [{"name": step.name, "job": step.job,
                       "cost_s": step.cost_s} for step in one.cheap()]}


def load(body, prepush_body=None, source=inventory_module.PATH,
         workflow_bodies=None):
    """Parse the files a push reads; the inventory module owns the shapes."""
    return inventory_module.parse(body, prepush_body, source=source,
                                  workflow_bodies=workflow_bodies)


def dumps(one):
    return json.dumps(applied(one), sort_keys=True)


if __name__ == "__main__":
    import cli

    ARGV = sys.argv[1:]
    if not ARGV or ARGV[0] not in ("check", "suite", "prepush", "merge",
                                   "council", "drift"):
        ARGV = ['prepush'] + ARGV
    sys.exit(cli.main(ARGV))
