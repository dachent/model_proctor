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
#: The machine-local list's file name, at the state root `core/paths.py` declares.
DENYLIST_NAME = "commit-denylist.json"

#: The controls this module is the live implementation of (CTL-1).
CONTROLS = ("ctl-mrg-2-prepush-version", "ctl-plan-1-3-commit-denylist")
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
    denylist: str = ""

    @property
    def codes(self):
        return [one.code for one in self.problems]

    def as_dict(self):
        return {"ok": self.ok, "ran": [dict(one) for one in self.ran],
                "failed": self.failed, "environment": self.environment,
                "lease_held": self.lease_held, "log": self.log,
                "denylist": self.denylist,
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


def run(one, *, runner=None, held=None, cwd=None, timeout_s=STEP_TIMEOUT_S,
        added=None, entries=None, list_state=""):
    """The commit's paths first, then the steps cheapest first; the lease is never taken."""
    for path, entry in denied(added, entries):
        return Prepush(False, (), path,
                       (refusal.make("commit_denied", path,
                                     "the machine-local list names %r" % entry),),
                       "", bool(held() if callable(held) else False), "")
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
                           "", lease_held, log[-LOG_TAIL:], list_state)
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


def denylist_path(environ=None):
    """Where the machine-local commit list lives: `core/paths.py`'s state root."""
    import paths as paths_module
    return paths_module.get("state", environ) / DENYLIST_NAME


def read_denylist(path=None, environ=None):
    """The list's entries, and whether a list was there at all.

    Only a **missing** list is not a refusal: nothing is denied, and the report
    says so (`absent`) rather than passing as if the list had been read. A list
    that is there and cannot be read, or whose shape is not a list of paths
    (an entry that is not a non-empty string included), is `unreadable:*` and
    the caller refuses: a denylist nobody could read denies nothing on a guess.
    """
    where = path or denylist_path(environ)
    try:
        with open(where, encoding="utf-8-sig") as handle:
            body = json.load(handle)
    except FileNotFoundError:
        return (), "absent", str(where)
    except (OSError, ValueError) as exc:
        return (), "unreadable:%s" % type(exc).__name__, str(where)
    if not isinstance(body, dict) or not isinstance(body.get("paths"), list):
        return (), "unreadable:shape", str(where)
    entries = body["paths"]
    if any(not isinstance(one, str) or not one.strip() for one in entries):
        return (), "unreadable:shape", str(where)
    return tuple(one for one in entries), "", str(where)


def added_paths(root, base=None):
    """The paths a push adds against `base`: committed and staged, renames to.

    One `git diff --cached` against the base compares the base with the index,
    so a committed change and a staged one both count and an unstaged edit does
    not. `-z --find-renames` keeps a path with a newline intact and reports a
    rename's **target**, which is the path the commit adds. A git that errors is
    a refusal: no path is a guess.
    """
    base = base or default_base(root)
    command = ["git", "-C", root, "diff", "--cached", "--name-status", "-z",
               "--find-renames", "--diff-filter=ACMR", str(base), "--"]
    try:
        done = subprocess.run(command, capture_output=True, text=True,
                              timeout=120)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise ManifestRefused("paths_unread",
                              "%s: %s" % (type(exc).__name__, exc))
    if done.returncode != 0:
        raise ManifestRefused(
            "paths_unread", "git diff against %s: %s"
            % (base, (done.stderr or done.stdout or "").strip()[-300:]))
    fields = (done.stdout or "").split("\0")
    out, index = [], 0
    while index < len(fields):
        status = fields[index].strip()
        if not status:
            index += 1
            continue
        if status[:1] in ("R", "C"):
            target = fields[index + 2] if index + 2 < len(fields) else ""
            out.append(target)
            index += 3
            continue
        path = fields[index + 1] if index + 1 < len(fields) else ""
        out.append(path)
        index += 2
    return tuple(one for one in out if one)


def default_base(root):
    """The base a push compares with: the upstream, else `origin/main`."""
    for argv in (["rev-parse", "--abbrev-ref", "--symbolic-full-name",
                  "@{upstream}"], ["rev-parse", "--verify", "origin/main"]):
        try:
            done = subprocess.run(["git", "-C", root] + argv,
                                  capture_output=True, text=True, timeout=60)
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise ManifestRefused("paths_unread",
                                  "%s: %s" % (type(exc).__name__, exc))
        if done.returncode == 0 and (done.stdout or "").strip():
            return done.stdout.strip()
    raise ManifestRefused(
        "paths_unread", "the push states no base: no upstream and no origin/main")


def _denied_by(rel, entries):
    """The entry that denies this path, whole; a folder ends in `/` or `/**`."""
    rel = str(rel).replace("\\", "/").strip("/")
    for entry in entries:
        one = entry.replace("\\", "/").strip()
        folder = one[:-3] if one.endswith("/**") else one.rstrip("/")
        if not folder:
            continue
        if rel == folder:
            return entry
        if (one.endswith("/") or one.endswith("/**")) and rel.startswith(
                folder + "/"):
            return entry
    return None


def denied(paths, entries):
    """(path, entry) for every added path the machine-local list names."""
    out = []
    for one in paths or ():
        hit = _denied_by(one, entries or ())
        if hit is not None:
            out.append((str(one), hit))
    return tuple(out)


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
