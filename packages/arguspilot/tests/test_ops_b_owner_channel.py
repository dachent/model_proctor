#!/usr/bin/env python3
"""The owner's comment is the one act a gated action waits for (AUT-2, AUT-1 R8).

The gate here is a hold the owner placed: the tick evaluates its predicates and
leaves it held, and the action it gates waits. Then the owner writes one line on
the ticket — `GO <KEY>` — and the same tick's owner channel releases exactly that
hold, with the comment id as the source. A spent comment releases nothing, an
answer naming another ticket releases nothing, a comment by anyone else is
recorded RELAYED and approves nothing, and the owner's prose is recorded UNCLEAR
and approves nothing either.

Every case runs through the shipped tick: the hold is placed through the
register's own `place_hold`, the comment is a comment on the ticket the tracker
holds, and the release is `release_hold` reading the owner channel's record.

Run: python -m unittest discover -s packages/arguspilot/tests -p "test_ops_b_owner_channel.py" -v
"""
import sys
import unittest
from pathlib import Path

_HERE = Path(__file__).resolve().parent
if str(_HERE) not in sys.path:
    sys.path.insert(0, str(_HERE))

import gov_kit  # noqa: E402
import interfaces as ifc  # noqa: E402
from gov_kit import GovCase  # noqa: E402

import grant_register  # noqa: E402

LANE = "s7a/lane-a"
TICKET = gov_kit.adapter_doubles.TICKET
OTHER = "PROJ-2"
OWNER = "acct-owner"
STRANGER = "acct-stranger"


