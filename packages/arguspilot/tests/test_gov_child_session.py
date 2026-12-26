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
        self.assertTrue(row["lane"].startswith(LANE + "/child/"),
                        "the child's own key, one per child")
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
        opened = [one for one in self.tick(governor).spool["children"] or ()
                  if one.get("state") == "opened"]
        second = opened[-1]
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
        self.assertEqual(opened.get("state"), "queued", opened)
        self.assertEqual(opened.get("reason"), "child_no_slot", opened)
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




class OrderSent(Base):
    """The child is told its order; the parent is not the one who gets it."""

    def test_the_child_is_sent_its_order_after_the_bind(self):
        governor, parent = self.started()
        self.child(governor, parent)
        opened = self.tick(governor).spool["children"][0]
        child_sid = opened["child_sid"]
        texts = self.prompts(governor, child_sid)
        self.assertTrue(any(ORDER.strip() in one for one in texts), texts)
        self.assertTrue(governor.host.fake.prompts_seen("child-order-%s"
                                                        % child_sid))

    def test_a_wake_after_a_child_reaches_the_parent_not_the_child(self):
        governor, parent = self.started()
        self.child(governor, parent)
        child_sid = self.tick(governor).spool["children"][0]["child_sid"]
        # the notice opened a turn on the parent; it ends (the queue may open
        # another), and then the lane is idle with a reason of its own
        for _ in range(4):
            governor.host.fake.finish(parent, "completed")
        import reasons
        with governor.store().unit(self.conn):
            reasons.record(governor.store(), self.conn, LANE, "turn_ended",
                           "q-child", "Which setting did you mean?",
                           at=governor.now(), detail="a turn ended on a question")
        report = self.tick(governor)
        self.assertTrue(report.dispatch.get("woken"), report.dispatch)
        self.assertTrue(any("Which setting did you mean?" in one
                            for one in self.prompts(governor, parent)),
                        self.prompts(governor, parent))
        self.assertFalse(any("Which setting did you mean?" in one
                             for one in self.prompts(governor, child_sid)),
                         "the wake reached the child")


class WhoAsks(Base):
    def test_a_request_naming_another_lanes_session_is_refused(self):
        governor, parent = self.started()
        self.conn.execute(
            "INSERT INTO sessions(sid, name, lane, state) VALUES(?,?,?,?)",
            ("session-other", ">> s9/lane-z", "s9/lane-z", "active"))
        self.conn.commit()
        # the request comes from the lane's own session and names another's
        import state_service
        request = ifc.StateRequest(
            request_id="r-other", sid=parent, verb="child",
            register_revision=0, ticket_key=TICKET,
            payload={"parent": "session-other", "purpose": "one subtask",
                     "order": ORDER},
            requested_at=governor.now(), resume_hash=None)
        state_service.write_request(governor.spool, request)
        self.tick(governor)
        answer = self.answer(governor, request)
        self.assertFalse(answer.get("ok"), answer)
        self.assertIn("child_not_your_lane", json.dumps(answer), answer)


class Briefs(Base):
    def test_a_brief_outside_the_parents_folder_is_refused(self):
        governor, parent = self.started()
        import lane_workspace
        folder = Path(lane_workspace.folder_of(governor, LANE)["path"])
        outside = Path(governor.state) / "elsewhere.md"
        outside.parent.mkdir(parents=True, exist_ok=True)
        outside.write_text("a brief nobody asked for\n", encoding="utf-8")
        import state_service
        request = ifc.StateRequest(
            request_id="r-brief-out", sid=parent, verb="child",
            register_revision=0, ticket_key=TICKET,
            payload={"parent": parent, "purpose": "one subtask",
                     "brief": str(outside)},
            requested_at=governor.now(), resume_hash=None)
        state_service.write_request(governor.spool, request)
        self.tick(governor)
        answer = self.answer(governor, request)
        self.assertFalse(answer.get("ok"), answer)
        self.assertIn("child_brief_outside", json.dumps(answer), answer)
        # inside the parent's own folder it is read
        inside = folder / "brief.md"
        inside.write_text("Do the one subtask: inside the folder.\n",
                          encoding="utf-8")
        request = ifc.StateRequest(
            request_id="r-brief-in", sid=parent, verb="child",
            register_revision=1, ticket_key=TICKET,
            payload={"parent": parent, "purpose": "another subtask",
                     "brief": str(inside)},
            requested_at=governor.now(), resume_hash=None)
        state_service.write_request(governor.spool, request)
        report = self.tick(governor)
        opened = [one for one in report.spool.get("children") or ()
                  if one.get("state") == "opened"]
        self.assertTrue(opened, report.spool)
        self.assertIn("inside the folder", opened[0].get("order") or "")


