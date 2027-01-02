#!/usr/bin/env python3
"""AUT-4 R3 (S4-O10): the R3 alarm has a shipped caller -- a command, and a CI
step that judges the repository itself.

The rule (`closure_scope.scope_reduction` / `reduction_detector` / `run_r3`) and
its recordings existed; no tick, CLI or workflow ran them, so "the alarm fires
before the owner's own challenge" was proven by nobody in a shipped run. The
command is `python packages/arguspilot/closure_scope.py --r3 <corpus>
--sidecars <sidecars>`: exit 0 pass, 1 FAIL, 2 not_measured (a check that read
nothing is not a pass).
"""
import json
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

HERE = Path(__file__).resolve()
REPO = HERE.parents[3]
PKG = REPO / "packages" / "arguspilot"
COMMAND = PKG / "closure_scope.py"
CORPUS = PKG / "replay_corpus" / "fixtures"
SIDECARS = PKG / "replay_corpus" / "sidecars"


def run(*argv):
    return subprocess.run([sys.executable, "-B", str(COMMAND), *argv],
                          capture_output=True, text=True, timeout=300)


class Shipped(unittest.TestCase):
    def test_the_repository_s_own_recordings_pass_the_command(self):
        done = run("--r3", str(CORPUS), "--sidecars", str(SIDECARS))
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        body = json.loads(done.stdout)
        self.assertEqual(body["status"], "pass", body)
        self.assertEqual([one["status"] for one in body["entries"]],
                         ["pass", "pass"], body)
        self.assertTrue(body["violations"][0]["members"],
                        "the list cut names no reduced member")

    def test_an_alarm_after_the_owner_s_line_is_red(self):
        # the acceptance is a comparison of two times: move the owner's line
        # ahead of the fire and the command must fail, not pass
        with tempfile.TemporaryDirectory(prefix="r3-late-") as tmp:
            corpus = Path(tmp) / "fixtures"
            shutil.copytree(CORPUS, corpus)
            sidecars = Path(tmp) / "sidecars"
            shutil.copytree(SIDECARS, sidecars)
            body = json.loads((corpus / "expectations.json")
                              .read_text(encoding="utf-8"))
            for name, row in list(body.items()):
                if isinstance(row, dict) and "must_precede_time_ms" in row:
                    row["must_precede_time_ms"] = 1
            (corpus / "expectations.json").write_text(
                json.dumps(body), encoding="utf-8")
            done = run("--r3", str(corpus), "--sidecars", str(sidecars))
        self.assertEqual(done.returncode, 1, done.stdout + done.stderr)
        answer = json.loads(done.stdout)
        self.assertEqual(answer["status"], "FAIL", answer)

    def test_nothing_read_is_not_a_pass(self):
        with tempfile.TemporaryDirectory(prefix="r3-empty-") as tmp:
            done = run("--r3", str(Path(tmp) / "no-such-corpus"),
                       "--sidecars", str(SIDECARS))
        self.assertEqual(done.returncode, 2, done.stdout + done.stderr)
        self.assertEqual(json.loads(done.stdout)["status"], "not_measured")


if __name__ == "__main__":
    unittest.main()
