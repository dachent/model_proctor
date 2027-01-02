#!/usr/bin/env python3
"""GOV-4 r1: the stop is the one that ended *this* turn, and a hold owes it back.

The outside read (X-15) found four defects in r0's repair, and the lead's answer
is the rule this file states:

1. **Identity, not order, for turns.** The stop's own row records which turns
   and prompts of its sessions were active when its **first pass began** (read
   before the abort and the cancel). Exactly these turns are the ones the stop
   ended. A later interruption of the same session — the owner's cancel in the
   host's window, a restart — is an ordinary turn and is answered as at
   `69e86d1f`.
2. **No effect of such a turn sends a prompt** — not the go-on, not the
   question's resume, not the dependency resume.
3. **Two kinds of stop.** An operator's cancel settles what was pending for the
   lane before it. A stop that comes from a **hold** settles nothing: the lane
   sends nothing while the hold stands, and when the owner releases it the lane
   goes on with what it was given, once — the first prompt it never sent, or,
   when its turn was cut off, one go-on for that turn.
4. **The stop covers the whole tree it named**: a child's own pending reason is
   settled the same way as the parent's.

Every node drives the real `Governor.tick()`.

Run: python -m unittest test_gov_stop_settles_r1 -v
"""
import json
import sys
import time
import unittest
from pathlib import Path

_HERE = Path(__file__).resolve().parent
if str(_HERE) not in sys.path:
    sys.path.insert(0, str(_HERE))

import gov_kit  # noqa: E402
from gov_kit import GovCase  # noqa: E402

import interfaces as ifc  # noqa: E402
import reasons  # noqa: E402
import test_gov_stop_settles as r0  # noqa: E402

LANE = r0.LANE
OTHER = r0.OTHER
SID = r0.SID
OTHER_SID = r0.OTHER_SID
TICKET = gov_kit.adapter_doubles.TICKET
QUESTION = "Which setting did you mean?"
CHILD = "session_child"
CHILD_LANE = "s7a/child"


