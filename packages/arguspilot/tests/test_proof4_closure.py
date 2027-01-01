#!/usr/bin/env python3
"""CLO-1#4: a text changed while the governor is down withdraws at the next start.

R24 (plan row CLO-1, the Neon 2026-12 row): "an acceptance text changed while the
governor is down withdraws the ask at the next start". The record carries the
acceptance text's hash, not a memory, so the first tick of a **newly started**
governor finds the change and withdraws the ask.

This node asks the question with one governor, answers it, then closes that
governor -- nothing ticks while the text is edited -- edits the ticket's
acceptance text through the durable tracker, starts a second governor over the
same store and platform, and reads the **first** tick of the new one. The
fixture's own steps are the closing suite's (`test_gov_closing_way`), bound here
by name so the class is readable by `scripts/count_tests.py`.

Run: python -m unittest discover -s packages/arguspilot/tests -p "test_proof4_closure.py" -v
"""
import sys
import unittest
from pathlib import Path

_HERE = Path(__file__).resolve().parent
if str(_HERE) not in sys.path:
    sys.path.insert(0, str(_HERE))

import gov_kit  # noqa: E402
import test_gov_closing_way as closing  # noqa: E402

TICKET = closing.TICKET
KitBase = closing.KitBase


class Down(gov_kit.GovCase):
    """The closing suite's fixture, without a base from another test module."""

    prepare = closing.ClosingBase.prepare
    governor_for = closing.ClosingBase.governor_for
    project = closing.ClosingBase.project
    merge = closing.ClosingBase.merge
    tracker_state = closing.ClosingBase.tracker_state
    record_verdict = closing.ClosingBase.record_verdict
    session = closing.ClosingBase.session
    start_run = closing.ClosingBase.start_run
    completion = closing.ClosingBase.completion
    answer = closing.ClosingBase.answer
    done_line = closing.ClosingBase.done_line
    tick = closing.ClosingBase.tick
    row = closing.ClosingBase.row
    comments = closing.ClosingBase.comments
    ticket_state = closing.ClosingBase.ticket_state
    tracker_ticket_state = closing.ClosingBase.tracker_ticket_state
    ticket = KitBase.ticket
    flush = KitBase.flush
    rows = KitBase.rows
    items = KitBase.items
    git_commit = KitBase.git_commit

    def setUp(self):
        gov_kit.GovCase.setUp(self)
        import ledger
        self.ledger = ledger.Ledger(conn=self.conn)
        self.bodies = {}
        self.tracker_path = Path(self.roots.tmp) / "tracker.json"
        self.flush()
        self.number = None
        self.one = None

    def test_a_text_changed_while_down_withdraws_on_the_first_tick_after(self):
        governor = self.prepare(merged=False)
        self.completion(governor)
        self.merge()
        first = self.tick(governor)
        asked = self.row(first)
        self.assertEqual(asked["state"], "asked", asked)
        self.answer(governor, closing.done_ask.done_line(TICKET,
                                                        asked["record"]))
        # the governor stops: this object is closed and nothing ticks
        governor.close()
        # a new governor over the same store and the same durable tracker
        restarted = self.governor_for(self.one)
        tracker = restarted._raw_tracker
        seat = tracker.tickets[TICKET]
        moved = closing.kit.body(closing.kit.PROOF,
                                 [closing.kit.ITEM_ONE + ", now with a second "
                                  "sentence", closing.kit.ITEM_TWO])
        tracker.tickets[TICKET] = closing.ifc.TicketView(
            seat.key, seat.state, seat.revision + 1, title=seat.title,
            body=moved, dependencies=seat.dependencies)
        tracker._save()
        second = self.tick(restarted)
        row = self.row(second)
        self.assertEqual(row["state"], "withdrawn", second.closing)
        self.assertEqual(self.ticket_state(), "INTEGRATE")
        self.assertEqual(self.tracker_ticket_state(restarted), "INTEGRATE")
        self.assertIn("acceptance text changed",
                      " ".join(str(one) for one in row.get("missing") or ()),
                      "the withdrawal names the changed text: %r" % (row,))


if __name__ == "__main__":
    unittest.main()
