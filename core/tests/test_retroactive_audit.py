#!/usr/bin/env python3
"""The retroactive audit of bootstrap records (plan 4.5, S11-inc).

Every claim is re-read from its source; a missing, unreadable or redirected
source is never clean. A record set that is empty, and a claims file that is
missing or not JSON, both refuse: an audit over nothing proves nothing.
"""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

_HERE = Path(__file__).resolve().parent
_ROOT = _HERE.parents[1]
sys.path.insert(0, str(_ROOT / "core"))

import retroactive_audit  # noqa: E402


class _Temp(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="s11-audit-"))

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def records(self, claims, name="records.json"):
        path = self.tmp / name
        path.write_text(json.dumps({"schema_version": 1, "records": claims}),
                        encoding="utf-8")
        return path

    def source(self, name, text):
        path = self.tmp / name
        path.write_text(text, encoding="utf-8")
        return path


class Records(_Temp):
    def test_every_claim_is_re_read_from_its_source(self):
        runs = self.source("runs.json", json.dumps(
            {"runs": [{"id": "R-1", "conclusion": "success"}]}))
        log = self.source("prs.txt", "PR #149\nPR #150\nPR #148\n")
        counted = self.source("counts.json", json.dumps({"core/tests": 696}))
        import hashlib
        digest = hashlib.sha256(counted.read_text(encoding="utf-8").encode()).hexdigest()
        path = self.records([
            {"id": "R-1", "kind": "run",
             "source": {"file": str(runs), "json_path": "runs.0.conclusion"},
             "claim": "success"},
            {"id": "PR-count", "kind": "merge",
             "source": {"file": str(log), "regex": r"^PR #\d+$"}, "claim": 3},
            {"id": "count-hash", "kind": "count",
             "source": {"file": str(counted), "sha256": True}, "claim": digest},
        ])
        report = retroactive_audit.audit(path)
        self.assertTrue(report.clean, report.summary())
        self.assertEqual(report.counts["confirmed"], 3)
        self.assertEqual(report.found, 3)

    def test_a_contradicted_claim_is_a_mismatch(self):
        runs = self.source("runs.json", json.dumps(
            {"runs": [{"id": "R-1", "conclusion": "failure"}]}))
        path = self.records([
            {"id": "R-1", "kind": "run",
             "source": {"file": str(runs), "json_path": "runs.0.conclusion"},
             "claim": "success"}])
        report = retroactive_audit.audit(path)
        self.assertFalse(report.clean)
        self.assertEqual(report.outcomes[0].outcome, "mismatch")
        self.assertEqual(report.outcomes[0].observed, "failure")
        self.assertIn("failure", report.summary())

    def test_a_path_that_is_not_there_is_a_mismatch_not_a_zero(self):
        runs = self.source("runs.json", json.dumps({"runs": []}))
        path = self.records([
            {"id": "R-1", "kind": "run",
             "source": {"file": str(runs), "json_path": "runs.0.conclusion"},
             "claim": "success"}])
        report = retroactive_audit.audit(path)
        self.assertEqual(report.outcomes[0].outcome, "mismatch")
        self.assertIn("not there", report.outcomes[0].detail)

    def test_an_unreadable_source_is_not_clean(self):
        broken = self.tmp / "broken.json"
        broken.write_bytes(b"\xff\xfe\x00not text")
        path = self.records([
            {"id": "B-1", "kind": "count",
             "source": {"file": str(broken), "json_path": "a"}, "claim": 1}])
        report = retroactive_audit.audit(path)
        self.assertFalse(report.clean)
        self.assertEqual(report.outcomes[0].outcome, "unreadable")
        self.assertIn("Unicode", report.outcomes[0].detail)

    def test_a_missing_source_is_named(self):
        path = self.records([
            {"id": "M-1", "kind": "run",
             "source": {"file": str(self.tmp / "gone.json"),
                        "json_path": "a"}, "claim": 1}])
        report = retroactive_audit.audit(path)
        self.assertEqual(report.outcomes[0].outcome, "missing_source")
        self.assertIn("gone.json", report.outcomes[0].detail)

    def test_a_junction_is_not_followed(self):
        real = self.tmp / "real"
        real.mkdir()
        (real / "runs.json").write_text(json.dumps({"ok": True}), encoding="utf-8")
        link = self.tmp / "link"
        made = subprocess.run(
            ["cmd", "/c", "mklink", "/J", str(link), str(real)],
            capture_output=True, text=True)
        if made.returncode != 0 or not link.exists():
            self.skipTest("a junction can not be created here: " + made.stderr)
        path = self.records([
            {"id": "J-1", "kind": "run",
             "source": {"file": str(link / "runs.json"), "json_path": "ok"},
             "claim": True}])
        report = retroactive_audit.audit(path)
        self.assertEqual(report.outcomes[0].outcome, "refused")
        self.assertIn("reparse", report.outcomes[0].detail)
        self.assertFalse(report.clean)

    def test_a_claim_with_no_source_refuses(self):
        path = self.records([{"id": "N-1", "kind": "run", "claim": 1}])
        with self.assertRaises(retroactive_audit.AuditRefused) as ctx:
            retroactive_audit.audit(path)
        self.assertEqual(ctx.exception.code, "record_invalid")


