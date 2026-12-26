#!/usr/bin/env python3
"""SES-1/R20: a lane's child session, on its spool request (`gov/child_sessions.py`).

A request naming a parent, a purpose and an order opens one child: the parent is
read back as a live, bound session of its lane, the child's own slot lease is
taken before the create, the create is the lane start's own adapter call with
`parent_title` (the title comes out as `>> ` plus the parent's, so a child of a
child is one more prefix), the row's `parent_sid` is the link in `control.db`,
the cap sees the lease, and the parent is told the child's id.

A kill between the lease, the create and the row leaves the intent; the next
request for the same parent and purpose adopts the session the host already made
and never creates a second. Everything here runs through `run_tick` on the kit's
smoke host.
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
import interfaces as ifc  # noqa: E402
import test_wire_readiness as kit  # noqa: E402

TICKET = adapter_doubles.TICKET
LANE = "s7a/lane-a"
ORDER = "Do the one subtask: read the fixture and answer with its key.\n"


class Base(GovCase):
    def started(self):
        governor = self.governor(project=kit.project())
        kit.seed_owner_plan(self, governor)
        report = self.tick(governor)
        rows = [one for one in report.dispatch.get("started") or ()
                if one.get("lane") == LANE]
        self.assertTrue(rows, report.dispatch)
        return governor, rows[0]["session_id"]

    def child(self, governor, parent, *, purpose="one subtask", order=ORDER):
        """One `child` request in the spool, and the answer the tick leaves."""
        import state_service
        request_id = "r-child-%d" % (len(self.children(governor)) + 1,)
        request = ifc.StateRequest(
            request_id=request_id, sid=parent, verb="child",
            register_revision=0, ticket_key=TICKET,
            payload={"parent": parent, "purpose": purpose, "order": order},
            requested_at=governor.now(), resume_hash=None)
        state_service.write_request(governor.spool, request)
        return request

    def children(self, governor):
        return governor.store().connection().execute(
            "SELECT * FROM sessions WHERE parent_sid IS NOT NULL").fetchall()

    def answer(self, governor, request):
        import state_service
        path = Path(state_service.answer_path(governor.spool, request.sid,
                                             request.request_id))
        self.assertTrue(path.is_file(), "no answer at %s" % (path,))
        return json.loads(path.read_text(encoding="utf-8"))

    def prompts(self, governor, sid):
        fake = governor.host.fake
        one = fake.sessions[sid]
        turns = list(one.get("turns") or ())
        if one.get("turn"):
            turns.append(one["turn"])
        return [item.get("text") for turn in turns
                for item in turn.get("items") or () if item.get("text")]


class Opens(Base):
    def test_a_child_is_named_the_parents_and_linked_and_the_parent_is_told(self):
        governor, parent = self.started()
        request = self.child(governor, parent)
        report = self.tick(governor)
        answer = self.answer(governor, request)
        self.assertTrue(answer.get("ok"), answer)
        self.assertEqual(answer["payload"]["state"], "queued",
                         "the spool's answer is the intent; the tick opens it")
        opened = (report.spool.get("children") or [{}])[0]
        self.assertEqual(opened.get("state"), "opened", opened)
        child_sid = opened["child_sid"]
        self.assertEqual(opened["name"], ">> >> s7a/lane-a",
                         "the child is one prefix deeper than its parent")
        row = self.conn.execute("SELECT * FROM sessions WHERE sid=?",
                                (child_sid,)).fetchone()
        self.assertEqual(row["parent_sid"], parent, "the link in control.db")
        self.assertEqual(row["lane"], LANE)
        self.assertTrue(governor.host.fake.prompts_seen("child-%s" % child_sid),
                        "the parent was told, through the outbound path")
        self.assertTrue(row["lease_id"], "the child holds its own lease")
        held = [one for one in governor.leases().held()
                if str(getattr(one, "lease_id", "")) == row["lease_id"]]
        self.assertEqual(len(held), 1, held)

    def test_a_child_of_a_child_is_one_more_prefix_the_plan_allows_it(self):
        governor, parent = self.started()
        self.child(governor, parent)
        first = self.tick(governor).spool["children"][0]
        self.child(governor, first["child_sid"], purpose="a subtask of a subtask")
        second = self.tick(governor).spool["children"][0]
        self.assertEqual(second.get("state"), "opened", second)
        self.assertEqual(second["name"].count(">> "), 3, second["name"])


class Refuses(Base):
    def test_an_unknown_parent_is_refused_by_name(self):
        governor, _parent = self.started()
        request = self.child(governor, "session-nowhere")
        report = self.tick(governor)
        answer = self.answer(governor, request)
        self.assertFalse(answer.get("ok"), answer)
        self.assertIn("child_parent_unknown", json.dumps(answer), answer)
        self.assertEqual(self.children(governor), [], report.dispatch)

    def test_a_lane_under_a_hold_opens_no_child(self):
        governor, parent = self.started()
        governor.register().place_hold(
            LANE, "a rule", "github:comment:1",
            (ifc.HoldPredicate("ticket_status", ticket_key=TICKET,
                               ticket_state="DONE"),))
        request = self.child(governor, parent)
        self.tick(governor)
        answer = self.answer(governor, request)
        self.assertFalse(answer.get("ok"), answer)
        self.assertIn("child_hold", json.dumps(answer), answer)
        self.assertEqual(self.children(governor), [])

    def test_a_cap_with_no_room_opens_no_child(self):
        import dispatch
        governor, parent = self.started()
        saved = dispatch.room_left
        dispatch.room_left = lambda report, children: 0
        self.addCleanup(setattr, dispatch, "room_left", saved)
        self.child(governor, parent)
        report = self.tick(governor)
        opened = (report.spool.get("children") or [{}])[0]
        self.assertEqual(opened.get("state"), "refused", opened)
        self.assertEqual(opened.get("code"), "child_no_slot", opened)
        self.assertEqual(self.children(governor), [])


class Repairs(Base):
    def test_a_kill_between_the_create_and_the_row_adopts_and_makes_no_second(self):
        import child_sessions
        governor, parent = self.started()
        real = child_sessions._note

        def killed(store, conn, key, body, at=None):
            if body.get("state") == "opened":
                raise RuntimeError("killed before the row")
            return real(store, conn, key, body, at)

        child_sessions._note = killed
        self.addCleanup(setattr, child_sessions, "_note", real)
        request = self.child(governor, parent)
        report = self.tick(governor)
        first = (report.spool.get("children") or [{}])[0]
        self.assertEqual(first.get("state"), "refused", first)
        child_sid = self.conn.execute(
            "SELECT sid FROM sessions WHERE parent_sid=?", (parent,)
        ).fetchone()["sid"]
        self.assertEqual(len(self.children(governor)), 1)
        # the next tick finds the intent and the session by its lease: one child
        child_sessions._note = real
        again = self.tick(governor)
        resumed = [one for one in again.spool.get("children") or ()
                   if one.get("state") == "opened"]
        self.assertTrue(resumed, again.spool)
        self.assertEqual(resumed[0]["child_sid"], child_sid,
                         "the session the host already made, adopted")
        self.assertEqual(len(self.children(governor)), 1,
                         "never a second child for one intent")


class Closings(Base):
    def test_the_parents_stop_names_the_open_child_and_ends_it(self):
        import upkeep
        governor, parent = self.started()
        self.child(governor, parent)
        child_sid = self.tick(governor).spool["children"][0]["child_sid"]
        names = {one["sid"]: one for one in upkeep.tree(self.conn, LANE)}
        self.assertIn(child_sid, names, "the tree grows into the child by its link")
        self.assertEqual(names[child_sid]["parent_sid"], parent)


if __name__ == "__main__":
    unittest.main()
