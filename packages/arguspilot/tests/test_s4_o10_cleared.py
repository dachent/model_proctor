#!/usr/bin/env python3
"""CLO-1 R11 (S4-O10): a record made stale by an amended acceptance item is
cleared at the tick, not only un-asked.

`gov/closing.stage()` withdrew the Done ask when the ticket's words moved, and
left the closure record **current**: the next reader found a record whose facts
are not the ticket's. `closure_store.clear_record` is the store's own function
for that, and this file drives the real `Governor.tick()` over the closed kit.
"""
import json
import sys
import unittest
from pathlib import Path

_HERE = Path(__file__).resolve().parent
if str(_HERE) not in sys.path:
    sys.path.insert(0, str(_HERE))

import test_gov_closing_way as way  # noqa: E402
import test_gov_item_receipts as kit  # noqa: E402

import closure_store  # noqa: E402
import done_ask  # noqa: E402
import interfaces as ifc  # noqa: E402

TICKET = kit.TICKET


class Amended(unittest.TestCase):
    """The kit's own world, one case at a time, with this file's assertions."""

    def setUp(self):
        self.case = way.ClosingBase("run")
        self.case.setUp()
        self.addCleanup(self.case.doCleanups)

    #: The kit's helpers, named here so a reader (and the test counter, which
    #: reads the tree and refuses a `__getattr__`) sees what this file uses.
    def prepare(self, **options):
        return self.case.prepare(**options)

    def completion(self, *args, **options):
        return self.case.completion(*args, **options)

    def merge(self, *args, **options):
        return self.case.merge(*args, **options)

    def tick(self, *args, **options):
        return self.case.tick(*args, **options)

    def row(self, *args, **options):
        return self.case.row(*args, **options)

    def answer(self, *args, **options):
        return self.case.answer(*args, **options)

    def rows(self, *args, **options):
        return self.case.rows(*args, **options)

    def record(self, governor):
        store = closure_store.ClosureStore(governor.store().connection())
        return store.current(governor.store().connection(), TICKET)

    def served(self):
        """A ticket whose record was issued and whose ask was sent."""
        governor = self.prepare(merged=False)
        self.completion(governor)
        self.merge()
        asked = self.row(self.tick(governor))
        self.assertEqual(asked["state"], "asked", asked)
        self.answer(governor, done_ask.done_line(TICKET, asked["record"]))
        return governor, asked["record"]

    def amend(self, governor):
        tracker = governor._raw_tracker
        seat = tracker.tickets[TICKET]
        moved = kit.body(kit.PROOF,
                         [kit.ITEM_ONE + ", now with a second sentence",
                          kit.ITEM_TWO])
        tracker.tickets[TICKET] = ifc.TicketView(
            seat.key, seat.state, seat.revision + 1, title=seat.title,
            body=moved, dependencies=seat.dependencies)
        tracker._save()

    def test_an_amended_item_clears_the_record_and_withdraws_the_ask(self):
        governor, issued = self.served()
        self.assertIsNotNone(self.record(governor), "no record was issued")
        self.amend(governor)
        second = self.tick(governor)
        row = self.row(second)
        self.assertEqual(row["state"], "withdrawn", row)
        self.assertTrue(row.get("cleared"), row)
        self.assertIsNone(self.record(governor),
                          "the stale record is still current")
        cleared = self.rows(
            "SELECT payload FROM events WHERE entity_type='closure_record' "
            "AND entity_id=? ORDER BY seq", (TICKET,))
        actions = [json.loads(one["payload"]).get("action") or
                   json.loads(one["payload"]).get("state")
                   for one in cleared]
        self.assertIn("cleared", [str(one) for one in actions], actions)

    def test_a_record_whose_facts_hold_stays_current(self):
        governor, issued = self.served()
        self.assertIsNotNone(self.record(governor), "no record was issued")
        again = self.tick(governor)
        row = self.row(again)
        self.assertNotEqual(row["state"], "withdrawn", row)
        self.assertIsNotNone(self.record(governor),
                             "a current record was cleared")


if __name__ == "__main__":
    unittest.main()