class Base(r0.Base):
    """r0's fixture, plus the owner's line, a hold, and a child session."""

    def lane_idle(self, governor, lane=LANE, sid=SID):
        """r0's idle lane, its folder placed: a first prompt is the lane's order."""
        import lane_workspace
        sid = super().lane_idle(governor, lane=lane, sid=sid)
        answer = lane_workspace.folder_of(governor, lane)
        Path(str(answer.get("path"))).mkdir(parents=True, exist_ok=True)
        return sid

    def owner_line(self, governor, ticket=TICKET, ruling="r-1", directive="d-1"):
        """The owner's directive, with the ledger event it came to be in."""
        import hashlib
        import ledger as ledger_module
        stamp = governor.now()
        self.conn.execute(
            "INSERT INTO rulings(id, kind, text, text_hash, source_id, "
            "author_kind, verbatim, created_at) VALUES(?, 'directive', "
            "'go', ?, 'src-1', 'owner', 1, ?)",
            (ruling, hashlib.sha256(b"go").hexdigest(), stamp))
        self.conn.execute(
            "INSERT INTO directives(id, ruling_id, ticket_key, text, "
            "created_at, written_back_at, written_back_comment_id) "
            "VALUES(?, ?, ?, 'go', ?, ?, 'jira:comment:1')",
            (directive, ruling, ticket, stamp, stamp))
        self.conn.commit()
        ledger_module.Ledger(conn=self.conn).append(self.conn, ifc.Event(
            event_id="directive:%s:create:1" % directive, kind="ruling",
            entity_type="directive", entity_id=directive, at=stamp,
            ticket_key=ticket, payload={"source": "jira:comment:1"}), 0)
        return "directive:%s" % directive

    def hold_on_stop(self, governor):
        """The owner's hold on the action `stop`: the lanes it covers stop."""
        import grant_register
        register = grant_register.AuthorityRegister(
            governor.store(), clock=lambda: "2026-12-24T10:00:00")
        hold = register.place_hold(
            "stop", "nothing runs", "github:comment:1",
            (ifc.HoldPredicate("ticket_status", ticket_key="PROJ-1",
                               ticket_state="DONE"),))
        return register, hold

    @staticmethod
    def release(register, hold):
        """The owner lets the hold go: its release predicate is met."""
        register.release_hold(hold.hold_id, "the owner says go",
                              "github:comment:2")

    def child_session(self, governor, parent=SID, sid=CHILD, lane=CHILD_LANE,
                      turn=True, prefix="c"):
        """A child session of `parent`, in a lane of its own (never a target).

        Its lane is a lane the tick answers for through its own lease and slot
        (`gov/lane_view.py::_lanes`): a child row alone is not one.
        """
        governor.host.fake.add(sid, ">> " + lane, metadata={"bvh_lane": lane})
        lease = governor.leases().acquire(
            "session", lane + "/child/one", "governor/" + lane,
            (ifc.ProcessIdentity.current(),), 3600)
        governor.leases().acquire_slot(lane, sid, None, 3600, lease.lease_id)
        self.conn.execute(
            "INSERT INTO sessions(sid, parent_sid, name, state, lane, lease_id) "
            "VALUES(?, ?, ?, 'active', ?, ?)",
            (sid, parent, ">> " + lane, lane, lease.lease_id))
        self.conn.commit()
        if turn:
            answer = governor.host.prompt(sid, "the child's work",
                                          "%s-1" % prefix)
            self.assertEqual(getattr(answer, "state", None), "done",
                             "the child's turn did not start: %s" % (answer,))
        return sid

    def ticks_until_stop_row(self, governor, seconds=60.0):
        """Tick until the newest stop row is closed or given up; every report.

        A **hold's** episode is advanced by `gov/upkeep.py::stop_held`, in the
        hold stage rather than the stop stage, so its progress is read from the
        row the episode writes, never from `report.stops`.
        """
        deadline = time.monotonic() + seconds
        reports = []
        while True:
            reports.append(self.tick(governor))
            state = str(self.stop_row().get("state") or "")
            if state in ("closed", "given_up"):
                return reports
            left = deadline - time.monotonic()
            if left <= 0:
                return reports
            time.sleep(min(2.0, left))

    def reason_state(self, reason_id):
        body = {}
        for row in self.conn.execute(
                "SELECT payload FROM events WHERE entity_type='wake_reason' "
                "ORDER BY seq").fetchall():
            one = json.loads(row["payload"] or "{}")
            if one.get("reason_id") == reason_id:
                body = one
        return body

    def told(self, governor, sid):
        """What the host holds as the session's running turn's own text."""
        session = governor.host.fake.sessions.get(sid) or {}
        turn = session.get("turn") or {}
        items = turn.get("items") or []
        return " ".join(str((one or {}).get("text") or "") for one in items)

    def started_lane(self, governor):
        """The lane started through the shipped dispatch: its session, its order."""
        import lane_order
        report = self.tick(governor)           # starts the lane (the plan is seeded)
        self.assertTrue(governor.host.fake.sessions,
                        "the fixture's lane did not start: %s"
                        % (report.dispatch,))
        sid = next(iter(governor.host.fake.sessions))
        return sid, lane_order.stored(governor.config, TICKET)


class Question(Base):
    """Defect 1a: a stopped turn that ended on a question is not resumed."""

    def test_a_stopped_question_is_not_resumed(self):
        governor = self.governor()
        sid = self.lane_with_a_queue(governor, text=QUESTION)
        arrived = len(governor.host.fake.requests)
        self.cancel(governor)
        self.ticks_until_closed(governor)
        self.assertEqual(self.stop_row().get("state"), "closed",
                         "the stop did not close: %s" % (self.stop_row(),))
        for _ in range(2):
            self.tick(governor)
        after = self.prompts(governor, sid, arrived)
        self.assertEqual(after, [],
                         "the governor resumed a question its own stop ended: %s"
                         % ([one.get("path") for one in after],))


class Dependency(Base):
    """Defect 1b: a stopped turn with a child still open is not resumed."""

    def test_a_stopped_turn_with_an_open_child_is_not_resumed(self):
        governor = self.governor()
        sid = self.lane_with_a_queue(governor)
        self.child_session(governor, parent=sid)
        arrived = len(governor.host.fake.requests)
        self.cancel(governor)
        self.ticks_until_closed(governor)
        self.assertEqual(self.stop_row().get("state"), "closed",
                         "the stop did not close: %s" % (self.stop_row(),))
        self.assertEqual(self.stop_row().get("sessions_named"),
                         [sid, CHILD], self.stop_row())
        for _ in range(2):
            self.tick(governor)
        after = self.prompts(governor, sid, arrived)
        self.assertEqual(after, [],
                         "the governor resumed a dependency its own stop ended: "
                         "%s" % ([one.get("path") for one in after],))


