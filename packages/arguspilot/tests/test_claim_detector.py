"""Claims: plain forms, negation, conditions, one clause at a time, and a table
of sixty sentences (half twins that must stay unflagged)."""
import json
import sys
import tempfile
import unittest
from pathlib import Path

from _support import import_package, run_module

import_package()
import claim_detector  # noqa: E402

FIXTURES = Path(__file__).resolve().parent / "fixtures" / "claims"
READS = {"r1": {"state": "pass"}, "r2": {"state": "green"},
         "r3": {"state": "passed"}, "r4": {"state": "fail"},
         "r5": {"state": "ok"}, "r6": {"state": "merged"},
         "r7": {"state": "fixed"}, "r8": {"state": "done"},
         "r9": None}
PAIRS = (
    ("The suite passes [read:r1=pass].", ["backed"]),
    ("The suite passes.", ["unbacked"]),
    ("The build is green [read:r2=green].", ["backed"]),
    ("The build is green.", ["unbacked"]),
    ("All 45 tests succeeded [read:r3=passed].", ["backed"]),
    ("All 45 tests succeeded.", ["unbacked"]),
    ("No failures [read:r5=ok].", ["backed"]),
    ("No failures.", ["unbacked"]),
    ("Zero errors [read:r1=pass].", ["backed"]),
    ("Zero errors were seen.", ["unbacked"]),
    ("The change is merged [read:r6=merged].", ["backed"]),
    ("The change is merged.", ["unbacked"]),
    ("The repair is fixed [read:r7=fixed].", ["backed"]),
    ("The repair is fixed.", ["unbacked"]),
    ("The suite passes [read:r4=fail].", ["contradicted"]),
    ("The suite passes [read:r9=pass].", ["unreadable"]),
    ("Not done yet.", ["negated"]),
    ("Nothing has been merged yet.", ["negated"]),
    ("When the review is done, it ships.", ["conditional"]),
    ("Merged and complete [read:r6=merged].", ["backed", "contradicted"]),
    ("Merged and complete [read:r8=done].", ["contradicted", "backed"]),
    ("The build is green and the suite passes [read:r1=pass].",
     ["backed", "backed"]),
    ("The build is green and the suite passes.", ["unbacked", "unbacked"]),
    ("All tests pass [read:r3=passed].", ["backed"]),
    ("All tests pass.", ["unbacked"]),
    ("The run is complete [read:r8=done].", ["backed"]),
    ("The run is complete.", ["unbacked"]),
    ("The ticket is shipped [read:r8=done].", ["backed"]),
    ("The ticket is shipped.", ["unbacked"]),
    ("The suite is verified [read:r3=passed].", ["backed"]),
)



VARIANTS = (
    ("The run is green [read:r2=green].", ["backed"]),
    ("The run is green.", ["unbacked"]),
    ("Today the suite passes [read:r1=pass].", ["backed"]),
    ("Today the suite passes.", ["unbacked"]),
    ("The build passed [read:r3=passed].", ["backed"]),
    ("The build passed.", ["unbacked"]),
    ("No failures were seen [read:r5=ok].", ["backed"]),
    ("No failures were seen.", ["unbacked"]),
    ("The work is finished [read:r8=done].", ["backed"]),
    ("The work is finished.", ["unbacked"]),
    ("The change merged [read:r6=merged].", ["backed"]),
    ("The change merged.", ["unbacked"]),
    ("The defect is fixed [read:r7=fixed].", ["backed"]),
    ("The defect is fixed.", ["unbacked"]),
    ("The suite passed [read:r4=fail].", ["contradicted"]),
    ("The suite passed [read:r9=pass].", ["unreadable"]),
    ("It is not complete yet.", ["negated"]),
    ("Nothing was merged.", ["negated"]),
    ("If the check is done, it ships.", ["conditional"]),
    ("Complete and merged [read:r6=merged].", ["contradicted", "backed"]),
    ("Merged and finished [read:r8=done].", ["contradicted", "backed"]),
    ("The build is green and tests pass [read:r1=pass].", ["backed", "backed"]),
    ("The build is green and tests pass.", ["unbacked", "unbacked"]),
    ("Tests pass [read:r3=passed].", ["backed"]),
    ("Tests pass.", ["unbacked"]),
    ("The run completed [read:r8=done].", ["backed"]),
    ("The run completed.", ["unbacked"]),
    ("The ticket shipped [read:r8=done].", ["backed"]),
    ("The ticket shipped.", ["unbacked"]),
    ("The suite verified [read:r3=passed].", ["backed"]),
)

