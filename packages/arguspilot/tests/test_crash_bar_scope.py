#!/usr/bin/env python3
"""What the governor remembers belongs to one repository and one base.

The clause (plan R24, MRG-3; the outside reader's defects 2 and 3): *a landed
batch is attributed from the train's own records* — and the facts the governor
keeps between ticks (`landed`, `merged_from`, `merged_through`) belong to the
repository and base whose train wrote them, under the same digest the records
folder is filed under. The reader kept governor state and pointed the train at
another repository with the same base name: the tick attributed the first
repository's PR, although the second's base held neither member. And a real
train landed, after which git read the identical base head through the original
name, a trailing slash, changed case and the `.git`-less name — three alternate
spellings selected three different record folders and three restarted ticks
attributed nothing.

Two nodes, one cause each: another repository (defect 2), and another spelling of
the same repository (defect 3). Both run the shipped train script on a real bare
remote, then the shipped command (`gov/tick.py --config <file> --once`) over the
world the batch fixture builds. The attribution each node reads is the state
file's own answer for the spelling the config carries (`bar.scopes[<digest>]`),
which is the product's `bar/train.records_home` applied to that spelling.

Run: python -m unittest test_crash_bar_scope -v
"""
import json
import subprocess
import sys
import unittest
from pathlib import Path

_HERE = Path(__file__).resolve().parent
_PKG = _HERE.parent
_REPO = _PKG.parents[1]
for _path in (_HERE, _PKG, _PKG / "gov", _PKG / "bar", _REPO / "core"):
    if str(_path) not in sys.path:
        sys.path.insert(0, str(_path))

import test_crash_governor_kit as kit  # noqa: E402,F401 - a base by name
import test_crash_governor_batch as batch  # noqa: E402
import test_crash_governor_train as trained  # noqa: E402

import platform_double  # noqa: E402
import train as train_module  # noqa: E402

#: The base this bar's train lands into (the batch world's own).
BASE = batch.BASE_REF
GIT = batch.GIT


class ScopeWorld(trained.BatchWorld):
    """The batch world whose train block can be pointed at another repository."""

    def marker(self):
        """The run's marker: the file the tick reads an end of a run from."""
        return Path(self.roots.state) / train_module.RUN_NAME

    def bare(self, name):
        """A second bare repository: the same base branch, and no member."""
        remote = Path(self.tmp) / name
        work = Path(self.tmp) / ("seed-" + name)
        work.mkdir(parents=True, exist_ok=True)
        subprocess.run([GIT, "init", "--bare", "--quiet", str(remote)],
                       check=True, capture_output=True, text=True, timeout=300)
        subprocess.run([GIT, "init", "--quiet", str(work)], check=True,
                       capture_output=True, text=True, timeout=300)
        batch.git(work, "config", "user.email", "seed@example.invalid")
        batch.git(work, "config", "user.name", "seed")
        (work / "README.md").write_text("the other base\n", encoding="utf-8")
        batch.git(work, "add", "-A")
        batch.git(work, "commit", "--quiet", "-m", "the other base")
        batch.git(work, "branch", "-M", BASE)
        batch.git(work, "remote", "add", "origin", str(remote))
        batch.git(work, "push", "--quiet", "origin", BASE)
        return remote

    def git_reads(self, spelling):
        """Does git read this repository's base head through this spelling?"""
        done = subprocess.run([GIT, "ls-remote", str(spelling),
                               "refs/heads/%s" % BASE],
                              capture_output=True, text=True, timeout=120)
        return done.returncode == 0 and self.base_head() in (done.stdout or "")

    def hide_the_requests(self):
        """No open request on the base: the train stage has nothing to compose."""
        state = platform_double.load(self.host_path)
        for one in state.prs.values():
            one["state"] = "closed"
        platform_double.save(state, self.host_path)
        return state

    def point_at(self, remote, branch=None):
        """The train block's repository, as the next tick's config names it."""
        body = json.loads(self.config_path.read_text(encoding="utf-8"))
        body["bar"]["train"]["remote"] = str(remote)
        if branch is not None:
            body["bar"]["train"]["branch"] = str(branch)
        self.config_path.write_text(json.dumps(body, indent=1, sort_keys=True),
                                    encoding="utf-8")
        self.body = body
        return body["bar"]["train"]

    def held_by(self, remote=None):
        """The attribution the state file holds for the spelling the config names.

        The product answers by scope (`bar.scopes[<digest>]`, the digest the
        records folder is filed under). The flat `bar.landed` list is the layout
        this decision replaces, and is read as the same fact: a fixture that read
        only the new key would be red for a file's shape rather than for the two
        repositories it is here to tell apart.
        """
        path = Path(self.roots.state) / "bar-drift.json"
        try:
            body = json.loads(path.read_text(encoding="utf-8-sig"))
        except (OSError, ValueError):
            return []
        bar = body.get("bar") or {}
        block = dict(self.body["bar"]["train"])
        if remote is not None:
            block["remote"] = str(remote)
        scope = train_module.records_home(block)
        scopes = bar.get("scopes")
        if isinstance(scopes, dict) and scope in scopes:
            return sorted((scopes.get(scope) or {}).get("landed") or [])
        return sorted(bar.get("landed") or [])

    def attributed_now(self):
        """One shipped tick read of this config, and what it left attributed."""
        note = self.tick_once()
        if note["returncode"] != 0:
            raise AssertionError("the tick did not finish: %s"
                                 % (note["stderr"][-1500:],))
        return self.held_by()

    def landed_once(self):
        """The shipped train lands its batch of two; the requests then go quiet."""
        self.run_train()
        record = self.trained([1, 2])
        if record.get("state") != "landed":
            raise AssertionError("the shipped train landed nothing: %r"
                                 % (record,))
        if self.merged() != [1, 2]:
            raise AssertionError("the batch does not stand on the base: %r"
                                 % (self.merged(),))
        self.hide_the_requests()
        return record