class OwnerChannel(GovCase):
    """One governor, kept across ticks; its tracker holds the owner's answers."""

    def _project(self):
        """The kit's project, as a jira project with an owner.

        A comment's source form is the platform's (`jira:comment:<id>`), so the
        project names the kind whose ids are numeric; the adapter is still the
        kit's strict tracker, which is what a platform double is.
        """
        body = dict(gov_kit.PROJECT)
        body["code"] = dict(body["code"], owner=OWNER)
        body["tracker"] = dict(body["tracker"], kind="jira", project="PROJ")
        return body

    def _governor(self):
        return self.governor(project=self._project())

    def _register(self):
        """The register on the kit's own store: one governor per root, so no
        second governor is started just to write a row."""
        import ledger as ledger_module
        return grant_register.AuthorityRegister(
            ledger_module.Ledger(conn=self.conn))

    def _hold(self, ticket=TICKET):
        """A hold the owner placed, on one ticket, waiting on a predicate."""
        register = self._register()
        hold = register.place_hold(
            "ticket:" + ticket, "the owner said to wait before this lands",
            "jira:comment:900",
            [ifc.HoldPredicate("at_green", at_id="AT-999")])
        self.hold_id = hold.hold_id
        return hold

    def _state(self, hold_id=None):
        register = self._register()
        wanted = hold_id or self.hold_id
        for one in register.holds() or ():
            if one.hold_id == wanted:
                return one
        return None

    def _answer(self, governor, body, author=OWNER, comment_id=None):
        governor._raw_tracker.comments.setdefault(TICKET, []).append(
            ifc.Comment(str(comment_id or self._next()), author,
                        "2026-12-26T00:00:00", body=body, key=TICKET))

    def _next(self):
        self._ids = getattr(self, "_ids", 1000) + 1
        return self._ids

    def test_1_the_hold_waits_through_a_tick(self):
        governor = self._governor()
        self._hold()
        self.tick(governor)
        held = self._state()
        self.assertIsNotNone(held)
        self.assertEqual(held.state, "held")

    def test_2_the_owners_go_releases_exactly_that_hold(self):
        governor = self._governor()
        self._hold()
        self.tick(governor)
        self._answer(governor, "GO " + TICKET)
        self.tick(governor)
        released = self._state()
        self.assertEqual(released.state, "released", released)
        acts = [one for body in self._events(governor)
                for one in body.get("acts") or ()]
        self.assertEqual([one["done"] for one in acts], ["hold_released"], acts)
        self.assertTrue(acts[0]["source"].startswith("jira:comment:"), acts)

    def test_3_a_spent_comment_releases_no_second_hold(self):
        governor = self._governor()
        self._hold()
        self.tick(governor)
        self._answer(governor, "GO " + TICKET)
        self.tick(governor)
        self.assertEqual(self._state().state, "released")
        second = self._hold()
        # the same comment id, now offering the same ticket again
        self._answer(governor, "GO " + TICKET, comment_id=1001)
        self.tick(governor)
        self.assertEqual(self._state(second.hold_id).state, "held")

    def test_4_an_answer_for_another_ticket_releases_nothing(self):
        governor = self._governor()
        self._hold()
        self.tick(governor)
        self._answer(governor, "GO " + OTHER)
        self.tick(governor)
        self.assertEqual(self._state().state, "held")

    def test_5_a_strangers_go_is_relayed_and_releases_nothing(self):
        governor = self._governor()
        self._hold()
        self.tick(governor)
        self._answer(governor, "GO " + TICKET, author=STRANGER)
        self.tick(governor)
        self.assertEqual(self._state().state, "held")
        bodies = self._events(governor)
        relayed = [body for body in bodies if body.get("relayed")]
        self.assertTrue(relayed, bodies)

    def test_6_the_owners_prose_is_unclear_and_releases_nothing(self):
        governor = self._governor()
        self._hold()
        self.tick(governor)
        self._answer(governor, "let this one wait until the suites are green")
        self.tick(governor)
        self.assertEqual(self._state().state, "held")
        bodies = self._events(governor)
        self.assertTrue([body for body in bodies if body.get("unclear")], bodies)

    def test_7_an_edit_before_the_act_is_read_as_new_content(self):
        governor = self._governor()
        self._hold()
        self.tick(governor)
        self._answer(governor, "GO " + OTHER, comment_id=1002)
        self.tick(governor)
        self.assertEqual(self._state().state, "held")
        # the owner corrects the same comment to name this ticket
        comments = governor._raw_tracker.comments[TICKET]
        comments[-1] = ifc.Comment("1002", OWNER, "2026-12-26T00:00:10",
                                   body="GO " + TICKET, key=TICKET)
        self.tick(governor)
        self.assertEqual(self._state().state, "released")

    def _ask(self, subject=TICKET, question="q-1", text="May this land?"):
        """One ask, through the product's own recorder."""
        import ask as ask_module
        import ledger as ledger_module
        ledger = ledger_module.Ledger(conn=self.conn)
        ask_module.record_ask({"connection": self.conn, "ledger": ledger},
                              [{"id": question, "subject": subject,
                                "kind": "decision", "text": text}],
                              ask_id=question)

    def test_8_an_ask_is_answered_by_the_act_that_names_it(self):
        governor = self._governor()
        self._ask()
        self.tick(governor)
        self._answer(governor, "SCOPE " + TICKET + ": tests/")
        self.tick(governor)
        acts = [one for body in self._events(governor)
                for one in body.get("acts") or ()]
        self.assertEqual([one["done"] for one in acts], ["grant"], acts)
        self.assertEqual(acts[0]["scope"], TICKET)
        self.assertTrue(acts[0]["source"].startswith("jira:comment:"), acts)
        conn = self.conn
        answers = [row[0] for row in conn.execute(
            "SELECT entity_id FROM events WHERE entity_type='answer'")]
        self.assertEqual(answers, [TICKET])

    def test_9_an_act_for_another_ticket_answers_no_ask(self):
        governor = self._governor()
        self._ask()
        self.tick(governor)
        self._answer(governor, "SCOPE " + OTHER + ": tests/")
        self.tick(governor)
        acts = [one for body in self._events(governor)
                for one in body.get("acts") or ()]
        self.assertEqual(acts, [])
        conn = self.conn
        self.assertEqual([row[0] for row in conn.execute(
            "SELECT entity_id FROM events WHERE entity_type='answer'")], [])

    @staticmethod
    def _events(governor):
        import json
        conn = governor.store().connection()
        out = []
        for row in conn.execute("SELECT payload FROM events WHERE "
                                "entity_type='owner_channel'"):
            try:
                out.append(json.loads(row["payload"] or "{}"))
            except ValueError:
                continue
        return out


if __name__ == "__main__":
    unittest.main()
