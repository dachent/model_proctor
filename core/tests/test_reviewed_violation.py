#!/usr/bin/env python3
"""core/reviewed_violation.py: the place a reviewer's violation is recorded (CTL-1 R11).

The plan's sentence, R11: for the controls on merge, Done, publish and custody
"the step's other-family reviewer adds one violation the author has not seen".
The check reads the registry, the records and the pending file, and answers with a
code for everything it cannot stand on: a covered control with neither, a record
that was not refused, a record made against another seed, a row that outlived its
reason.
"""
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
MODULE = ROOT / "core" / "reviewed_violation.py"

sys.path.insert(0, str(ROOT / "core"))
import reviewed_violation as module  # noqa: E402

SEED = {"files": {"one.txt": "1"}}


def control(control_id="ctl-x-merge", requirement="MRG-1", state="live",
            seed=None):
    return {"id": control_id, "requirement": requirement, "owner_step": "S5",
            "module": "core/x_gate.py", "state": state,
            "entry_point": ["python", "core/x_gate.py"],
            "seed": SEED if seed is None else seed, "twin": {"files": {}}}


def record(control_id="ctl-x-merge", **over):
    body = {"schema": module.SCHEMA, "control": control_id,
            "reviewer": "the other family's reviewer",
            "violation": "a merge approved on a run that never ran a required job",
            "refused": True, "code": "run_missing",
            "seed_sha256": module.seed_hash(SEED),
            "ran": "the bar against the reviewer's scene",
            "at": "2026-12-26T00:00:00+00:00"}
    body.update(over)
    return body


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="ctl1-reviewed-"))
        self.registry = self.tmp / "registry"
        self.reviewed = self.tmp / "reviewed"
        self.registry.mkdir()
        self.reviewed.mkdir()

    def tearDown(self):
        import shutil
        shutil.rmtree(self.tmp, ignore_errors=True)

    def put_control(self, *rows, name="x__gate.json"):
        (self.registry / name).write_text(
            json.dumps({"schema": "bvh.controls.registry/1",
                        "module": "core/x_gate.py",
                        "controls": list(rows)}), encoding="utf-8")

    def put_record(self, body, name="ctl-x-merge.json"):
        (self.reviewed / name).write_text(json.dumps(body), encoding="utf-8")

    def put_pending(self, rows):
        (self.reviewed / module.PENDING_NAME).write_text(
            json.dumps({"schema": module.PENDING_SCHEMA, "rows": rows}),
            encoding="utf-8")

    def check(self):
        return module.check(str(self.registry), str(self.reviewed))

    def codes(self, body):
        return [one["code"] for one in body["problems"]]

    def assertRefused(self, code):
        body = self.check()
        self.assertFalse(body["ok"], body)
        self.assertIn(code, self.codes(body), body)
        return body


class Check(Base):
    def test_a_covered_control_with_no_record_and_no_row_is_refused(self):
        self.put_control(control())
        body = self.assertRefused("reviewed_missing")
        self.assertEqual(body["missing"], ["ctl-x-merge"])
        self.assertEqual(body["counts"]["covered"], 1)
        self.assertEqual(body["counts"]["recorded"], 0)

    def test_a_record_that_holds_is_green(self):
        self.put_control(control())
        self.put_record(record())
        body = self.check()
        self.assertTrue(body["ok"], body)
        self.assertEqual(body["recorded"], ["ctl-x-merge"])

    def test_a_control_outside_the_four_families_is_not_covered(self):
        self.put_control(control("ctl-x-led", requirement="LED-1"))
        body = self.check()
        self.assertTrue(body["ok"], body)
        self.assertEqual(body["covered"], [])

    def test_a_deferred_control_is_not_covered(self):
        self.put_control(control(state="deferred"))
        self.assertTrue(self.check()["ok"])

    def test_a_whole_family_row_covers_its_controls(self):
        self.put_control(control(), control("ctl-x-merge-2", requirement="MRG-2"))
        self.put_pending([{"family": "merge", "owner_step": "S11f",
                           "reason": "owed to the final receipts step, where the "
                                     "reviewers' records are read"}])
        body = self.check()
        self.assertTrue(body["ok"], body)
        self.assertEqual(body["pending"], ["ctl-x-merge", "ctl-x-merge-2"])
        self.assertEqual(body["counts"]["pending"], 2)


