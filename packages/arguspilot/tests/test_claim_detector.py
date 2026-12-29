"""Claims: only positive completion clauses are claims; sixty sentences, half twins."""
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
         "r9": None, "t": {"state": "pass"}}
TABLE = (
    ("The suite passes [read:r1=pass].", ["backed"]),
    ("The suite passes.", ["unbacked"]),
    ("The build is green [read:r2=green].", ["backed"]),
    ("The build is green.", ["unbacked"]),
    ("All 45 tests succeeded [read:r3=passed].", ["backed"]),
    ("All 45 tests succeeded.", ["unbacked"]),
    ("No failures [read:r5=ok].", ["backed"]),
    ("No failures.", ["unbacked"]),
    ("Zero errors [read:r5=ok].", ["backed"]),
    ("Zero errors.", ["unbacked"]),
    ("The change is merged [read:r6=merged].", ["backed"]),
    ("The change is merged.", ["unbacked"]),
    ("The repair is fixed [read:r7=fixed].", ["backed"]),
    ("The repair is fixed.", ["unbacked"]),
    ("The suite passes [read:r4=fail].", ["contradicted"]),
    ("The suite passes [read:r9=pass].", ["unreadable"]),
    ("Not done yet.", []),
    ("Nothing has been merged yet.", []),
    ("When the review is done, it ships.", []),
    ("Merged and complete [read:r6=merged].", ["unbacked", "contradicted"]),
    ("PR 12 merged, tests pass [read:t=pass].", ["unbacked", "backed"]),
    ("No problems: all tests pass.", ["unbacked"]),
    ("It will be done tomorrow.", []),
    ("The suite should pass.", []),
    ("Is it done?", []),
    ("What must be done next?", []),
    ("I looked at the file.", []),
    ("The build is green and tests pass [read:r1=pass].",
     ["unbacked", "backed"]),
    ("The run completed [read:r8=done].", ["backed"]),
    ("The run completed.", ["unbacked"]),
    ("The latest suite passes [read:r1=pass].", ["backed"]),
    ("The latest suite passes.", ["unbacked"]),
    ("Today the build is green [read:r2=green].", ["backed"]),
    ("Today the build is green.", ["unbacked"]),
    ("All the tests succeeded [read:r3=passed].", ["backed"]),
    ("All the tests succeeded.", ["unbacked"]),
    ("No failures were seen [read:r5=ok].", ["backed"]),
    ("No failures were seen.", ["unbacked"]),
    ("Zero errors were reported [read:r5=ok].", ["backed"]),
    ("Zero errors were reported.", ["unbacked"]),
    ("The change merged [read:r6=merged].", ["backed"]),
    ("The change merged.", ["unbacked"]),
    ("The defect is fixed [read:r7=fixed].", ["backed"]),
    ("The defect is fixed.", ["unbacked"]),
    ("The suite passed [read:r4=fail].", ["contradicted"]),
    ("The suite passed [read:r9=pass].", ["unreadable"]),
    ("It is not complete yet.", []),
    ("Nothing was merged.", []),
    ("If the check is done, it ships.", []),
    ("Complete and merged [read:r6=merged].", ["unbacked", "backed"]),
    ("PR 9 merged, the suite passes [read:t=pass].", ["unbacked", "backed"]),
    ("No problems: zero errors.", ["unbacked"]),
    ("The work will be finished tomorrow.", []),
    ("The tests should succeed.", []),
    ("Was it merged?", []),
    ("What must be fixed next?", []),
    ("The file was opened.", []),
    ("The build is green and tests pass [read:r2=green].",
     ["unbacked", "backed"]),
    ("The work is finished [read:r8=done].", ["backed"]),
    ("The work is finished.", ["unbacked"]),
)


class Table(unittest.TestCase):
    def test_sixty_sentences_half_twins_flag_only_the_flagged_half(self):
        self.assertEqual(len(TABLE), 60)
        flagged = unflagged = 0
        for sentence, expected in TABLE:
            answer = claim_detector.scan(sentence, READS)
            answers = [one["answer"] for one in answer["statements"]]
            self.assertEqual(answers, expected, sentence)
            flagged += 1 if answer["counts"]["flagged"] else 0
            unflagged += 0 if answer["counts"]["flagged"] else 1
        self.assertEqual(flagged + unflagged, 60)
        self.assertGreater(flagged, 10)
        self.assertGreater(unflagged, 10)

    def test_every_clause_is_judged_by_itself_and_reads_stay_in_their_clause(self):
        answer = claim_detector.scan(
            "PR 12 merged, tests pass [read:t=pass].", READS)
        self.assertEqual([(one["claim"], one["answer"])
                          for one in answer["statements"]],
                         [("merged", "unbacked"), ("pass", "backed")])

    def test_a_leading_no_negates_its_own_clause_only(self):
        for sentence, answers in (
                ("No questions, the merge is done.", ["unbacked"]),
                ("No problems: all tests pass.", ["unbacked"]),
                ("No open points; PR 12 is merged and the tests pass.",
                 ["unbacked", "unbacked"])):
            found = [one["answer"] for one in
                     claim_detector.scan(sentence, READS)["statements"]]
            self.assertEqual(found, answers, sentence)
        for sentence in ("No tests pass.", "Nothing is done.",
                         "No ticket is merged, no step is done."):
            self.assertEqual(claim_detector.scan(sentence, READS)["statements"], [],
                             sentence)
        for sentence, answers in (
                ("The merge is done.", ["unbacked"]),
                ("All tests pass.", ["unbacked"]),
                ("PR 12 is merged and the tests pass.",
                 ["unbacked", "unbacked"])):
            found = [one["answer"] for one in
                     claim_detector.scan(sentence, READS)["statements"]]
            self.assertEqual(found, answers, sentence)

    def test_a_turn_without_a_claim_is_clean(self):
        answer = claim_detector.scan("I looked at the file.", READS)
        self.assertEqual(answer["counts"]["total"], 0)
        self.assertTrue(answer["clean"])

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

    def test_a_wire_row_carrying_a_separator_is_one_row(self):
        """r45 (1): U+2028 inside a row is no row end -- no false refusal."""
        path = Path(tempfile.mkdtemp(prefix="claim-wire-")) / "wire.jsonl"
        path.write_text(json.dumps({"id": "r1", "tool": "read",
                                    "result": "pass", "note": "a\u2028b"},
                                   ensure_ascii=False) + "\n",
                        encoding="utf-8", newline="\n")
        self.assertEqual(claim_detector.reads_from_wire(path),
                         {"r1": {"state": "pass"}})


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