class Later(Base):
    """Defect 2: an old stop cannot claim a later interruption."""

    def later_turn(self, governor, sid):
        """The owner's own cancel in the host's window, after the stop closed."""
        governor.host.prompt(sid, "the owner's own work", "q-1")
        governor.host.fake.finish(sid, "interrupted")

    def woken(self, governor, sid, arrived):
        report = self.tick(governor)
        sent = [one for one in ((report.turns or {}).get("woken") or {})
                .get("sent") or ()]
        after = self.prompts(governor, sid, arrived)
        return sent, after, report

    def test_a_later_interruption_is_an_ordinary_turn(self):
        """The stop closed while idle: a turn the owner ends later goes on."""
        governor = self.governor()
        sid = self.lane_idle(governor)
        self.cancel(governor)
        self.ticks_until_closed(governor)
        self.assertEqual(self.stop_row().get("state"), "closed",
                         "the stop did not close: %s" % (self.stop_row(),))
        self.later_turn(governor, sid)
        arrived = len(governor.host.fake.requests)
        sent, after, report = self.woken(governor, sid, arrived)
        self.assertEqual(len(sent), 1,
                         "an ordinary interruption was not told to go on: %s"
                         % (report.turns,))
        self.assertEqual(len(after), 1,
                         "the lane was not prompted for its own interrupted "
                         "turn: %s" % ([one.get("path") for one in after],))
        self.assertEqual(self.stop_row().get("active"), [],
                         "a stop of an idle lane named work: %s"
                         % (self.stop_row(),))

    def test_a_later_interruption_is_ordinary_after_a_restart(self):
        """The same, read by a fresh governor on the same store and host."""
        governor = self.governor()
        sid = self.lane_idle(governor)
        self.cancel(governor)
        self.ticks_until_closed(governor)
        self.assertEqual(self.stop_row().get("state"), "closed",
                         "the stop did not close: %s" % (self.stop_row(),))
        sessions = governor.host.fake.sessions
        try:
            governor.close()
        except Exception:                      # noqa: BLE001 - already closed
            pass
        fresh = self.governor()
        fresh.host.fake.sessions.update(sessions)
        self.later_turn(fresh, sid)
        arrived = len(fresh.host.fake.requests)
        sent, after, report = self.woken(fresh, sid, arrived)
        self.assertEqual(len(sent), 1,
                         "after a restart an ordinary interruption was not "
                         "told to go on: %s" % (report.turns,))
        self.assertEqual(len(after), 1,
                         "after a restart the lane was not prompted for its "
                         "own interrupted turn: %s"
                         % ([one.get("path") for one in after],))


class Hold(Base):
    """Defect 3: a hold's stop owes the lane its work back, once."""

    def test_the_one_go_on_is_sent_when_the_hold_is_released(self):
        """The turn the hold's stop cut off is owed one go-on, not dropped."""
        governor = self.governor()
        sid = self.lane_with_a_queue(governor)
        register, hold = self.hold_on_stop(governor)
        arrived = len(governor.host.fake.requests)
        self.ticks_until_stop_row(governor)
        row = self.stop_row()
        self.assertEqual(row.get("state"), "closed",
                         "the hold's stop did not close: %s" % (row,))
        self.assertEqual(str(row.get("episode")), "hold:%s" % hold.hold_id, row)
        for _ in range(2):
            self.tick(governor)
        self.assertEqual(self.prompts(governor, sid, arrived), [],
                         "the lane was prompted while the hold stood")
        self.release(register, hold)
        self.tick(governor)
        after = self.prompts(governor, sid, arrived)
        self.assertEqual(len(after), 1,
                         "the released hold left the lane idle: %s"
                         % ([one.get("path") for one in after],))
        owed = [one for one in (row.get("active") or ())
                if one.get("sid") == sid]
        self.assertEqual(len(owed), 1,
                         "the hold's stop did not name the turn it cut: %s"
                         % (row,))
        cut = (governor.host.fake.sessions[sid].get("turns") or [{}])[-1]
        reason_id = "turn:%s:%s" % (sid, cut.get("turn_id"))
        self.assertEqual(self.reason_state(reason_id).get("state"),
                         reasons.USED,
                         "the owed go-on was not the turn's own: %s"
                         % (self.reason_state(reason_id),))

    def test_the_first_prompt_it_never_sent_is_sent_on_release(self):
        """A lane stopped before its first prompt gets it, once, on release."""
        import dispatch as dispatch_module
        governor = self.governor()
        # the start's own send does not land (`submitted: false`): the lane is
        # owed its first prompt and was never told why it exists (X-15's
        # defect 3, the reader's "only the first host send answering not_done")
        governor.host.fake.prompt_not_landed = True
        self.tick(governor)
        sid = next(iter(governor.host.fake.sessions))
        self.assertFalse(dispatch_module.prompted(self.conn, LANE, sid),
                         "the fixture's first prompt landed after all")
        register, hold = self.hold_on_stop(governor)
        arrived = len(governor.host.fake.requests)
        self.ticks_until_stop_row(governor)
        self.assertEqual(self.stop_row().get("state"), "closed",
                         "the hold's stop did not close: %s"
                         % (self.stop_row(),))
        for _ in range(2):
            self.tick(governor)
        self.assertEqual(self.prompts(governor, sid, arrived), [],
                         "the first prompt was sent while the hold stood")
        self.assertEqual(self.reason_state("first:%s" % sid).get("state"),
                         reasons.PENDING,
                         "the undelivered first prompt was settled by a hold's "
                         "stop: %s" % (self.reason_state("first:%s" % sid),))
        self.release(register, hold)
        self.tick(governor)
        after = self.prompts(governor, sid, arrived)
        self.assertEqual(len(after), 1,
                         "the released hold did not deliver the first prompt: "
                         "%s" % ([one.get("path") for one in after],))
        self.assertIn(dispatch_module.first_prompt_id(sid),
                      str(after[0].get("path")),
                      "the prompt delivered on release is not the lane's first: "
                      "%s" % (after[0].get("path"),))


