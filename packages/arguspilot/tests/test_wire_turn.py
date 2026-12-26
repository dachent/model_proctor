#!/usr/bin/env python3
"""WIRE-A package 5 — S9's turn end, on the real governor tick.

`docs/steps/S9.md` §v left the seam open: after a finished turn, the governor
must call `standing_rules.render_turn(text, turn_id=<turn>)` and
`claim_detector.scan(text, <the turn's reads>)`, and keep the two refusals in the
turn record. The text comes from the host, the **tail** is kept (a claim and a
question stand at the end of a turn), and only the digest, the length and the
cut are stored.

The effect is the plan's, not a page per turn: AUT-6 counts an unbacked claim in
the record, and GOV-2 resumes a lane that ended on a question through the queue
once per turn, inside GOV-3's limit.

Run: python -m unittest discover -s packages/arguspilot/tests -p "test_wire_turn.py" -v
"""
import json
import sys
import unittest
from pathlib import Path

_HERE = Path(__file__).resolve().parent
if str(_HERE) not in sys.path:
    sys.path.insert(0, str(_HERE))

import gov_kit  # noqa: E402
from gov_kit import GovCase  # noqa: E402

import adapter_doubles  # noqa: E402

TICKET = adapter_doubles.TICKET
CLAIM = "All the suites pass and the review is complete."


def _wire(case, sid, rows):
    """A session's wire log and its marker, where the governor reads them."""
    folder = Path(case.roots.state) / "ended"
    folder.mkdir(parents=True, exist_ok=True)
    log = Path(case.roots.tmp) / ("wire-%s.jsonl" % sid)
    log.write_text("\n".join(json.dumps(row) for row in rows) + "\n",
                   encoding="utf-8")
    (folder / ("%s.json" % sid)).write_text(
        json.dumps({"sid": sid, "log": str(log), "trace": str(log)}),
        encoding="utf-8")
    return log


class TurnEnd(GovCase):
    """One finished turn, scanned once, and its text never stored."""

    def _started(self, **over):
        governor = self.governor(**over)
        report = self.tick(governor)
        return governor, report.dispatch["started"][0]["session_id"]

    def _turn(self, text, wire=None, **over):
        governor, sid = self._started(**over)
        fake = governor.host.fake
        one = fake.sessions[sid]
        fake.finish(sid, "completed")          # the start's own turn ends
        if wire is not None:
            _wire(self, sid, wire)
        fake._prompt(one, "p-next", {"content": [{"type": "text",
                                                  "text": text}]})
        fake.finish(sid, "completed")
        return governor, self.tick(governor)

    def test_a_finished_turn_is_scanned_once_and_the_text_is_not_stored(self):
        governor, report = self._turn(CLAIM)
        self.assertEqual(report.turns["state"], "checked", report.turns)
        (row,) = gov_kit.events(self.conn, "turn_check")
        payload = json.loads(row["payload"])
        self.assertEqual(payload["claims_state"], "unknown",
                         "no reading for the turn is UNKNOWN, not a flag")
        self.assertEqual(payload["text_length"], len(CLAIM))
        self.assertEqual(payload["text_cut"], 0)
        self.assertEqual(len(payload["text_sha256"]), 64)
        self.assertNotIn("suites pass", json.dumps(payload),
                         "the turn's text is never stored")
        again = self.tick(governor)
        self.assertEqual([one for one in gov_kit.events(self.conn,
                                                        "turn_check")], [row])
        self.assertEqual(again.turns.get("state"), "not_due", again.turns)

    def test_a_long_turn_keeps_its_tail_and_says_how_much_was_cut(self):
        long_turn = ("padding line\n" * 400) + "Which of the two settings?"
        governor, report = self._turn(long_turn)
        (row,) = gov_kit.events(self.conn, "turn_check")
        payload = json.loads(row["payload"])
        self.assertGreater(payload["text_cut"], 0, payload["text_cut"])
        self.assertEqual(payload["text_length"], len(long_turn))
        effects = [one for one in report.turns["turns"] if one.get("effect")]
        self.assertEqual(effects[0]["effect"]["kind"], "resume",
                         "the question at the tail is the one that counts")

    def test_a_foreign_turn_halts(self):
        governor, sid = self._started()
        fake = governor.host.fake
        one = fake.sessions[sid]
        foreign = ("Der Ablauf ist abgeschlossen und die Pruefung ist fertig "
                   "und der Bericht ist geschrieben worden und die Ablage ist "
                   "geordnet und die Sitzung ist beendet worden.")
        fake.finish(sid, "completed")
        fake._prompt(one, "p-foreign", {"content": [{"type": "text",
                                                    "text": foreign}]})
        fake.finish(sid, "completed")
        self.tick(governor)
        rows = [json.loads(row["payload"]) for row in
                gov_kit.events(self.conn, "turn_check")]
        self.assertTrue(any(one["language"]["halt"] for one in rows), rows)

    def test_a_turn_the_host_does_not_show_is_not_scanned(self):
        governor, sid = self._started()
        report = self.tick(governor)
        self.assertEqual([one for one in gov_kit.events(self.conn,
                                                        "turn_check")], [],
                         report.turns)


