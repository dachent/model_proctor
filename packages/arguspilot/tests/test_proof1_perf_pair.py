#!/usr/bin/env python3
"""PUB-1d#1 on the shipped reader: a perf claim without its paired timer is refused.

The audit (recut rc-1) found the named tests refusing a missing candidate or a
repeat in stored work counts, through a stand-in script that prints a fixed
string, and never showing that a claim which is otherwise acceptable loses its
verdict when the paired timing is not what rests under it. So the store here is
real (a measurement row the runner would write, its script committed in a real
tree), the claim is the reader's own document, and the shipped `check` verb
answers:

* one timed run is not a pair: attempt 1 is refused, and the same row at attempt
  2 is the control that stands;
* a candidate's own clock is not the answer: results that carry only the
  candidate's seconds are refused as no counted work.

Red when one attempt is read as a pair, or when a clock reading counts as work.
"""
import hashlib
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

_HERE = Path(__file__).resolve().parent
if str(_HERE) not in sys.path:
    sys.path.insert(0, str(_HERE))

import _support  # noqa: E402

if str(_support.PKG) not in sys.path:
    sys.path.insert(0, str(_support.PKG))
if str(_support.REPO_ROOT / "core") not in sys.path:
    sys.path.insert(0, str(_support.REPO_ROOT / "core"))

import state_schema  # noqa: E402

TOOL = _support.PKG / "perf_claim.py"
SCRIPT = "print('a counted pair')\n"
SCRIPT_PATH = "tests/fixtures/perf/time_pair.py"
MEASUREMENT = "M-pair"
GIT_ENV = dict(os.environ, GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1")


def git(tree, *argv):
    done = subprocess.run(["git", "-C", str(tree), *argv], capture_output=True,
                          text=True, env=GIT_ENV, timeout=120)
    if done.returncode != 0:
        raise AssertionError("fixture: git %s: %s" % (argv, done.stderr[-400:]))
    return done.stdout.strip()


class Bed(unittest.TestCase):
    """A tree holding the timing script, and a store holding one measurement."""

    def setUp(self):
        self.work = Path(tempfile.mkdtemp(prefix="proof-perf-"))
        self.addCleanup(__import__("shutil").rmtree, self.work, ignore_errors=True)
        self.tree = self.work / "tree"
        script = self.tree / SCRIPT_PATH
        script.parent.mkdir(parents=True)
        script.write_text(SCRIPT, encoding="utf-8", newline="")
        git(self.tree, "init", "-q")
        git(self.tree, "add", "-A")
        git(self.tree, "-c", "user.email=seed@example.invalid",
            "-c", "user.name=seed", "commit", "-q", "-m", "the timing script")
        self.commit = git(self.tree, "rev-parse", "HEAD")
        self.digest = hashlib.sha256(SCRIPT.encode("utf-8")).hexdigest()

    def store(self, results, attempt=2, origin="runner"):
        database = self.work / ("control-%d-%s.db" % (attempt, origin))
        conn = state_schema.open_control(database, create=True,
                                         at="2026-12-24T09:00:00Z")
        try:
            conn.execute(
                "INSERT INTO definitional_rulings (id, question, owner_verbatim, "
                "condition_state, created_at) VALUES ('D-2', 'which arm is "
                "faster', 'the owner says so', 'OPEN', '2026-12-24T09:00:00Z')")
            conn.execute(
                "INSERT INTO events (id, seq, at, kind, entity_type, entity_id, "
                "revision_after, payload) VALUES (?, 1, '2026-12-24T09:04:00Z', "
                "'measurement', 'measurement', ?, 0, ?)",
                ("measurement:%s:create:1" % MEASUREMENT, MEASUREMENT,
                 json.dumps({"origin": origin})))
            conn.execute(
                "INSERT INTO measurements (id, definitional_id, attempt_no, "
                "script_path, script_sha256, script_commit, run_by, started_at, "
                "ended_at, results, discriminating, refused_reason) VALUES "
                "(?, 'D-2', ?, ?, ?, ?, 'runner', '2026-12-24T09:00:00Z', "
                "'2026-12-24T09:04:00Z', ?, 1, NULL)",
                (MEASUREMENT, attempt, SCRIPT_PATH, self.digest, self.commit,
                 json.dumps(results)))
            conn.commit()
        finally:
            conn.close()
        return database

    def claim(self, database, results):
        named = self.work / ("claim-%s.json" % Path(database).stem)
        named.write_text(json.dumps({
            "schema": "bvh.perf.claim/1", "claim_id": "c-1",
            "statement": "the two arms differ in their measured work",
            "arms": ["fast", "slow"],
            "measurement": {"measurement_id": MEASUREMENT,
                            "script_sha256": self.digest,
                            "script_commit": self.commit,
                            "results": results}}), encoding="utf-8")
        done = subprocess.run(
            [sys.executable, "-B", str(TOOL), "check", "--claim", str(named),
             "--store", str(database), "--repo", str(self.tree)],
            capture_output=True, text=True, timeout=300,
            env={**GIT_ENV, "PYTHONDONTWRITEBYTECODE": "1"})
        return done, json.loads(done.stdout)


PAIRED = {"fast": {"steps": 1}, "slow": {"steps": 2}}
CLOCK = {"fast": {"seconds": 2}, "slow": {"seconds": 9}}


class Pair(Bed):
    """The pair the claim rests on, and what a claim without it answers."""

    def test_the_same_claim_with_one_timed_run_is_refused(self):
        """Red: one run of the pair is read as a pair."""
        once = self.store(PAIRED, attempt=1)
        done, answer = self.claim(once, PAIRED)
        self.assertEqual(done.returncode, 1, done.stdout + done.stderr)
        self.assertFalse(answer.get("paired"), answer)
        self.assertEqual(answer.get("code"), "perf_unpaired", answer)
        self.assertIn("one attempt", answer.get("detail") or "", answer)

    def test_the_same_claim_over_a_pair_stands(self):
        """The control: attempt 2 of the same row, and the claim is a measurement."""
        pair = self.store(PAIRED)
        done, answer = self.claim(pair, PAIRED)
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertTrue(answer.get("paired"), answer)
        self.assertEqual(answer.get("measurement_id"), MEASUREMENT)

    def test_a_candidate_s_own_clock_is_not_the_claim_s_evidence(self):
        """Red: the candidate's seconds stand in for the pair's counted work."""
        clock = self.store(CLOCK)
        done, answer = self.claim(clock, CLOCK)
        self.assertEqual(done.returncode, 1, done.stdout + done.stderr)
        self.assertFalse(answer.get("paired"), answer)
        self.assertIn("no counted work", answer.get("detail") or "", answer)


if __name__ == "__main__":
    unittest.main()