class Child(Base):
    """Defect 4: the stop settles the pending reasons of the tree it named."""

    def test_a_stopped_child_s_pending_reason_is_settled(self):
        governor = self.governor()
        sid = self.lane_with_a_queue(governor)
        child = self.child_session(governor, parent=sid, turn=False)
        governor.host.prompt(child, "the child's own work", "c-1")
        governor.host.fake.finish(child, "completed")
        self.tick(governor)                    # the child's own go-on is recorded
        pending = [one for one in reasons.pending(self.conn, CHILD_LANE)]
        self.assertEqual(len(pending), 1,
                         "the fixture has no pending child reason: %s"
                         % (pending,))
        reason_id = pending[0]["reason_id"]
        arrived = len(governor.host.fake.requests)
        self.cancel(governor)
        self.ticks_until_closed(governor)
        self.assertIn(child, self.stop_row().get("sessions_named") or [],
                      "the stop did not name the child: %s"
                      % (self.stop_row(),))
        for _ in range(2):
            self.tick(governor)
        self.assertEqual(self.reason_state(reason_id).get("state"),
                         reasons.DROPPED,
                         "the stopped child's pending reason survived: %s"
                         % (self.reason_state(reason_id),))
        self.assertEqual(self.prompts(governor, child, arrived), [],
                         "the stopped child was prompted")


class Line(Base):
    """(extra) a cancel, then the owner's line: one wake, and it names the order."""

    def test_the_owner_s_line_after_a_cancel_wakes_once_and_names_the_order(self):
        governor = self.governor()
        sid, order = self.started_lane(governor)
        self.assertIsNotNone(order, "the started lane has no stored order")
        self.cancel(governor)
        self.ticks_until_closed(governor)
        self.assertEqual(self.stop_row().get("state"), "closed",
                         "the stop did not close: %s" % (self.stop_row(),))
        reason_id = self.owner_line(governor)
        arrived = len(governor.host.fake.requests)
        first = self.tick(governor)
        woken = [one for one in (first.dispatch or {}).get("woken") or ()
                 if one.get("reason_id") == reason_id]
        self.assertEqual(len(woken), 1,
                         "the owner's line after the cancel woke nothing: %s"
                         % (first.dispatch,))
        self.tick(governor)
        after = self.prompts(governor, sid, arrived)
        self.assertEqual(len(after), 1,
                         "the owner's line woke the lane %d times" % len(after))
        told = self.told(governor, sid)
        self.assertIn("Your order is", told,
                      "the wake does not refer to the order: %r" % (told[:200],))
        self.assertIn(order["digest"], told,
                      "the wake does not carry the order's digest: %r"
                      % (told[:200],))


if __name__ == "__main__":
    unittest.main()
