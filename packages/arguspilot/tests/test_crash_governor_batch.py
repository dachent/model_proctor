#!/usr/bin/env python3
"""LED-4#3: a landed batch of two, killed after the merge and before its row.

The clause (plan R24; `docs/traceability/at-registry.json`, part LED-4#3): *a
landed batch is attributed*. The batch is the shipped merge path — the train
script `core/merge_train.py`, started by the tick's bar stage
(`gov/bar_hook.py::_train`) on a real bare repository, composed and landed with
`--land` — and "its row" is the hook's own record of the numbers that landed
(`bar-drift.json`'s `bar.landed`), which `bar/train.py::_batch_numbers` reads out
of the script's report.

One governor process, its own pid recorded by the launcher, is killed after the
batch stands on the remote and before any later tick read the report. The
restart is the same command, once. What the node requires: both members are
attributed after it (the record holds 1 and 2), the base did not move again, and
no second batch was started.

The reader's red for this clause is the number extraction itself:
`bar/train.py:105` (`number = one.get("number")`) removed leaves every batch
empty of numbers, so the restart attributes nothing — the report's cut list
carries that line.

Run: python -m unittest test_crash_governor_batch -v
"""
import json
import os
import shutil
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

import test_crash_governor_kit as kit  # noqa: E402

import platform_double  # noqa: E402

#: The sprint branch the train lands into (the bar judges `main` and
#: `integration/...` only) and the two members' branches.
BASE_REF = "integration/batch"
MEMBERS = ("pr/1", "pr/2")

#: The machine's git first: the fixture's checkout is a real repository.
GIT = kit.gov_kit.real_git()


def git(folder, *argv):
    done = subprocess.run([GIT, "-C", str(folder)] + [str(one) for one in argv],
                          capture_output=True, text=True, timeout=300)
    if done.returncode != 0:
        raise AssertionError("git %s: %s" % (" ".join(argv),
                                             (done.stderr or "")[-400:]))
    return (done.stdout or "").strip()


def bare_remote(folder):
    """A bare remote: the base branch, and one commit per member on top of it."""
    remote = Path(folder) / "remote.git"
    work = Path(folder) / "seed"
    work.mkdir(parents=True, exist_ok=True)
    subprocess.run([GIT, "init", "--bare", "--quiet", str(remote)], check=True,
                   capture_output=True, text=True, timeout=300)
    subprocess.run([GIT, "init", "--quiet", str(work)], check=True,
                   capture_output=True, text=True, timeout=300)
    git(work, "config", "user.email", "seed@example.invalid")
    git(work, "config", "user.name", "seed")
    (work / "README.md").write_text("the base\n", encoding="utf-8")
    git(work, "add", "-A")
    git(work, "commit", "--quiet", "-m", "the base")
    git(work, "branch", "-M", BASE_REF)
    git(work, "remote", "add", "origin", str(remote))
    git(work, "push", "--quiet", "origin", BASE_REF)
    base = git(work, "rev-parse", "HEAD")
    heads = {}
    for index, name in enumerate(MEMBERS, start=1):
        git(work, "checkout", "--quiet", "-B", name, BASE_REF)
        (work / ("member%d.py" % index)).write_text("x = %d\n" % index,
                                                    encoding="utf-8")
        git(work, "add", "-A")
        git(work, "commit", "--quiet", "-m", "member %d" % index)
        git(work, "push", "--quiet", "origin", name)
        heads[name] = git(work, "rev-parse", "HEAD")
    git(work, "checkout", "--quiet", BASE_REF)
    return remote, base, heads