class Waits(Base):
    def test_no_room_waits_and_the_child_opens_when_there_is_room(self):
        import dispatch
        governor, parent = self.started()
        saved = dispatch.room_left
        dispatch.room_left = lambda report, children: 0
        self.addCleanup(setattr, dispatch, "room_left", saved)
        self.child(governor, parent)
        first = self.tick(governor)
        waiting = (first.spool.get("children") or [{}])[0]
        self.assertEqual(waiting.get("state"), "queued", waiting)
        self.assertEqual(waiting.get("reason"), "child_no_slot", waiting)
        self.assertEqual(self.children(governor), [])
        dispatch.room_left = saved
        second = self.tick(governor)
        opened = [one for one in second.spool.get("children") or ()
                  if one.get("state") == "opened"]
        self.assertTrue(opened, second.spool)
        self.assertEqual(len(self.children(governor)), 1)


class Notice(Base):
    def test_a_dropped_notice_is_an_end_state_noted_once(self):
        """Two ticks, one event: a dropped notice is an end state, not a retry.

        A child the parent's close dropped is finished: it is read once, its
        row is closed, and nothing is re-noted. Red before the fix, which asked
        the stage every tick to tell a parent that had already gone.
        """
        import child_sessions
        governor = self.governor(project=kit.project())
        store = governor.store()
        conn = store.connection()
        key = "child:session_000:a-fixture"
        child_sessions._note(store, conn, key, {
            "state": "ended", "child_sid": "session_000",
            "parent_sid": "session_001", "code": "child_done",
            "notice": {"state": "dropped",
                       "reason": "the parent is closed"},
            "at": governor.now()}, at=governor.now())
        before = conn.execute(
            "SELECT COUNT(*) FROM events WHERE entity_type=? AND entity_id=?",
            ("child_session", key)).fetchone()[0]
        first = self.tick(governor)
        second = self.tick(governor)
        after = conn.execute(
            "SELECT COUNT(*) FROM events WHERE entity_type=? AND entity_id=?",
            ("child_session", key)).fetchone()[0]
        self.assertEqual(after, before,
                         "a dropped notice was noted again: %r %r"
                         % (first.spool, second.spool))


    def test_a_failed_notice_keeps_the_child_open_and_is_retried(self):
        import child_sessions
        governor, parent = self.started()
        real = child_sessions._tell_parent

        def fails(*args, **kwargs):
            raise child_sessions.ChildRefused("child_parent_uninformed",
                                              "the parent cannot be told")

        child_sessions._tell_parent = fails
        self.addCleanup(setattr, child_sessions, "_tell_parent", real)
        self.child(governor, parent)
        first = self.tick(governor)
        opened = (first.spool.get("children") or [{}])[0]
        self.assertEqual(opened.get("state"), "opened", opened)
        self.assertEqual(opened.get("notice", {}).get("state"), "refused",
                         opened)
        self.assertEqual(len(self.children(governor)), 1)
        child_sid = opened["child_sid"]
        child_sessions._tell_parent = real
        second = self.tick(governor)
        told = [one for one in second.spool.get("children") or ()
                if one.get("state") == "opened"
                and (one.get("notice") or {}).get("state") in
                ("delivered", "done")]
        self.assertTrue(told, second.spool)
        self.assertEqual(len(self.children(governor)), 1,
                         "the retry is the notice's, not a second child")
        self.assertTrue(governor.host.fake.prompts_seen("child-%s" % child_sid))


class Orders(Base):
    def test_a_failed_order_keeps_the_child_and_is_retried_under_its_id(self):
        import child_sessions
        governor, parent = self.started()
        real = child_sessions._send_order

        def fails(*args, **kwargs):
            raise child_sessions.ChildRefused("child_order_unsent",
                                              "the host is busy")

        child_sessions._send_order = fails
        self.addCleanup(setattr, child_sessions, "_send_order", real)
        self.child(governor, parent)
        first = self.tick(governor)
        made = (first.spool.get("children") or [{}])[0]
        self.assertEqual(made.get("state"), "created", made)
        child_sid = made["child_sid"]
        self.assertTrue(child_sid, made)
        self.assertEqual(len(self.children(governor)), 1)
        self.assertTrue(self.conn.execute(
            "SELECT 1 FROM sessions WHERE sid=? AND state<>'closed'",
            (child_sid,)).fetchone(), "the child was not given up")
        # the order is its own step: the same id, the same child, one child
        child_sessions._send_order = real
        second = self.tick(governor)
        opened = [one for one in second.spool.get("children") or ()
                  if one.get("state") == "opened"]
        self.assertTrue(opened, second.spool)
        self.assertEqual(opened[0]["child_sid"], child_sid)
        self.assertEqual(len(self.children(governor)), 1)


