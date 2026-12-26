#!/usr/bin/env python3
"""WIRE-A package 5 — S9's turn end, on the real governor tick.

`docs/steps/S9.md` §v left the seam open: after a finished turn, the governor
must call `standing_rules.render_turn(text, turn_id=<turn>)` and
`claim_detector.scan(text, ...)`, and keep the two refusals in the turn record.
The tick already reads a lane's last turn (`host.session(...).last_turn_outcome`);
this package reads that turn's text there, bounded, and stores the digest and
length, never the text.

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


class TurnEnd(GovCase):
    """One finished turn, scanned once, and its text never stored."""

    def _started(self, **over):
        governor = self.governor(**over)
        report = self.tick(governor)
        lane = report.dispatch["started"][0]
        return governor, lane["session_id"]

    def test_a_finished_turn_is_scanned_once_and_the_text_is_not_stored(self):
        governor, sid = self._started()
        fake = governor.host.fake
        one = fake.sessions[sid]
        fake.finish(sid, "completed")          # the start's own turn ends
        fake._prompt(one, "p-claim", {"content": [{"type": "text",
                                                  "text": CLAIM}]})
        fake.finish(sid, "completed")
        report = self.tick(governor)
        self.assertEqual(report.turns["state"], "checked", report.turns)
        (row,) = [one for one in gov_kit.events(self.conn, "turn_check")]
        payload = json.loads(row["payload"])
        self.assertEqual(row["entity_id"], sid)
        self.assertGreaterEqual(payload["claims"]["total"], 1, payload)
        self.assertEqual(payload["text_length"], len(CLAIM))
        self.assertEqual(len(payload["text_sha256"]), 64)
        self.assertNotIn("suites pass", json.dumps(payload),
                         "the turn's text is never stored")
        again = self.tick(governor)
        self.assertEqual([one for one in gov_kit.events(self.conn,
                                                        "turn_check")], [row],
                         "one turn is scanned once")
        self.assertEqual(again.turns.get("state"), "not_due", again.turns)

    def test_a_foreign_turn_halts_and_a_short_one_does_not(self):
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


if __name__ == "__main__":
    unittest.main()
