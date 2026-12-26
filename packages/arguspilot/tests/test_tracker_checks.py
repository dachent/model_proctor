"""The ported tracker modules answer through their shipped entry points."""
import json
import tempfile
import unittest
from pathlib import Path

from _support import import_package, run_module

import_package()
import jira_intake  # noqa: E402
import jira_plan  # noqa: E402
import selected_set  # noqa: E402


class TrackerEntryPoints(unittest.TestCase):
    def test_jira_plan_selftest_entry_point(self):
        r = run_module("jira_plan.py", "selftest")
        out = r.stdout + r.stderr
        self.assertEqual(r.returncode, 0, out[-2000:])
        self.assertIn("jira_plan selftest: PASS", out)

    def test_jira_intake_selftest_entry_point(self):
        r = run_module("jira_intake.py", "--selftest")
        out = r.stdout + r.stderr
        self.assertEqual(r.returncode, 0, out[-2000:])
        self.assertIn("jira_intake selftest: PASS", out)

    def test_selected_set_selftest_entry_point(self):
        r = run_module("selected_set.py", "--selftest")
        out = r.stdout + r.stderr
        self.assertEqual(r.returncode, 0, out[-2000:])
        self.assertIn("selected_set selftest: PASS", out)


class PlanChecks(unittest.TestCase):
    def test_plan_check_classifies_the_ported_fixtures(self):
        self.assertEqual(jira_plan.plan_check("PROJ-771", live=False)["verdict"],
                         "EXISTING_PLAN_CONSUMED_UNCHANGED")
        self.assertEqual(jira_plan.plan_check("PROJ-773", live=False)["verdict"],
                         "MISSING_PLAN")
        self.assertEqual(jira_plan.plan_check("PROJ-645", live=False)["verdict"],
                         "PLAN_UNKNOWN")

    def test_publish_refuses_a_path_like_key_before_any_write(self):
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "plans"
            plan = Path(tmp) / "plan.md"
            plan.write_text("## Implementation Plan\nStatus: APPROVED\n", encoding="utf-8")
            with self.assertRaises(ValueError) as ctx:
                jira_plan.publish("../PROJ-771", plan, live=False, out_root=out)
            self.assertIn("publish_key_invalid", str(ctx.exception))
            self.assertFalse(out.exists())

    def test_publish_refuses_an_unapproved_plan(self):
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "plans"
            plan = Path(tmp) / "plan.md"
            plan.write_text("## Implementation Plan\nStatus: DRAFT\n", encoding="utf-8")
            with self.assertRaises(ValueError):
                jira_plan.publish("PROJ-771", plan, live=False, out_root=out)

    def test_readback_requires_the_matching_digest(self):
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "plans"
            plan = Path(tmp) / "plan.md"
            text = "## Implementation Plan\nStatus: APPROVED\n"
            plan.write_text(text, encoding="utf-8")
            staged = jira_plan.publish("PROJ-771", plan, live=False, out_root=out)
            self.assertTrue(jira_plan.readback(
                "PROJ-771", staged["digest"], live=False, out_root=out)["ready"])
            self.assertFalse(jira_plan.readback(
                "PROJ-771", "0" * 64, live=False, out_root=out)["ready"])


class IntakeChecks(unittest.TestCase):
    def test_intake_without_a_record_refuses_before_any_read(self):
        with tempfile.TemporaryDirectory() as tmp:
            r = jira_intake.verify_intake("PROJ-9101", live=False, intake_root=Path(tmp))
            self.assertEqual(r["reason"], "intake_record_missing")

    def test_intake_record_must_be_re_read_live(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "PROJ-9101.json").write_text(json.dumps({
                "key": "PROJ-9101", "source": jira_intake.SOURCE,
                "digest": "0" * 64, "read_at": "2026-01-01T00:00:00Z"}),
                encoding="utf-8")
            r = jira_intake.verify_intake("PROJ-9101", live=False, intake_root=root)
            self.assertEqual(r["reason"], "live_required")

    def test_a_record_for_another_key_refuses(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "PROJ-9101.json").write_text(json.dumps({
                "key": "PROJ-9102", "source": jira_intake.SOURCE,
                "digest": "0" * 64, "read_at": "2026-01-01T00:00:00Z"}),
                encoding="utf-8")
            r = jira_intake.verify_intake("PROJ-9101", live=False, intake_root=root)
            self.assertEqual(r["reason"], "intake_record_key_mismatch")

    def test_selected_set_fixture_is_well_formed(self):
        keys = selected_set.keys()
        self.assertTrue(keys)
        self.assertTrue(all(k.startswith("PROJ-") for k in keys))


class LiveWritesAreRefused(unittest.TestCase):
    """A write goes through core/outbound_gate.py; this module refuses its own."""

    def test_the_live_publish_leg_refuses_by_name(self):
        with tempfile.TemporaryDirectory() as tmp:
            plan = Path(tmp) / "PROJ-9201.md"
            plan.write_text("## Approved plan\n\nreviewed\n", encoding="utf-8")
            with self.assertRaises(ValueError) as caught:
                jira_plan.publish("PROJ-9201", plan, live=True)
        self.assertIn("publish_live_refused", str(caught.exception))
        self.assertIn("outbound_gate", str(caught.exception))

    def test_the_dry_leg_still_stages(self):
        with tempfile.TemporaryDirectory() as tmp:
            plan = Path(tmp) / "PROJ-9202.md"
            plan.write_text("## Implementation Plan\nStatus: APPROVED\n"
                            "DISPROOF: PASS\n", encoding="utf-8")
            out = Path(tmp) / "staged"
            answer = jira_plan.publish("PROJ-9202", plan, live=False,
                                       out_root=out)
        self.assertEqual(answer["status"], "STAGED")

    def test_the_transport_itself_judges_no_verb(self):
        """It is the gate above it that judges a write; see test_live_transport."""
        import inspect
        source = inspect.getsource(jira_plan._acli_stdout)
        self.assertNotIn("acli_write_refused", source)
        self.assertNotIn("raise ValueError", source)


if __name__ == "__main__":
    unittest.main()