class ReviewCases(_Temp):
    """The round-2 review's cases: each one must not read as clean."""

    def source_json(self, data, name="s.json"):
        path = self.tmp / name
        path.write_text(json.dumps(data), encoding="utf-8")
        return path

    def test_a_claim_that_is_absent_or_null_is_refused(self):
        src = self.source_json({"a": None})
        for record in ({"id": "x", "kind": "run",
                        "source": {"file": str(src), "json_path": "a"}},
                       {"id": "x", "kind": "run", "claim": None,
                        "source": {"file": str(src), "json_path": "a"}}):
            with self.subTest(record=record):
                path = self.records([record])
                with self.assertRaises(retroactive_audit.AuditRefused) as ctx:
                    retroactive_audit.audit(path)
                self.assertEqual(ctx.exception.code, "record_invalid")

    def test_a_pattern_that_matches_nothing_is_not_clean(self):
        src = self.source("prs.txt", "nothing here\n")
        path = self.records([{"id": "x", "kind": "merge",
                              "source": {"file": str(src),
                                         "regex": "merged at deadbeef"},
                              "claim": 0}])
        report = retroactive_audit.audit(path)
        self.assertFalse(report.clean)
        self.assertIn("matches nothing", report.outcomes[0].detail)

    def test_a_claim_true_is_not_the_number_one(self):
        src = self.source_json({"n": 1})
        path = self.records([{"id": "x", "kind": "count", "claim": True,
                              "source": {"file": str(src), "json_path": "n"}}])
        report = retroactive_audit.audit(path)
        self.assertFalse(report.clean)
        self.assertEqual(report.outcomes[0].outcome, "mismatch")

    def test_a_record_that_cites_itself_is_not_clean(self):
        path = self.records([{"id": "x", "kind": "run", "claim": 1,
                              "source": {"file": "records.json",
                                         "json_path": "records.0.claim"}}])
        report = retroactive_audit.audit(path)
        self.assertFalse(report.clean)
        self.assertEqual(report.outcomes[0].outcome, "refused")
        self.assertIn("its own file", report.outcomes[0].detail)

    def test_a_pattern_that_is_not_valid_refuses_the_record(self):
        src = self.source("x.txt", "a\n")
        path = self.records([{"id": "x", "kind": "run", "claim": 1,
                              "source": {"file": str(src), "regex": "("}}])
        with self.assertRaises(retroactive_audit.AuditRefused) as ctx:
            retroactive_audit.audit(path)
        self.assertEqual(ctx.exception.code, "record_invalid")

    def test_an_id_used_twice_refuses_the_record(self):
        src = self.source_json({"n": 1})
        path = self.records([
            {"id": "x", "kind": "run", "claim": 1,
             "source": {"file": str(src), "json_path": "n"}}] * 2)
        with self.assertRaises(retroactive_audit.AuditRefused) as ctx:
            retroactive_audit.audit(path)
        self.assertEqual(ctx.exception.code, "record_invalid")

    def test_the_hash_is_of_the_raw_bytes(self):
        import hashlib
        path_crlf = self.tmp / "crlf.txt"
        path_crlf.write_bytes(b"a\r\nb\r\n")
        good = hashlib.sha256(b"a\r\nb\r\n").hexdigest()
        not_the_lf = hashlib.sha256(b"a\nb\n").hexdigest()
        for claim, clean in ((good, True), (not_the_lf, False)):
            with self.subTest(claim=claim[:8]):
                records = self.records([{"id": "x", "kind": "file", "claim": claim,
                                         "source": {"file": str(path_crlf),
                                                    "sha256": True}}])
                self.assertEqual(retroactive_audit.audit(records).clean, clean)

    def test_a_source_that_is_a_directory_is_unreadable(self):
        path = self.records([{"id": "x", "kind": "run", "claim": 1,
                              "source": {"file": str(self.tmp),
                                         "json_path": "n"}}])
        report = retroactive_audit.audit(path)
        self.assertEqual(report.outcomes[0].outcome, "unreadable")

    def test_a_truncated_record_set_refuses(self):
        path = self.tmp / "truncated.json"
        path.write_bytes(b'{"records":[{"id"')
        with self.assertRaises(retroactive_audit.AuditRefused) as ctx:
            retroactive_audit.audit(path)
        self.assertEqual(ctx.exception.code, "records_unreadable")


class Inputs(_Temp):
    def test_a_missing_records_file_refuses(self):
        with self.assertRaises(retroactive_audit.AuditRefused) as ctx:
            retroactive_audit.audit(self.tmp / "absent.json")
        self.assertEqual(ctx.exception.code, "records_missing")

    def test_an_empty_records_file_refuses(self):
        empty = self.tmp / "empty.json"
        empty.write_text("", encoding="utf-8")
        with self.assertRaises(retroactive_audit.AuditRefused) as ctx:
            retroactive_audit.audit(empty)
        self.assertEqual(ctx.exception.code, "records_unreadable")

    def test_a_record_set_of_zero_claims_refuses(self):
        path = self.records([])
        with self.assertRaises(retroactive_audit.AuditRefused) as ctx:
            retroactive_audit.audit(path)
        self.assertEqual(ctx.exception.code, "records_empty")

    def test_a_relative_source_resolves_against_the_base(self):
        self.source("runs.json", json.dumps({"ok": 1}))
        path = self.records([
            {"id": "B-1", "kind": "run",
             "source": {"file": "runs.json", "json_path": "ok"}, "claim": 1}])
        report = retroactive_audit.audit(path, base=str(self.tmp))
        self.assertTrue(report.clean, report.summary())


class CommandLine(_Temp):
    def test_the_cli_exits_non_zero_when_a_claim_is_not_confirmed(self):
        path = self.records([
            {"id": "X-1", "kind": "run",
             "source": {"file": str(self.tmp / "gone.json"), "json_path": "a"},
             "claim": 1}])
        self.assertEqual(retroactive_audit.main(["--records", str(path)]), 1)
        self.assertEqual(retroactive_audit.main(
            ["--records", str(self.tmp / "absent.json")]), 2)


if __name__ == "__main__":
    unittest.main()