class Foreign(unittest.TestCase):
    """Defect 2: a repository switch starts empty, and does not erase the other."""

    def test_another_repository_starts_empty_and_the_first_comes_back(self):
        world = ScopeWorld()
        self.addCleanup(world.close)
        world.landed_once()
        self.assertEqual(world.attributed_now(), [1, 2],
                         "the batch that landed is not attributed at all")
        other = world.bare("another")
        world.point_at(other)
        self.assertEqual(world.attributed_now(), [],
                         "the tick attributed a batch of another repository: the "
                         "facts of one (remote, base) live in the state file of "
                         "every repository")
        self.assertEqual(world.merged(), [1, 2],
                         "the switch merged something into the first base")
        world.point_at(world.remote)
        self.assertEqual(world.attributed_now(), [1, 2],
                         "the facts of the first repository were thrown away by a "
                         "visit to another one")


class Spellings(unittest.TestCase):
    """Defect 3: one repository is one spelling in the state file too."""

    def test_the_spellings_git_reads_are_one_repository(self):
        world = ScopeWorld()
        self.addCleanup(world.close)
        world.landed_once()
        remote = str(world.remote)
        # the `.git`-less name is a real path too: a bare copy of the same
        # repository stands there, so every spelling below is one git reads
        without = Path(remote[:-4])
        subprocess.run([GIT, "clone", "--bare", "--quiet", remote, str(without)],
                       check=True, capture_output=True, text=True, timeout=300)
        spellings = [("the original name", remote),
                     ("a trailing slash", remote + "/"),
                     ("changed case", remote.upper()),
                     ("no .git ending", str(without))]
        for label, spelling in spellings:
            if not world.git_reads(spelling):
                raise AssertionError("%s is not a spelling git reads: %r"
                                     % (label, spelling))
        # the run this landing left: its marker and its report are read again by
        # each restarted tick below, so the attribution is the records folder's
        # own answer for that spelling and not a set an earlier tick kept
        marker = world.marker()
        at_the_kill = marker.read_bytes()
        state = Path(world.roots.state) / "bar-drift.json"
        for label, spelling in spellings:
            world.point_at(spelling)
            if state.exists():
                state.unlink()                 # a restarted governor: no memory
            marker.write_bytes(at_the_kill)
            self.assertEqual(world.attributed_now(), [1, 2],
                             "%s selected another repository: the batch the train "
                             "landed is no longer attributed" % (label,))
        self.assertEqual(world.merged(), [1, 2], "a spelling moved the base")


if __name__ == "__main__":
    unittest.main()