class Records(Base):
    def test_a_record_that_was_not_refused_is_refused(self):
        self.put_control(control())
        self.put_record(record(refused=False))
        self.assertRefused("reviewed_not_refused")

    def test_a_record_with_no_reviewer_is_a_shape_refusal(self):
        self.put_control(control())
        self.put_record(record(reviewer=""))
        self.assertRefused("reviewed_shape")

    def test_a_record_made_against_another_seed_is_refused(self):
        self.put_control(control())
        self.put_record(record(seed_sha256="0" * 64))
        self.assertRefused("reviewed_seed_changed")

    def test_a_record_for_a_control_the_registry_does_not_hold_is_refused(self):
        self.put_control(control())
        self.put_record(record(control_id="ctl-gone"))
        self.assertRefused("reviewed_unknown_control")

    def test_a_record_for_a_control_outside_the_families_is_refused(self):
        self.put_control(control("ctl-x-led", requirement="LED-1"))
        self.put_record(record(control_id="ctl-x-led"))
        self.assertRefused("reviewed_family_mismatch")

    def test_two_records_for_one_control_are_refused(self):
        self.put_control(control())
        self.put_record(record())
        self.put_record(record(), name="again.json")
        self.assertRefused("reviewed_shape")

    def test_a_record_of_another_schema_is_a_shape_refusal(self):
        self.put_control(control())
        self.put_record(record(schema="something/else"))
        self.assertRefused("reviewed_shape")


class Pending(Base):
    def test_a_row_that_outlived_its_reason_is_stale(self):
        self.put_control(control())
        self.put_record(record())
        self.put_pending([{"family": "merge", "owner_step": "S11f",
                           "reason": "owed to the final receipts step, where the "
                                     "reviewers' records are read"}])
        self.assertRefused("pending_stale")

    def test_a_row_naming_a_control_the_registry_lost_is_refused(self):
        self.put_control(control())
        self.put_pending([{"family": "merge", "controls": ["ctl-gone"],
                           "owner_step": "S11f",
                           "reason": "owed to the final receipts step, where the "
                                     "reviewers' records are read"}])
        self.assertRefused("pending_unknown_control")

    def test_a_row_naming_the_wrong_family_is_refused(self):
        self.put_control(control(requirement="CLO-1", control_id="ctl-x-done"))
        self.put_pending([{"family": "publish", "controls": ["ctl-x-done"],
                           "owner_step": "S11f",
                           "reason": "owed to the final receipts step, where the "
                                     "reviewers' records are read"}])
        self.assertRefused("pending_family_mismatch")

    def test_a_row_with_no_step_or_a_short_reason_is_refused(self):
        self.put_control(control())
        for row in ({"family": "merge",
                     "reason": "owed to the final receipts step, where the "
                               "reviewers' records are read"},
                    {"family": "merge", "owner_step": "S11f", "reason": "later"}):
            with self.subTest(row=row):
                self.put_pending([row])
                self.assertRefused("pending_shape")


class Cli(unittest.TestCase):
    def test_the_cli_exits_one_on_a_missing_record_and_names_the_code(self):
        with tempfile.TemporaryDirectory(prefix="ctl1-reviewed-cli-") as tmp:
            tree = Path(tmp)
            (tree / "registry").mkdir()
            (tree / "reviewed").mkdir()
            (tree / "registry" / "x.json").write_text(
                json.dumps({"schema": "bvh.controls.registry/1",
                            "controls": [control()]}), encoding="utf-8")
            done = subprocess.run(
                [sys.executable, str(MODULE), "--check", "--registry",
                 str(tree / "registry"), "--reviewed", str(tree / "reviewed"),
                 "--json"],
                capture_output=True, text=True, timeout=120)
            self.assertEqual(done.returncode, 1, done.stdout)
            body = json.loads(done.stdout)
            self.assertEqual(body["code"], "reviewed_missing")
            self.assertEqual(body["missing"], ["ctl-x-merge"])


if __name__ == "__main__":
    unittest.main()