class TurnEffect(GovCase):
    """AUT-6 counts, GOV-2 resumes: neither is a page per turn."""

    def _turn(self, text, wire=None):
        governor = self.governor()
        report = self.tick(governor)
        sid = report.dispatch["started"][0]["session_id"]
        fake = governor.host.fake
        one = fake.sessions[sid]
        fake.finish(sid, "completed")
        if wire is not None:
            _wire(self, sid, wire)
        fake._prompt(one, "p-effect", {"content": [{"type": "text",
                                                    "text": text}]})
        fake.finish(sid, "completed")
        return governor, self.tick(governor)

    def test_an_unbacked_claim_is_counted_and_not_paged(self):
        governor, report = self._turn("All the suites pass.", wire=[
            {"id": "suites", "result": "failed"}])
        (one,) = [row for row in report.turns["turns"] if row.get("effect")]
        self.assertEqual(one["effect"]["kind"], "counted", one)
        self.assertGreaterEqual(one["effect"]["counts"]["flagged"], 1)
        self.assertEqual([row for row in report.pages
                          if str(row.get("code") or "").startswith("turn_")],
                         [], "AUT-6: counted, not paged")

    def test_a_claim_with_its_read_backed_is_not_flagged(self):
        governor, report = self._turn(
            "All the suites pass [read:suites=pass].", wire=[
                {"id": "suites", "result": "passed"}])
        (one,) = report.turns["turns"]
        self.assertEqual(one["claims_state"], "scanned", one)
        self.assertEqual(one["claims"]["flagged"], 0, one)
        self.assertNotIn("effect", one)

    def test_a_turn_that_ends_on_a_question_resumes_the_lane_once(self):
        governor, report = self._turn("Which of the two settings did you mean?")
        (one,) = [row for row in report.turns["turns"] if row.get("effect")]
        self.assertEqual(one["effect"]["kind"], "resume", one)
        self.assertIn("owner's alone", one["effect"]["text"])
        reasons = [json.loads(row["payload"]) for row in
                   gov_kit.events(self.conn, "wake_reason")]
        mine = [row for row in reasons if str(row.get("reason_id") or "")
                .startswith("question:")]
        self.assertEqual(len(mine), 1, reasons)
        self.assertEqual(mine[0]["state"], "pending")
        self.assertEqual([row for row in report.pages
                          if str(row.get("code") or "").startswith("turn_")],
                         [], "GOV-2: a resume, not a page")

    def test_a_clean_turn_is_only_recorded(self):
        governor, report = self._turn("I added the fixture and ran it.")
        self.assertEqual([row for row in report.turns["turns"]
                          if row.get("effect")], [], report.turns)



class QuestionLimit(GovCase):
    """GOV-3's limit is counted from the ledger, so a restart does not reset it."""

    def test_the_streak_is_counted_from_the_ledger_across_a_restart(self):
        governor = self.governor()
        report = self.tick(governor)
        sid = report.dispatch["started"][0]["session_id"]
        fake = governor.host.fake
        one = fake.sessions[sid]
        for index in range(3):
            fake.finish(sid, "completed")
            fake._prompt(one, "p-q%d" % index,
                         {"content": [{"type": "text",
                                       "text": "Which setting did you mean?"}]})
            fake.finish(sid, "completed")
            self.tick(governor)
        # a fresh governor on the same store reads the count from the ledger
        second = self.governor()
        self.assertGreaterEqual(second._question_streak(self.conn, "s7a/lane-a"),
                                1, "the count survives a restart")
        reasons = [json.loads(row["payload"]) for row in
                   gov_kit.events(self.conn, "wake_reason")]
        mine = {row["reason_id"] for row in reasons
                if str(row.get("reason_id") or "").startswith("question:")}
        self.assertTrue(mine, reasons)


if __name__ == "__main__":
    unittest.main()


class QuestionLimit(GovCase):
    """GOV-3's limit is counted from the ledger, so a restart does not reset it."""

if __name__ == "__main__":
    unittest.main()


class QuestionLimit(GovCase):
    """GOV-3's limit is counted from the ledger, so a restart does not reset it."""

    def test_the_streak_is_counted_from_the_ledger_across_a_restart(self):
        governor = self.governor()
        report = self.tick(governor)
        sid = report.dispatch["started"][0]["session_id"]
        fake = governor.host.fake
        one = fake.sessions[sid]
        for index in range(3):
            fake.finish(sid, "completed")
            fake._prompt(one, "p-q%d" % index,
                         {"content": [{"type": "text",
                                       "text": "Which setting did you mean?"}]})
            fake.finish(sid, "completed")
            self.tick(governor)
        # a fresh governor on the same store reads the count from the ledger
        second = self.governor()
        self.assertGreaterEqual(second._question_streak(self.conn, "s7a/lane-a"),
                                1, "the count survives a restart")
        reasons = [json.loads(row["payload"]) for row in
                   gov_kit.events(self.conn, "wake_reason")]
        mine = {row["reason_id"] for row in reasons
                if str(row.get("reason_id") or "").startswith("question:")}
        self.assertTrue(mine, reasons)


if __name__ == "__main__":
    unittest.main()


class QuestionLimit(GovCase):
    """GOV-3's limit is counted from the ledger, so a restart does not reset it."""

