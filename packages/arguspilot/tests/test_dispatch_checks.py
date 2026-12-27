"""The ported dispatch checks answer through the gate and its CLI."""
import json
import tempfile
import unittest
from pathlib import Path

from _support import import_package, run_module

import_package()
import dispatch_gate  # noqa: E402


class DispatchEntryPoint(unittest.TestCase):
    def test_dispatch_gate_selftest_entry_point(self):
        r = run_module("dispatch_gate.py", "selftest")
        out = r.stdout + r.stderr
        self.assertEqual(r.returncode, 0, out[-2000:])
        self.assertIn("dispatch_gate selftest: PASS", out)

    def test_cli_check_refuses_and_exits_nonzero(self):
        with tempfile.TemporaryDirectory() as tmp:
            plan_root = Path(tmp) / "plans"
            plan_root.mkdir()
            r = run_module("dispatch_gate.py", "check", "--ticket", "PROJ-773",
                           "--stage", "init", "--out-root", str(plan_root))
        self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
        report = json.loads(r.stdout)
        self.assertEqual(report["status"], "REFUSED")
        self.assertEqual([e["code"] for e in report["errors"]], ["plan_not_published"])


class GateChecks(unittest.TestCase):
    def test_a_live_stage_without_live_refuses(self):
        with tempfile.TemporaryDirectory() as tmp:
            r = dispatch_gate.gate("PROJ-773", "verify", live=False, out_root=Path(tmp))
        self.assertEqual(r["status"], "REFUSED")
        self.assertIn("offline_dispatch_refused", [e["code"] for e in r["errors"]])

    def test_an_unpublished_plan_refuses_the_gate(self):
        with tempfile.TemporaryDirectory() as tmp:
            r = dispatch_gate.gate("PROJ-773", "init", live=False, out_root=Path(tmp))
        self.assertEqual([e["code"] for e in r["errors"]], ["plan_not_published"])

    def test_a_changed_acceptance_contract_refuses(self):
        with tempfile.TemporaryDirectory() as tmp:
            sd = Path(tmp)
            block = {"mode": "none", "reason": "x", "owner_ref": "comment:1"}
            (sd / "state.json").write_text(json.dumps({
                "artifact_acceptance": block, "dispatches": [{"id": 1}]}),
                encoding="utf-8")
            errors = []
            dispatch_gate.check_artifact_binding(
                {"artifact_acceptance": dict(block, reason="changed")}, sd,
                "verify", errors)
        self.assertEqual([e["code"] for e in errors],
                         ["artifact_acceptance_changed_since_dispatch"])

    def test_a_task_without_a_seal_refuses(self):
        errors = []
        dispatch_gate.check_task({"verifier": {"argv": ["{python}", "tests/test_a.py"]}},
                                 errors)
        codes = [e["code"] for e in errors]
        self.assertIn("artifact_acceptance_missing", codes)
        self.assertIn("top_level_seal_missing", codes)

    def test_a_missing_receipt_refuses(self):
        with tempfile.TemporaryDirectory() as tmp:
            errors = []
            dispatch_gate.check_receipt("PROJ-771", errors, receipts_root=Path(tmp))
        self.assertEqual([e["code"] for e in errors], ["delivery_receipt_missing"])


if __name__ == "__main__":
    unittest.main()
