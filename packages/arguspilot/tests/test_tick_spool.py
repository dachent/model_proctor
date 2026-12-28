#!/usr/bin/env python3
"""LED-2 at the tick: a spool request's revision, judged where it is taken (hole 10).

The rule was shown at `StateCommands` only. Here the shipped tick takes three
requests from the spool: one carrying a revision **older** than the register's
for its ticket, one carrying the revision of **another ticket** (newer for the
one it names), and one carrying its own — and the answers are the tick's:
`STALE_REVISION`, `REQUEST_INVALID`, and a taken request.

Run: python -m unittest discover -s packages/arguspilot/tests -p "test_tick_spool.py" -v
"""
import sys
import unittest
from pathlib import Path

_HERE = Path(__file__).resolve().parent
if str(_HERE) not in sys.path:
    sys.path.insert(0, _HERE)

import gov_kit  # noqa: E402
from gov_kit import GovCase  # noqa: E402

import adapter_doubles  # noqa: E402
import interfaces as ifc  # noqa: E402
import state_service  # noqa: E402

TICKET = adapter_doubles.TICKET
OTHER = "PROJ-3"


class Revisions(GovCase):
    def request(self, governor, request_id, ticket, revision):
        request = ifc.StateRequest(request_id=request_id, sid="ops",
                                   verb="reconcile", register_revision=revision,
                                   ticket_key=ticket, payload={})
        state_service.write_request(Path(governor.spool), request)
        return request

    def answer(self, governor, request):
        return state_service.read_answer(Path(governor.spool), request.sid,
                                         request.request_id)

    def test_a_stale_and_another_tickets_revision_are_refused_a_good_one_taken(self):
        governor = self.governor()
        # the kit records the owner's plan for TICKET, so the two tickets'
        # revisions differ: the standing entities count for both, TICKET's own
        # events only for it
        first = int(governor.register().revision(TICKET))
        second = int(governor.register().revision(OTHER))
        self.assertNotEqual(first, second, (first, second))
        high_ticket, high = ((TICKET, first) if first > second
                             else (OTHER, second))
        low_ticket, low = ((OTHER, second) if first > second
                           else (TICKET, first))
        # the high ticket's request carrying the low revision is stale; the low
        # ticket's carrying the high one is newer than its register
        stale = self.request(governor, "tick-b-stale", high_ticket, low)
        other = self.request(governor, "tick-b-other", low_ticket, high)
        good = self.request(governor, "tick-b-good", low_ticket, low)
        self.tick(governor)
        refused_stale = self.answer(governor, stale)
        self.assertFalse(refused_stale.ok, refused_stale)
        self.assertEqual(refused_stale.code, ifc.STALE_REVISION, refused_stale)
        refused_other = self.answer(governor, other)
        self.assertFalse(refused_other.ok, refused_other)
        self.assertEqual(refused_other.code, ifc.REQUEST_INVALID, refused_other)
        taken = self.answer(governor, good)
        self.assertTrue(taken.ok, taken)
        # one bad request did not stop the others: the good one was taken in the
        # same tick as the two refusals
        self.assertIsNone(getattr(taken, "code", None), taken)


class OwnAccount(GovCase):
    """LED-4#0: drift tells our own account by the tracker's answer, at the tick."""

    def reconcile(self, governor, request_id, ticket):
        revision = int(governor.register().revision(ticket))
        request = ifc.StateRequest(request_id=request_id, sid="ops",
                                   verb="reconcile", register_revision=revision,
                                   ticket_key=ticket,
                                   payload={"tickets": [ticket]})
        state_service.write_request(Path(governor.spool), request)
        self.tick(governor)
        return state_service.read_answer(Path(governor.spool), request.sid,
                                         request.request_id)

    def kinds(self, answer):
        found = (answer.payload or {}).get("found") or []
        return [one.get("why") for one in found
                if str(one.get("why") or "").startswith("comment:")]

    def say(self, governor, ticket, comment_id, author, body):
        tracker = governor._raw_tracker           # the kit's own reach (gov_kit)
        tracker.comments.setdefault(ticket, []).append(
            ifc.Comment(comment_id=comment_id, author_id=author, at="t",
                        body=body, key=None))

    def test_our_own_keyless_comment_is_flagged_once_and_a_persons_is_not(self):
        governor = self.governor()
        # the account the tracker is authenticated as: the fake writes as its
        # `author`, as the shipped adapter's "myself" call answers — never a
        # config word, and nothing is read again per tick (asked once, cached)
        ours = "harness-bot"
        governor._raw_tracker.author = ours
        self.say(governor, TICKET, "c-ours", ours, "no key here")
        self.say(governor, TICKET, "c-person", "a person", "a question")
        answer = self.reconcile(governor, "tick-o22-ours", TICKET)
        self.assertTrue(answer.ok, answer)
        self.assertEqual(self.kinds(answer).count("comment:no-key"), 1, answer)

    def test_an_unreadable_identity_is_named_never_nothing_found(self):
        governor = self.governor()
        governor._raw_tracker.author = ""   # the platform cannot state it
        self.say(governor, TICKET, "c-1", "someone", "a question")
        answer = self.reconcile(governor, "tick-o22-unknown", TICKET)
        self.assertTrue(answer.ok, answer)
        kinds = self.kinds(answer)
        self.assertIn("comment:identity-unknown", kinds, answer)
        self.assertNotIn("comment:no-key", kinds, answer)

    def test_a_shared_login_is_one_named_state_at_the_tick_and_in_the_status(self):
        """LED-4#0 (r24): no separate governor account — the credential is the owner's."""
        import copy
        import gov_kit
        ours = "harness-bot"
        project = copy.deepcopy(gov_kit.PROJECT)
        project["tracker"]["owner"] = ours       # the account the project names
        project["selection"] = {"keys": [TICKET]}
        governor = self.governor(project=project)
        governor._raw_tracker.author = ours      # the account it writes as
        self.say(governor, TICKET, "c-ours-1", ours, "an ordinary comment")
        self.say(governor, TICKET, "c-ours-2", ours, "another ordinary one")
        answer = self.reconcile(governor, "tick-o22-shared", TICKET)
        self.assertTrue(answer.ok, answer)
        kinds = self.kinds(answer)
        self.assertEqual(kinds.count("comment:owner-account"), 1, answer)
        self.assertNotIn("comment:no-key", kinds, answer)
        import views
        body = views.status(str(self.roots.state), db_path=str(self.roots.db))
        row = next(one for one in body["rows"]
                   if one["name"] == "owner_shared")
        self.assertEqual(row["state"], views.UNKNOWN, row)
        self.assertIn("writes with the owner's account", row.get("why") or "")
        # J-c (2) / r27: a permanent UNKNOWN must not keep the doctor red — the
        # shared state has a row of its own, named and exempt; `owner_account`
        # keeps its own verdict and is not exempt
        import ops
        doctor = ops.doctor(str(self.roots.state), db_path=str(self.roots.db))
        names = [one["name"] for one in doctor["not_clean"]]
        self.assertNotIn("owner_shared", names, doctor["not_clean"])
        exempt = {one["name"]: one["reason"] for one in doctor["exempt"]}
        self.assertIn("owner_shared", exempt, exempt)
        self.assertNotIn("owner_account", exempt, exempt)
        self.assertIn("owner's own account", exempt["owner_shared"])
        kept = next(one for one in doctor["status"]["rows"]
                    if one["name"] == "owner_shared")
        self.assertEqual(kept["state"], views.UNKNOWN, kept)


if __name__ == "__main__":
    unittest.main()