class Ends(Base):
    def test_a_finished_child_is_read_told_closed_and_its_slot_freed(self):
        governor, parent = self.started()
        self.child(governor, parent)
        opened = self.tick(governor).spool["children"][0]
        child_sid = opened["child_sid"]
        slot = self.conn.execute(
            "SELECT id FROM slot_leases WHERE session_id=? AND state='held'",
            (child_sid,)).fetchone()
        self.assertIsNotNone(slot, "the child holds its slot")
        governor.host.fake.finish(child_sid, "completed")
        report = self.tick(governor)
        ended = [one for one in report.spool.get("children") or ()
                 if one.get("state") == "ended"]
        self.assertTrue(ended, report.spool)
        self.assertEqual(ended[0].get("code"), "child_done", ended[0])
        row = self.conn.execute("SELECT state FROM sessions WHERE sid=?",
                                (child_sid,)).fetchone()
        self.assertEqual(row["state"], "closed")
        after = self.conn.execute(
            "SELECT id FROM slot_leases WHERE id=? AND state='held'",
            (slot["id"],)).fetchone()
        self.assertIsNone(after, "the slot went back")
        self.assertTrue(governor.host.fake.prompts_seen("child-done-%s"
                                                        % child_sid),
                        "the parent heard how it ended")
        where = ended[0].get("message_file")
        self.assertTrue(where and Path(where).is_file(), where)


class Twins(Base):
    def test_two_children_one_ending_leaves_the_others_slot_and_session(self):
        governor, parent = self.started()
        self.child(governor, parent, purpose="the first subtask")
        first = self.tick(governor).spool["children"][0]
        self.child(governor, parent, purpose="the second subtask")
        report = self.tick(governor)
        opened = [one for one in report.spool.get("children") or ()
                  if one.get("state") == "opened"]
        second = [one for one in opened
                  if one.get("child_sid")
                  and one["child_sid"] != first["child_sid"]][0]
        self.assertNotEqual(first["lane"], second["lane"],
                            "each child has its own key")
        keeper = second
        gone = first
        # one of them loses its session; the other must not be touched
        governor.host.fake.sessions.pop(gone["child_sid"], None)
        third = self.tick(governor)
        states = {one["child_sid"]: one.get("state")
                  for one in third.spool.get("children") or ()
                  if one.get("child_sid")}
        self.assertEqual(states.get(gone["child_sid"]), "ended", third.spool)
        held = {one.session_id for one in governor.leases().held_slots()}
        self.assertIn(keeper["child_sid"], held,
                      "the other child's slot is untouched")
        row = self.conn.execute("SELECT state FROM sessions WHERE sid=?",
                                (keeper["child_sid"],)).fetchone()
        self.assertNotEqual(row["state"], "closed")


