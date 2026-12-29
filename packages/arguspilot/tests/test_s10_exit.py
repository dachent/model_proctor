"""H1: one exit, three places -- the process, the brief and --json-out.

Eight bad output files, present in all three arms *before* the record is
collected, so the compare measures them: whatever the verdict turns out to be, the
process's exit is the number the brief prints and the number in the JSON.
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

PY = sys.executable
GOOD = {"schema": "bvh.replay.output/1", "family": "R1",
        "corpus_sha256": "c" * 64, "verdict": "PASS", "owner_step": "S2",
        "counts": {"pass": 1, "fail": 0, "not_measured": 0}, "quiet_cases": 1,
        "cases": [{"case_id": "R1-unit", "path": "R1-unit.jsonl", "family": "R1",
                   "status": "pass", "rows": 9, "sha256": "d" * 64,
                   "owner_step": "S2", "detail": ""}], "sidecars": []}

BAD = {
    "empty": b"",
    "not an object": b"[]",
    "no keys": b"{}",
    "half written": json.dumps(GOOD).encode()[:-7],
    "incomplete": json.dumps(dict(GOOD, verdict="INCOMPLETE")).encode(),
    "not measured": json.dumps(dict(GOOD, verdict="not_measured")).encode(),
    "an unknown word": json.dumps(dict(GOOD, verdict="OK")).encode(),
    "fail": json.dumps(dict(GOOD, verdict="FAIL")).encode(),
}


def setUpModule():
    lib.shop()


def tearDownModule():
    lib.close_shop()


class BadFiles(unittest.TestCase):
    maxDiff = None

    def scene(self, data):
        """An honest sprint whose three arms carry `data` before it is collected."""
        shop = lib.shop()
        line = shop.line().pr(11, {"src/basket.py": "def add():\n    return 3\n"})
        one = Evidence(line).host(host_run(7001, CI, "success", start=2),
                                  host_run(8001, PINNED, "success", start=1))
        for arm in (one.a, one.r, one.b):
            arm["outputs"] = {R1: data, R3: data}
        shop.flush()
        self.assertEqual(one.collect().exit, 0)
        return one

    def test_the_process_the_brief_and_the_json_name_one_exit(self):
        with tempfile.TemporaryDirectory(prefix="ab-exit-") as folder:
            for name, data in BAD.items():
                with self.subTest(name):
                    one = self.scene(data)
                    out = Path(folder) / (name.replace(" ", "-") + ".json")
                    done = subprocess.run(
                        [PY, "-B", str(PKG / "ab_verdict.py"), "gate",
                         "--record", str(one.record), "--json-out", str(out)],
                        capture_output=True, text=True, timeout=600, env=lib.ENV)
                    self.assertIn(done.returncode, (1, 3), done.stderr[-600:])
                    written = json.loads(out.read_text(encoding="utf-8"))
                    stated = [line for line in done.stdout.splitlines()
                              if line.startswith("exit ")]
                    self.assertEqual(stated, ["exit %d" % done.returncode],
                                     done.stdout[-800:])
                    self.assertEqual(written["exit"], done.returncode,
                                     "the JSON and the process disagree")
                    self.assertIn("not a pass", done.stdout)

    def test_a_whole_file_beside_a_bad_one_still_names_the_bad_one(self):
        with tempfile.TemporaryDirectory(prefix="ab-exit-") as folder:
            shop = lib.shop()
            line = shop.line().pr(11, {"src/basket.py": "def add():\n    return 4\n"})
            one = Evidence(line).host(host_run(7001, CI, "success", start=2),
                                      host_run(8001, PINNED, "success", start=1))
            for arm in (one.a, one.r, one.b):
                arm["outputs"] = {R1: json.dumps(GOOD).encode(),
                                  R3: BAD["empty"]}
            shop.flush()
            self.assertEqual(one.collect().exit, 0)
            done = subprocess.run(
                [PY, "-B", str(PKG / "ab_verdict.py"), "gate", "--record",
                 str(one.record)], capture_output=True, text=True, timeout=600,
                env=lib.ENV)
            self.assertEqual(done.returncode, 3, done.stdout[-800:])
            self.assertIn(R3, done.stdout)
            self.assertIn("exit 3", done.stdout)


if __name__ == "__main__":
    unittest.main()
