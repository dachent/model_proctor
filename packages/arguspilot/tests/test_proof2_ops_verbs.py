#!/usr/bin/env python3
"""OPS-1 (R11, R109): `init` and `reconcile` are verbs of the shipped CLI.

The reviewer's row (lanes/s1/recut-rc-2.md, OPS-1#2) named two Reconcile methods
of `tests/test_ops.py` and said that removing both verbs from `ops.py`'s table
left them green: those nodes call `ops.reconcile()` and never the command door.
This node runs the shipped `packages/arguspilot/ops.py` as its own process with
`init` and `reconcile`, the way an operator does, and reads the answer and the
store the command made.

Run: python -m unittest test_proof2_ops_verbs -v
"""
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
CLI = ROOT / "packages" / "arguspilot" / "ops.py"

CONFIG = {
    "schema": "bvh.project-config/v1", "project_id": "proj-proof2",
    "tracker": {"kind": "fixture", "url": "https://tracker.invalid",
                "project": "PROJ",
                "statuses": {"workable": ["CODING"], "done": ["DONE"],
                             "held": ["BLOCKED"]}},
    "code": {"host": "fixture-host", "repo": "org/name"},
    "selection": {"keys": ["PROJ-1"]},
    "plan_home": {"kind": "comment", "allowed_authors": ["owner"]},
    "verification": {"trusted_commands": [["make"]],
                     "verify_timeout_s": 600, "stagnation_threshold": 3,
                     "max_dispatches": 3},
    "settings": {"release_refs": ["refs/heads/release/*"]},
    "policy": {},
    "data_policy": {"scan": "secret-engine/v1", "fail_closed": True,
                    "publish": {"surfaces": ["plan"]}},
}


class Verbs(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="ops-proof2-"))
        self.addCleanup(lambda: __import__("shutil").rmtree(self.tmp, True))
        self.root = self.tmp / "state"
        self.config = self.tmp / "config.json"
        self.config.write_text(json.dumps(CONFIG), encoding="utf-8")

    def run_cli(self, *args):
        return subprocess.run(
            [sys.executable, "-B", str(CLI)] + list(args),
            capture_output=True, text=True, timeout=180,
            cwd=str(self.tmp))

    def test_init_and_reconcile_are_the_shipped_commands(self):
        done = self.run_cli("init", "--state", str(self.root), "--config",
                            str(self.config))
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        answer = json.loads(done.stdout)
        self.assertTrue(answer["ok"], answer)
        self.assertTrue(answer["initialized"], answer)
        self.assertTrue((self.root / "control.db").is_file())
        self.assertTrue((self.root / "init.json").is_file())

        done = self.run_cli("reconcile", "--state", str(self.root),
                            "--sid", "S-1")
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        answer = json.loads(done.stdout)
        self.assertTrue(answer["ok"], answer)
        self.assertIn("deviations", answer)
        self.assertEqual(answer["not_settled"]["rows"], 0, answer["not_settled"])


if __name__ == "__main__":
    unittest.main()