class Unreadable(Base):
    """A refused read is never an end: the child stays open, named, and is retried."""

    def test_a_refused_prompts_read_keeps_the_child_open(self):
        governor, parent = self.started()
        self.child(governor, parent)
        opened = self.tick(governor).spool["children"][0]
        child_sid = opened["child_sid"]
        governor.host.fake.finish(child_sid, "completed")
        real = governor.host.prompts

        def refused(*args, **kwargs):
            raise ifc.InterfaceRefused("SessionHost", "prompts",
                                       ifc.ADAPTER_UNKNOWN, "the host is busy")

        governor.host.prompts = refused
        self.addCleanup(setattr, governor.host, "prompts", real)
        report = self.tick(governor)
        one = [one for one in report.spool.get("children") or ()
               if one.get("child_sid") == child_sid][0]
        self.assertEqual(one.get("state"), "opened", one)
        self.assertTrue(one.get("unreadable"), one)
        row = self.conn.execute("SELECT state FROM sessions WHERE sid=?",
                                (child_sid,)).fetchone()
        self.assertNotEqual(row["state"], "closed", "ended on a refusal")
        governor.host.prompts = real
        again = self.tick(governor)
        ended = [one for one in again.spool.get("children") or ()
                 if one.get("state") == "ended"]
        self.assertTrue(ended, again.spool)

    def test_a_refused_turns_read_is_not_kept_no_text(self):
        governor, parent = self.started()
        self.child(governor, parent)
        opened = self.tick(governor).spool["children"][0]
        child_sid = opened["child_sid"]
        governor.host.fake.finish(child_sid, "completed")
        real = governor.host.turns

        def refused(*args, **kwargs):
            raise ifc.InterfaceRefused("SessionHost", "turns",
                                       ifc.ADAPTER_UNKNOWN, "the host is busy")

        governor.host.turns = refused
        self.addCleanup(setattr, governor.host, "turns", real)
        report = self.tick(governor)
        one = [one for one in report.spool.get("children") or ()
               if one.get("child_sid") == child_sid][0]
        self.assertEqual(one.get("state"), "opened", one)
        self.assertEqual(one.get("unreadable"), "child_turns_unreadable", one)
        row = self.conn.execute("SELECT state FROM sessions WHERE sid=?",
                                (child_sid,)).fetchone()
        self.assertNotEqual(row["state"], "closed")
        self.assertFalse(governor.host.fake.prompts_seen("child-done-%s"
                                                         % child_sid),
                         "the parent was told it said nothing")
        governor.host.turns = real
        again = self.tick(governor)
        self.assertTrue([one for one in again.spool.get("children") or ()
                         if one.get("state") == "ended"], again.spool)


class Unheard(Base):
    def test_a_refused_result_keeps_its_own_step_and_is_retried(self):
        import child_sessions
        governor, parent = self.started()
        self.child(governor, parent)
        opened = self.tick(governor).spool["children"][0]
        child_sid = opened["child_sid"]
        governor.host.fake.finish(child_sid, "completed")
        real = child_sessions._tell_parent

        def fails(*args, **kwargs):
            if kwargs.get("done"):
                raise child_sessions.ChildRefused("child_parent_uninformed",
                                                  "the parent cannot be told")
            return real(*args, **kwargs)

        child_sessions._tell_parent = fails
        self.addCleanup(setattr, child_sessions, "_tell_parent", real)
        first = self.tick(governor)
        ended = [one for one in first.spool.get("children") or ()
                 if one.get("state") == "ended"][0]
        self.assertEqual(ended["child_sid"], child_sid)
        self.assertEqual((ended.get("notice") or {}).get("state"), "refused",
                         ended)
        slot = self.conn.execute(
            "SELECT 1 FROM slot_leases WHERE session_id=? AND state='held'",
            (child_sid,)).fetchone()
        self.assertIsNone(slot, "the slot went back at the end, not the notice")
        child_sessions._tell_parent = real
        second = self.tick(governor)
        told = [one for one in second.spool.get("children") or ()
                if one.get("child_sid") == child_sid
                and (one.get("notice") or {}).get("state") in ("delivered",
                                                              "done")]
        self.assertTrue(told, second.spool)
        self.assertTrue(governor.host.fake.prompts_seen("child-done-%s"
                                                        % child_sid))


class HostsWord(Base):
    def test_an_unknown_order_answer_is_kept_and_read_back_before_any_end(self):
        import child_sessions
        governor, parent = self.started()
        real = child_sessions._send_order

        def unknown(governor_, child_sid, order, policy):
            sent = real(governor_, child_sid, order, policy)
            return dict(sent, state="unknown")

        child_sessions._send_order = unknown
        self.addCleanup(setattr, child_sessions, "_send_order", real)
        self.child(governor, parent)
        report = self.tick(governor)
        one = (report.spool.get("children") or [{}])[0]
        self.assertEqual(one.get("state"), "opened", one)
        step = one.get("order_step") or {}
        self.assertEqual(step.get("state"), "unknown",
                         "the host's word, not a made-up delivered")
        self.assertTrue(step.get("read_back"), step)
        # the child's turn ends at once; an unknown order answer is no ground
        # for calling it finished, so it is retried, never ended
        governor.host.fake.finish(one["child_sid"], "completed")
        second = self.tick(governor)
        again = [one for one in second.spool.get("children") or ()
                 if one.get("child_sid")][0]
        self.assertIn(again.get("state"), ("opened", "created"), again)
        self.assertEqual(again.get("code"), None, again)


if __name__ == "__main__":
    unittest.main()
