"""T1/T2 (the suites check of PR 192): plain outputs keep the compare's rule.

A sprint may name outputs of its own beside the four replay documents. Only a path
under `replay/` is judged as a replay document, and a spelling trick never makes
one plain. One test per answer: honest closes, a broken replay file refused in
all three readers, a plain output that differs judged by the compare.
"""
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from _support import PKG, REPO_ROOT, import_package

import_package()
CORE_TESTS = REPO_ROOT / "core" / "tests"
if str(CORE_TESTS) not in sys.path:
    sys.path.insert(0, str(CORE_TESTS))

import ab_acceptance_lib as lib  # noqa: E402
from ab_acceptance_lib import CI, PINNED, R1, R3, Evidence, host_run  # noqa: E402

sys.path.insert(0, str(REPO_ROOT / "core"))
import replay_suite  # noqa: E402

PY = sys.executable
PLAIN = "plots/tide.json"
REPLAY_FILE = "replay/r1.json"


def good(family="R1"):
    return json.dumps({
        "schema": "bvh.replay.output/1", "family": family,
        "corpus_sha256": "c" * 64, "verdict": "PASS", "owner_step": "S2",
        "counts": {"pass": 1, "fail": 0, "not_measured": 0}, "quiet_cases": 1,
        "cases": [{"case_id": family + "-unit", "path": family + "-unit.jsonl",
                   "family": family, "status": "pass", "rows": 9,
                   "sha256": "d" * 64, "owner_step": "S2", "detail": ""}],
        "sidecars": []}).encode()


def setUpModule():
    lib.shop()


def tearDownModule():
    lib.close_shop()


class Spellings(unittest.TestCase):
    def test_a_spelling_trick_never_makes_a_replay_output_plain(self):
        sep = chr(92)
        for path in ("replay/r1.json", "REPLAY/r1.json", "Replay/R1.JSON",
                     "replay" + sep + "r1.json", "./replay/r1.json",
                     "x/../replay/r1.json", "replay//r1.json"):
            with self.subTest(path):
                self.assertTrue(replay_suite.is_replay_output(path), path)
        for path in (PLAIN, "replayx/r1.json", "r1.json", "", None,
                     "replayish/../plots/tide.json"):
            with self.subTest(path):
                self.assertFalse(replay_suite.is_replay_output(path), path)


class PlainAndReplay(unittest.TestCase):
    maxDiff = None

    def sprint(self, replay_bytes=None, plain_bytes=None):
        """An honest A/B whose manifest names one plain and one replay output."""
        shop = lib.shop()
        line = shop.line(outputs=[REPLAY_FILE, R3, PLAIN]).pr(
            11, {"src/basket.py": "def add():\n    return 9\n"})
        one = Evidence(line).host(host_run(7001, CI, "success", start=2),
                                  host_run(8001, PINNED, "success", start=1))
        for arm in (one.a, one.r, one.b):
            arm["outputs"] = {REPLAY_FILE: replay_bytes or good(),
                              R3: good("R3"),
                              PLAIN: (plain_bytes or b'{"tide": 1}\n')}
        shop.flush()
        self.assertEqual(one.collect().exit, 0)
        return one

    def gate(self, one, folder):
        out = Path(folder) / "gate.json"
        done = subprocess.run(
            [PY, "-B", str(PKG / "ab_verdict.py"), "gate", "--record",
             str(one.record), "--json-out", str(out)],
            capture_output=True, text=True, timeout=600, env=lib.ENV)
        written = json.loads(out.read_text(encoding="utf-8")) if out.is_file() else {}
        return done, written

    def store(self, one, folder):
        database = lib.shop().database()
        record = json.loads(Path(one.record).read_text(encoding="utf-8"))
        candidate = record["facts"]["runs"]["candidate"]
        done = subprocess.run(
            [PY, "-B", str(REPO_ROOT / "core" / "sprint_ab.py"), "store",
             str(one.record), "--state", str(database), "--verdict-id", "V-1"],
            capture_output=True, text=True, timeout=600, env=lib.ENV)
        return done, database, candidate

    def done(self, database, candidate):
        return subprocess.run(
            [PY, "-B", str(PKG / "ab_verdict.py"), "done", "--state",
             str(database), "--sprint", "s1", "--tree", candidate["tree_sha"],
             "--manifest", candidate["manifest_sha256"]],
            capture_output=True, text=True, timeout=600, env=lib.ENV)

    def test_an_honest_sprint_with_a_plain_output_closes(self):
        with tempfile.TemporaryDirectory(prefix="plain-") as folder:
            one = self.sprint()
            gate, written = self.gate(one, folder)
            self.assertEqual(gate.returncode, 0, gate.stdout[-1200:])
            self.assertIn("a plain output, judged by the compare's own rule",
                          gate.stdout)
            self.assertEqual(written["outputs"][0]["state"], "PASS")
            stored, database, candidate = self.store(one, folder)
            self.assertEqual(stored.returncode, 0, stored.stdout[-800:] +
                             stored.stderr[-800:])
            asked = self.done(database, candidate)
            self.assertEqual(asked.returncode, 0, asked.stdout[-800:])
            self.assertTrue(json.loads(asked.stdout)["may_close"])

    def test_a_broken_replay_file_is_refused_by_all_three(self):
        with tempfile.TemporaryDirectory(prefix="plain-") as folder:
            one = self.sprint(replay_bytes=b"{}")
            gate, written = self.gate(one, folder)
            self.assertEqual(gate.returncode, 3, gate.stdout[-1200:])
            self.assertEqual(written["outputs"][0]["state"], "UNUSABLE")
            stored, database, candidate = self.store(one, folder)
            if stored.returncode == 2:
                # a good verdict over a broken replay file is refused, naming it
                self.assertIn("output:replay/r1.json",
                              stored.stdout + stored.stderr)
                return
            # a short run is a fact the store keeps; the item it writes is what
            # makes the Done refuse, so all three readers say the same thing
            self.assertEqual(stored.returncode, 0, stored.stdout[-800:])
            asked = self.done(database, candidate)
            self.assertEqual(asked.returncode, 1, asked.stdout[-600:])
            answer = json.loads(asked.stdout)
            self.assertFalse(answer["may_close"], answer)
            self.assertIn("output:replay/r1.json", answer["open_items"])

    def test_a_plain_output_that_differs_is_the_compare_s_own_answer(self):
        with tempfile.TemporaryDirectory(prefix="plain-") as folder:
            shop = lib.shop()
            line = shop.line(outputs=[REPLAY_FILE, R3, PLAIN]).pr(
                11, {"src/basket.py": "def add():\n    return 6\n"})
            one = Evidence(line).host(
                host_run(7001, CI, "success", start=2),
                host_run(8001, PINNED, "success", start=1))
            for arm in (one.a, one.r):
                arm["outputs"] = {REPLAY_FILE: good(), R3: good("R3"),
                                  PLAIN: b'{"tide": 1}\n'}
            one.b["outputs"] = {REPLAY_FILE: good(), R3: good("R3"),
                                PLAIN: b'{"tide": 2}\n'}
            shop.flush()
            self.assertEqual(one.collect().exit, 0)
            gate, _written = self.gate(one, folder)
            self.assertEqual(gate.returncode, 1, gate.stdout[-1200:])
            self.assertIn(PLAIN, gate.stdout)
            self.assertIn("undeclared", gate.stdout)


if __name__ == "__main__":
    unittest.main()