class BatchWorld(kit.World):
    """The kit's world with a train: a real remote, its two PRs, and a bar block."""

    def write_config(self):
        body = super().write_config()          # the kit's world and its platform
        self.remote, self.base_sha, self.heads = bare_remote(self.tmp / "train-remote")
        self.seed_platform()
        body["bar"] = {
            "account": "gh-app:%s" % platform_double.APP,
            "bases": [BASE_REF], "refs": [BASE_REF],
            "accounts": {"owner": ["owner-account-1"], "agent": ["agent-bot"],
                         "governor": ["gh-app:%s" % platform_double.APP]},
            "settle": 5,
            "train": {"branch": BASE_REF, "app": "svc-bvh-gov",
                      "remote": str(self.remote),
                      "work": str(self.tmp / "train-work"),
                      "runs": str(self.tmp / "train-runs"),
                      "run_cmd": '"%s" -c pass' % sys.executable.replace("\\", "/"),
                      "land": True,
                      "lease": str(self.tmp / "train-lease.json"),
                      "timeout_s": 120},
        }
        self.config_path.write_text(json.dumps(body, indent=1, sort_keys=True),
                                    encoding="utf-8")
        self.body = body
        return body

    def seed_platform(self):
        """The platform's own two pull requests, at the remote's own commits."""
        state = platform_double.platform()
        state.branches[BASE_REF] = self.base_sha
        for number, name in enumerate(MEMBERS, start=1):
            sha = self.heads[name]
            state.branches[name] = sha
            state.commits[sha] = {"tree": "tree-member-%d" % number,
                                  "message": "member %d" % number,
                                  "parents": [self.base_sha]}
            state.trees["tree-member-%d" % number] = dict(
                state.trees["tree-base"])
            state.add_pr(name, BASE_REF, "member %d" % number, "")
            # MRG-3's rule 1: a PR enters on the run that was green on its own
            # head, so the platform holds one (the project's own job name) and
            # the train's own run store holds the record that run id names
            state.runs["run-%d" % number] = {
                "sha": sha, "status": "completed", "conclusion": "success",
                "started_at": "2026-12-24T12:00:00Z",
                "jobs": [{"name": "suites", "conclusion": "success"}]}
            runs = Path(self.tmp) / "train-runs"
            runs.mkdir(parents=True, exist_ok=True)
            (runs / ("run-%d.json" % number)).write_text(
                json.dumps({"run_id": "run-%d" % number, "sha": sha,
                            "status": "success", "log": ""}, indent=1),
                encoding="utf-8")
        platform_double.save(state, self.host_path)
        self.host = state

    def command(self, once=True):
        """The shipped command; without `--once` the loop the task runs."""
        import py_start
        argv = [str(self.pid_path), "--config", str(self.config_path)]
        argv += ["--once"] if once else ["--interval", "60"]
        return py_start.start(sys.executable, self.launcher, argv)

    # -- what the far side holds -----------------------------------------
    def base_head(self):
        return git(self.remote, "rev-parse", "refs/heads/%s" % BASE_REF)

    def merged(self):
        """The members whose head stands on the base: the batch, by the remote."""
        out = []
        for name in MEMBERS:
            named = git(self.remote, "rev-parse", self.heads[name])
            check = subprocess.run(
                [GIT, "-C", str(self.remote), "merge-base", "--is-ancestor",
                 named, "refs/heads/%s" % BASE_REF],
                capture_output=True, text=True, timeout=300)
            if check.returncode == 0:
                out.append(int(name.split("/")[-1]))
        return sorted(out)

    def report(self):
        """The train script's own report, read from the file its marker names."""
        try:
            marker = json.loads((Path(self.roots.state) / "train-run.json")
                                .read_text(encoding="utf-8-sig"))
        except (OSError, ValueError):
            return None
        path = Path(str(marker.get("report") or ""))
        if not str(path) or not path.is_file():
            return None
        try:
            return json.loads(path.read_text(encoding="utf-8-sig"))
        except ValueError:
            return None

    def landed(self):
        """The hook's own row for the batch: the numbers it recorded as landed.

        They live under the digest of the repository and base that landed them
        (`bar.scopes[<digest>].landed`), which is `bar/train.records_home`'s
        answer for this train block -- the product's own, not a guess here.
        """
        import train as train_module
        path = Path(self.roots.state) / "bar-drift.json"
        if not path.is_file():
            return None
        try:
            body = json.loads(path.read_text(encoding="utf-8-sig"))
        except ValueError:
            return None
        bar = body.get("bar") or {}
        scope = train_module.records_home(self.body["bar"]["train"])
        mine = (bar.get("scopes") or {}).get(scope) or {}
        return sorted(mine.get("landed") or [])

    def train_pages(self):
        """The pages the tick's train made: their own keys, from the ledger."""
        return [row["entity_id"] for row in
                self.rows("SELECT entity_id FROM events WHERE kind='page' "
                          "AND entity_id LIKE 'train:%'")]


class Landed(unittest.TestCase):
    """One batch of two, one killed governor, one restart."""

    def world(self):
        world = BatchWorld()
        self.addCleanup(world.close)
        return world

    def test_the_landed_batch_is_attributed_after_the_kill(self):
        world = self.world()
        proc = world.start(once=False)         # the loop: it outlives its first tick
        self.assertEqual(int(proc.pid_recorded), proc.pid)

        landed = kit.wait_for(
            lambda: world.report() is not None
            and [one.get("number") for one in
                 ((world.report() or {}).get("batches") or [{}])[0].get("merges")
                 or ()] == [1, 2],
            timeout=180, interval=0.2)
        self.assertTrue(landed,
                        "the shipped train did not land a batch of two: %r"
                        % ((world.report() or {}).get("batches"),))
        at_kill = world.merged()
        self.assertEqual(at_kill, [1, 2],
                         "the members did not stand on the base at the kill: %r"
                         % (at_kill,))
        self.assertIn(world.landed(), (None, []),
                      "the batch's row was written before the kill: %r"
                      % (world.landed(),))
        killed = world.kill(proc)
        self.assertNotEqual(killed["returncode"], 0,
                            "the governor was not killed: %s" % (killed,))
        base_at_kill = world.base_head()

        note = world.tick_once()               # the restart, the shipped command
        self.assertEqual(note["returncode"], 0,
                         "the restart did not finish: %s"
                         % (note["stderr"][-1500:],))
        self.assertEqual(world.landed(), [1, 2],
                         "the landed batch is not attributed: %r (the train's "
                         "own pages: %r)"
                         % (world.landed(), world.train_pages()))
        self.assertEqual(world.train_pages(), [],
                         "the restart paged the train instead of reading its "
                         "record: %r" % (world.train_pages(),))
        self.assertEqual(world.base_head(), base_at_kill,
                         "the restart moved the base again")
        self.assertEqual(world.merged(), [1, 2],
                         "the restart merged something else")


if __name__ == "__main__":
    unittest.main()