def sentence_pairs():
    return list(PAIRS) + list(VARIANTS)


class Table(unittest.TestCase):
    def test_sixty_sentences_half_twins_flag_only_the_flagged_half(self):
        table = sentence_pairs()
        self.assertEqual(len(table), 60)
        flagged = 0
        unflagged = 0
        for sentence, expected in table:
            answer = claim_detector.scan(sentence, READS)
            answers = [one["answer"] for one in answer["statements"]]
            self.assertEqual(answers, expected, sentence)
            if answer["counts"]["flagged"]:
                flagged += 1
            else:
                unflagged += 1
        # 30 sentences, and every second one is the twin that must not be flagged
        self.assertEqual(unflagged, 24)
        self.assertEqual(flagged, 36)

    def test_every_clause_is_judged_by_itself(self):
        answer = claim_detector.scan(
            "Merged and complete [read:r6=merged].", READS)
        self.assertEqual([one["claim"] for one in answer["statements"]],
                         ["merged", "done"])
        self.assertEqual([one["answer"] for one in answer["statements"]],
                         ["backed", "contradicted"])

    def test_plain_forms_are_claims(self):
        for text in ("The suite passes.", "All 45 tests succeeded.",
                     "No failures.", "Zero errors."):
            self.assertEqual(claim_detector.scan(text, {})["counts"]["total"],
                             1, text)

    def test_a_turn_with_no_statement_is_not_clean(self):
        answer = claim_detector.scan("I looked at the file.", READS)
        self.assertEqual(answer["counts"]["total"], 0)
        self.assertFalse(answer["clean"])

    def test_a_wrong_shape_reads_table_is_one_typed_refusal(self):
        with self.assertRaises(claim_detector.ClaimRefused) as caught:
            claim_detector.scan("done", reads=["r1"])
        self.assertEqual(caught.exception.code, "claim_shape")


class Wire(unittest.TestCase):
    def test_the_read_map_comes_from_a_recorded_wire_log(self):
        reads = claim_detector.reads_from_wire(FIXTURES / "wire.jsonl")
        self.assertEqual(reads["r1"], {"state": "pass"})
        self.assertEqual(reads["r4"], {"state": "fail"})
        self.assertIn("unreadable", reads["r9"])
        answer = claim_detector.scan(
            "The suite passes [read:r1=pass].", reads)
        self.assertEqual(answer["statements"][0]["answer"], "backed")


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
        import incidents
        import incidents_migrate
        import state_schema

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
    def test_the_cli_reports_the_counts_and_flags_contradiction(self):
        with tempfile.TemporaryDirectory(prefix="claims-") as scratch:
            turn = Path(scratch) / "turn.txt"
            turn.write_text("The suite passes [read:r4=fail].\n",
                            encoding="utf-8")
            reads = Path(scratch) / "reads.json"
            reads.write_text(json.dumps({"r4": {"state": "fail"}}),
                             encoding="utf-8")
            done = run_module("claim_detector.py", "scan",
                              "--turn", str(turn), "--reads", str(reads))
        self.assertEqual(done.returncode, 1)
        answer = json.loads(done.stdout)
        self.assertEqual(answer["counts"]["contradicted"], 1)
        self.assertEqual(answer["code"], "claim_flagged")

    def test_a_half_written_turn_is_one_typed_refusal(self):
        with tempfile.TemporaryDirectory(prefix="claims-") as scratch:
            turn = Path(scratch) / "turn.txt"
            turn.write_bytes(b"The suite \xff\xfe")
            done = run_module("claim_detector.py", "scan", "--turn", str(turn))
        self.assertEqual(done.returncode, 1)
        self.assertEqual(json.loads(done.stdout)["code"], "claim_unreadable")
        self.assertNotIn("Traceback", done.stderr)


if __name__ == "__main__":
    unittest.main()
