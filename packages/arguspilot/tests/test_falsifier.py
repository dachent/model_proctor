"""COU-3: a root-cause or absence claim carries its falsifier; an outage carries
a probe and a positive control."""
import json
import unittest

from _support import run_module, import_package

import_package()
import falsifier  # noqa: E402


class RootCause(unittest.TestCase):
    def test_a_claim_without_a_falsifier_is_refused(self):
        with self.assertRaises(falsifier.ClaimRefused) as caught:
            falsifier.validate({"kind": "root_cause",
                                "text": "the scheduler skipped the lane"})
        self.assertEqual(caught.exception.code, "claim_falsifier_missing")

    def test_a_claim_with_a_falsifier_passes(self):
        answer = falsifier.validate(
            {"kind": "root_cause", "text": "the scheduler skipped the lane",
             "falsifier": "replay the same tick with a free slot and show the "
                          "lane starting"})
        self.assertTrue(answer["ok"])


class Absence(unittest.TestCase):
    def test_an_absence_claim_without_a_falsifier_is_refused(self):
        with self.assertRaises(falsifier.ClaimRefused) as caught:
            falsifier.validate({"kind": "absence",
                                "text": "no test covers this branch"})
        self.assertEqual(caught.exception.code, "claim_falsifier_missing")


class Outage(unittest.TestCase):
    def test_an_outage_claim_without_probe_or_positive_control_is_refused(self):
        with self.assertRaises(falsifier.ClaimRefused) as caught:
            falsifier.validate({"kind": "outage",
                                "text": "the host was down",
                                "probe": "call the health endpoint"})
        self.assertEqual(caught.exception.code, "claim_positive_control_missing")
        with self.assertRaises(falsifier.ClaimRefused) as caught:
            falsifier.validate({"kind": "outage",
                                "text": "the host was down",
                                "positive_control": "a known-live endpoint answers"})
        self.assertEqual(caught.exception.code, "claim_probe_missing")

    def test_a_full_outage_claim_passes(self):
        answer = falsifier.validate(
            {"kind": "outage", "text": "the host was down",
             "probe": "call the health endpoint on the recorded port",
             "positive_control": "the same call to a known-live fake answers ok"})
        self.assertTrue(answer["ok"])


class Placeholder(unittest.TestCase):
    def test_a_placeholder_or_repeated_falsifier_is_refused(self):
        for value in ("none", "N/A", "-", "the scheduler skipped the lane"):
            with self.assertRaises(falsifier.ClaimRefused) as caught:
                falsifier.validate({"kind": "root_cause",
                                    "text": "the scheduler skipped the lane",
                                    "falsifier": value})
            self.assertEqual(caught.exception.code, "claim_falsifier_missing",
                             value)


class Foreign(unittest.TestCase):
    def test_a_foreign_field_is_refused(self):
        with self.assertRaises(falsifier.ClaimRefused) as caught:
            falsifier.validate({"kind": "other", "text": "a note",
                                "surprise": True})
        self.assertEqual(caught.exception.code, "claim_shape_refused")

    def test_an_unknown_kind_is_refused(self):
        with self.assertRaises(falsifier.ClaimRefused) as caught:
            falsifier.validate({"kind": "guess", "text": "a note"})
        self.assertEqual(caught.exception.code, "claim_kind_refused")


class Batch(unittest.TestCase):
    def test_one_bad_claim_does_not_stop_the_others_and_is_named(self):
        answer = falsifier.check_claims([
            {"kind": "other", "text": "fine"},
            {"kind": "root_cause", "text": "no falsifier here"},
            {"kind": "other", "text": "also fine"},
        ])
        self.assertFalse(answer["ok"])
        self.assertEqual(answer["failed"], [1])
        self.assertEqual(answer["results"][0]["ok"], True)
        self.assertEqual(answer["results"][1]["code"], "claim_falsifier_missing")
        self.assertEqual(answer["results"][2]["ok"], True)

    def test_a_batch_that_is_not_a_list_is_refused(self):
        with self.assertRaises(falsifier.ClaimRefused) as caught:
            falsifier.check_claims({"kind": "other", "text": "one"})
        self.assertEqual(caught.exception.code, "claim_batch_refused")


class Finding(unittest.TestCase):
    def test_a_finding_without_a_falsifier_cannot_be_recorded(self):
        with self.assertRaises(falsifier.ClaimRefused) as caught:
            falsifier.validate_finding(
                {"id": "f1", "class": "tests",
                 "claim": {"kind": "root_cause", "text": "the gate is inert"}})
        self.assertEqual(caught.exception.code, "claim_falsifier_missing")
        answer = falsifier.validate_finding(
            {"id": "f1", "class": "tests",
             "claim": {"kind": "root_cause", "text": "the gate is inert",
                       "falsifier": "remove the guard and watch the seed go red"}})
        self.assertEqual(answer["claim"]["kind"], "root_cause")


class Entry(unittest.TestCase):
    def test_the_cli_refuses_and_passes(self):
        import tempfile
        from pathlib import Path
        with tempfile.TemporaryDirectory(prefix="falsifier-") as scratch:
            bad = Path(scratch) / "bad.json"
            bad.write_text(json.dumps([{"kind": "root_cause",
                                        "text": "no falsifier"}]), encoding="utf-8")
            good = Path(scratch) / "good.json"
            good.write_text(json.dumps([{"kind": "other", "text": "a note"}]),
                            encoding="utf-8")
            run = run_module("falsifier.py", "check", "--claims", str(bad))
            self.assertEqual(run.returncode, 2, run.stdout + run.stderr)
            self.assertEqual(json.loads(run.stdout)["code"],
                             "claim_falsifier_missing")
            run = run_module("falsifier.py", "check", "--claims", str(good))
            self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
            self.assertTrue(json.loads(run.stdout)["ok"])

    def test_the_shipped_fuzz_checks_the_rules_after_every_step(self):
        run = run_module("falsifier.py", "fuzz", "--seed", "5", "--count", "60")
        self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
        answer = json.loads(run.stdout)
        self.assertTrue(answer["ok"])
        self.assertGreaterEqual(answer["steps"], 60)


if __name__ == "__main__":
    unittest.main()
