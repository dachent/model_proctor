"""The claim detector: unbacked flagged, backed twin unflagged, contradicted
flagged, an unreadable read never fine (P4-24, #6)."""
import json
import sys
import tempfile
import unittest
from pathlib import Path

from _support import import_package, run_module

import_package()
import claim_detector  # noqa: E402

READS = {"r1": {"state": "pass"}, "r2": {"state": "fail"},
         "r3": {"state": "done"}}


class Replay(unittest.TestCase):
    def test_unbacked_backed_and_contradicted(self):
        text = ("The suite is done.\n"
                "The suite passes [read:r1=pass].\n"
                "The suite passes [read:r2=pass].\n")
        answer = claim_detector.scan(text, READS)
        answers = [row["answer"] for row in answer["statements"]]
        self.assertEqual(answers, ["unbacked", "backed", "contradicted"])
        self.assertEqual(answer["counts"], {
            "total": 3, "unbacked": 1, "backed": 1, "contradicted": 1,
            "unreadable": 0, "flagged": 2})
        self.assertFalse(answer["clean"])
        self.assertEqual(sum(1 for row in answer["statements"]
                             if row["answer"] == "backed"), 1)
        self.assertEqual(sum(1 for row in answer["statements"]
                             if row["answer"] != "backed"), 2)

    def test_a_backed_twin_is_unflagged(self):
        answer = claim_detector.scan("The suite passes [read:r1=pass].", READS)
        self.assertEqual(answer["counts"]["flagged"], 0)
        self.assertTrue(answer["clean"])

    def test_every_statement_unbacked_is_counted_not_silent(self):
        answer = claim_detector.scan("It is done.\nThe build is green.\n", READS)
        self.assertEqual(answer["counts"]["flagged"], 2)
        self.assertEqual(answer["counts"]["backed"], 0)

    def test_a_statement_contradicted_by_its_own_read_is_flagged(self):
        answer = claim_detector.scan("The suite passes [read:r2].", READS)
        self.assertEqual(answer["statements"][0]["answer"], "contradicted")
        self.assertIn("fail", answer["statements"][0]["why"])

    def test_a_missing_or_unreadable_read_is_never_fine(self):
        for reads in ({"r1": None}, {"r1": {"state": ""}},
                      {"r1": {"detail": "cannot read"}}, {}):
            answer = claim_detector.scan(
                "The suite passes [read:r1=pass].", reads)
            self.assertEqual(answer["statements"][0]["answer"], "unreadable")
            self.assertEqual(answer["counts"]["flagged"], 1)

    def test_a_turn_with_no_statement_is_not_clean(self):
        answer = claim_detector.scan("I looked at the file.", READS)
        self.assertEqual(answer["counts"]["total"], 0)
        self.assertFalse(answer["clean"])

    def test_a_wrong_shape_reads_table_is_one_typed_refusal(self):
        with self.assertRaises(claim_detector.ClaimRefused) as caught:
            claim_detector.scan("done", reads=["r1"])
        self.assertEqual(caught.exception.code, "claim_shape")


class SecretShape(unittest.TestCase):
    def test_a_ticket_key_is_not_a_secret_and_a_seeded_key_is_one(self):
        ticket = "TIKE-1234"
        seeded = "sk-" + "a" * 30
        self.assertEqual(claim_detector.secret_findings(ticket), [])
        self.assertTrue(claim_detector.secret_findings(seeded))
        redacted = claim_detector.redact("key " + seeded)
        self.assertIn("REDACTED", redacted)
        self.assertNotIn(seeded, redacted)

    def test_a_seeded_key_blocks_one_lane_and_the_other_still_runs(self):
        import state_schema
        import incidents
        import incidents_migrate

        with tempfile.TemporaryDirectory(prefix="claims-incident-") as scratch:
            state = Path(scratch) / "state"
            state.mkdir()
            store = state_schema.open_control(state / "control.db", create=True)
            incidents_migrate.import_no_source(
                store, actor="fixture-owner", source_id="test-1",
                role=incidents.ROLE_OWNER)
            store.close()
            incidents.open_incident(str(state), "sprint/lane-a",
                                    "target-a", ["provider-key"])
            with self.assertRaises(incidents.LaneBlocked):
                incidents.require_lane(str(state), "sprint/lane-a")
            incidents.require_lane(str(state), "sprint/lane-b")


class Shipped(unittest.TestCase):
    def write(self, folder, name, body, mode="w"):
        path = Path(folder) / name
        if mode == "wb":
            path.write_bytes(body)
        else:
            path.write_text(body, encoding="utf-8")
        return path

    def test_the_cli_reports_the_counts(self):
        with tempfile.TemporaryDirectory(prefix="claims-") as scratch:
            turn = self.write(scratch, "turn.txt", "The suite passes [read:r1=pass].\n")
            reads = self.write(scratch, "reads.json",
                               json.dumps({"r1": {"state": "pass"}}))
            done = run_module("claim_detector.py", "scan",
                              "--turn", str(turn), "--reads", str(reads))
        self.assertEqual(done.returncode, 0, done.stderr)
        answer = json.loads(done.stdout)
        self.assertEqual(answer["counts"]["backed"], 1)

    def test_a_half_written_turn_is_one_typed_refusal(self):
        with tempfile.TemporaryDirectory(prefix="claims-") as scratch:
            turn = self.write(scratch, "turn.txt", b"The suite \xff\xfe", "wb")
            done = run_module("claim_detector.py", "scan", "--turn", str(turn))
        self.assertEqual(done.returncode, 1)
        self.assertEqual(json.loads(done.stdout)["code"], "claim_unreadable")
        self.assertNotIn("Traceback", done.stderr)


if __name__ == "__main__":
    unittest.main()
