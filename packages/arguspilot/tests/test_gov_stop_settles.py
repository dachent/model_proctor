#!/usr/bin/env python3
"""GOV-4: a stop of a lane settles what it ended, and only what it ended.

An operator's `cancel` stops a lane. The stop's `cancel` ends the lane
session's turn, and then — in the SAME tick — the sweep of ended turns reads
the turn the stop has just ended, records "the turn ended; the governor tells it
to go on" (`gov/turns.py`) and `gov/dispatch.py` prompts the session again. The
governor undoes its own stop.

The rule this file states (the lead's decision on GAP-1): **a stop leaves 0
tasks**. A turn that a stop of this lane ended — abort or cancel, any pass,
closed or given up — is never a reason to go on, and a reason for the lane that
was recorded BEFORE the stop and not yet sent is settled by the stop, never sent
after it. Anything recorded AFTER the stop — the owner's line, new work — wakes
the lane exactly as it did before.

Every node drives the real `Governor.tick()`; the host is the doubled one
(`tests/fake_host.py`), whose cancel ends the turn with outcome `interrupted`
exactly as host 2.11.0's does.

Run: python -m unittest test_gov_stop_settles -v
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
import state_service  # noqa: E402
import turns  # noqa: E402
import upkeep  # noqa: E402

LANE = "s7a/lane-a"
OTHER = "s7a/lane-b"
SID = "session_stop"
OTHER_SID = "session_other"


class Base(GovCase):
    """One lane with a session, its lease and its slot; a queue on request."""

    def lane_with_a_queue(self, governor, lane=LANE, sid=SID, queued=True,
                          prefix="p", text="the work of the lane"):
        """One live session for the lane, a running turn and a queued prompt.

        `prefix` names the fixture's prompt ids: a prompt id is the **host's**,
        not one session's, so two lanes' fixtures must not share one.
        `text` is the work the running turn was given: its last line decides
        whether the turn ends on a question (GOV-2).
        """
        governor.host.fake.add(sid, ">> " + lane, metadata={"bvh_lane": lane})
        lease = governor.leases().acquire(
            "session", lane + "/stop", "governor/" + lane,
            (ifc.ProcessIdentity.current(),), 3600)
        governor.leases().acquire_slot(lane, sid, None, 3600, lease.lease_id)
        self.conn.execute(
            "INSERT INTO sessions(sid, name, state, lane, lease_id) "
            "VALUES(?, ?, 'active', ?, ?)", (sid, ">> " + lane, lane,
                                             lease.lease_id))
        self.conn.commit()
        # host 2.10.1's own behaviour: a cancel starts the next queued prompt
        governor.host.fake.drop_queue_on_cancel = False
        answer = governor.host.prompt(sid, text, "%s-1" % prefix)
        self.assertEqual(getattr(answer, "state", None), "done",
                         "the fixture's turn did not start: %s" % (answer,))
        if queued:
            governor.host.prompt(sid, "the queued one", "%s-2" % prefix)
        return sid

    def lane_idle(self, governor, lane=LANE, sid=SID):
        """One live session for the lane with nothing running and no queue."""
        governor.host.fake.add(sid, ">> " + lane, metadata={"bvh_lane": lane})
        lease = governor.leases().acquire(
            "session", lane + "/stop", "governor/" + lane,
            (ifc.ProcessIdentity.current(),), 3600)
        governor.leases().acquire_slot(lane, sid, None, 3600, lease.lease_id)
        self.conn.execute(
            "INSERT INTO sessions(sid, name, state, lane, lease_id) "
            "VALUES(?, ?, 'active', ?, ?)", (sid, ">> " + lane, lane,
                                             lease.lease_id))
        self.conn.commit()
        return sid

    def ticks_until_closed(self, governor, seconds=60.0):
        """Tick until the stop leaves nothing open; every report, in order."""
        deadline = time.monotonic() + seconds
        reports = []
        while True:
            report = self.tick(governor)
            reports.append(report)
            if not (report.stops or {}).get("still_open"):
                return reports
            left = deadline - time.monotonic()
            if left <= 0:
                return reports
            time.sleep(min(2.0, left))

    def until_closed(self, governor, seconds=60.0):
        """The stop steps of every tick until it leaves nothing open."""
        return [one.stops for one in self.ticks_until_closed(governor, seconds)]

    def until_given_up(self, governor, seconds=60.0):
        """Tick until the stop gives up; bounded by time."""
        deadline = time.monotonic() + seconds
        while True:
            report = self.tick(governor)
            if (report.stops or {}).get("given_up"):
                return report
            left = deadline - time.monotonic()
            if left <= 0:
                return report
            time.sleep(min(2.0, left))

    def cancel(self, governor, lane=LANE, request_id="stop-1"):
        request = ifc.StateRequest(
            request_id=request_id, sid="ops", verb="cancel",
            register_revision=0, payload={"scope": lane})
        state_service.write_request(Path(governor.spool), request)
        return request

    def stop_row(self):
        """The newest stop row's payload, as data."""
        row = self.conn.execute(
            "SELECT payload FROM events WHERE entity_type='stop' "
            "ORDER BY seq DESC LIMIT 1").fetchone()
        return json.loads(row["payload"]) if row is not None else {}

    def prompts(self, governor, sid, arrived=0):
        """Every prompt the host was asked for this session, after `arrived`."""
        return [one for one in governor.host.fake.requests[arrived:]
                if one.get("route") == "prompt" and sid in str(one.get("path"))]

    def waiting_reason(self, governor, lane=LANE, sid=SID, turn_id="turn_000"):
        """A reason recorded and not yet sent: the lane's owed wake for a turn."""
        store = governor.store()
        conn = store.connection()
        return reasons.record(store, conn, lane, "turn_ended",
                              "turn:%s:%s" % (sid, turn_id), turns.GO_ON,
                              at=governor.now(),
                              detail="the turn ended; the governor tells it to "
                                     "go on")

    def reason_state(self, reason_id):
        """The newest row of one reason, as data."""
        body = None
        for row in self.conn.execute(
                "SELECT payload FROM events WHERE entity_type='wake_reason' "
                "ORDER BY seq").fetchall():
            one = json.loads(row["payload"] or "{}")
            if one.get("reason_id") == reason_id:
                body = one
        return body or {}

    def owner_line(self, governor, ticket=gov_kit.adapter_doubles.TICKET,
                   ruling="r-1", directive="d-1"):
        """The owner's directive for the ticket, as the register holds it.

        The rows are the register's own (`rulings`, `directives`, the directive
        written back) and the directive's **ledger event** is written with them,
        so its age is the row it came to be in (`gov/reasons.py::_input_seq`) and
        not a fallback (X-15's hardening): `gov/reasons.py::_new_input` records
        it as `directive:<id>`.
        """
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


class Closed(Base):
    """A closed stop ends the lane, and the governor does not reopen it."""

    def test_a_closed_stop_is_not_undone_by_the_same_tick_s_sweep(self):
        """Red before: the sweep reads the turn the stop ended and prompts."""
        governor = self.governor()
        sid = self.lane_with_a_queue(governor)
        arrived = len(governor.host.fake.requests)
        self.cancel(governor)
        self.until_closed(governor)
        row = self.stop_row()
        self.assertEqual(row.get("state"), "closed",
                         "the stop did not close: %s" % (row,))
        self.assertEqual(row.get("sessions_named"), [sid], row)
        for _ in range(3):
            self.tick(governor)
        after = self.prompts(governor, sid, arrived)
        self.assertEqual(
            after, [],
            "the governor prompted the session after its stop closed: %s"
            % ([one.get("path") for one in after],))
        # the turn the stop ended is settled on the ledger, named, not dropped
        # silently: the lane's reasons are all settled, none pending
        self.assertEqual(reasons.pending(self.conn, LANE), [],
                         "a reason of the stopped lane still waits: %s"
                         % (reasons.pending(self.conn, LANE),))


class GivenUp(Base):
    """A stop that gave up is the same end: not undone either."""

    def test_a_given_up_stop_is_not_undone_by_the_turn_it_ended(self):
        """Red before: the given-up stop's own turn reads as news."""
        governor = self.governor()
        sid = self.lane_with_a_queue(governor)
        # a host that answers the cancel and does not honour it: the read-back
        # cannot prove the session quiet, and the stop gives up
        governor.host.fake.ignore_cancel = True
        arrived = len(governor.host.fake.requests)
        self.cancel(governor)
        self.until_given_up(governor)
        row = self.stop_row()
        self.assertEqual(row.get("state"), "given_up",
                         "the stop did not give up: %s" % (row,))
        self.assertEqual(row.get("sessions_named"), [sid], row)
        # the host gets to the cancel after all: the turn ends, interrupted
        governor.host.fake.finish(sid, "interrupted")
        for _ in range(3):
            self.tick(governor)
        after = self.prompts(governor, sid, arrived)
        self.assertEqual(
            after, [],
            "the governor prompted the session after its stop gave up: %s"
            % ([one.get("path") for one in after],))


class Waiting(Base):
    """A reason recorded before the stop is settled by it, not sent after it."""

    def test_a_reason_waiting_before_the_stop_is_settled_not_sent(self):
        """Red before: the owed wake of the earlier turn lands after the stop."""
        governor = self.governor()
        sid = self.lane_idle(governor)
        reason = self.waiting_reason(governor, sid=sid)
        self.assertEqual(self.reason_state(reason["reason_id"]).get("state"),
                         reasons.PENDING, "the fixture's reason is not pending")
        arrived = len(governor.host.fake.requests)
        self.cancel(governor)
        self.until_closed(governor)
        self.assertEqual(self.stop_row().get("state"), "closed",
                         "the stop did not close: %s" % (self.stop_row(),))
        for _ in range(2):
            self.tick(governor)
        after = self.prompts(governor, sid, arrived)
        self.assertEqual(
            after, [],
            "a reason recorded before the stop was sent after it: %s"
            % ([one.get("path") for one in after],))
        state = self.reason_state(reason["reason_id"])
        self.assertEqual(state.get("state"), reasons.DROPPED,
                         "the stop did not settle the waiting reason: %s"
                         % (state,))


class After(Base):
    """What is recorded after the stop still wakes the lane: today's way."""

    def test_the_owner_s_line_after_the_stop_wakes_the_lane_once(self):
        """Red before only if the repair settles more than the stop's own work."""
        governor = self.governor()
        sid = self.lane_with_a_queue(governor)
        self.cancel(governor)
        self.until_closed(governor)
        self.assertEqual(self.stop_row().get("state"), "closed",
                         "the stop did not close: %s" % (self.stop_row(),))
        self.tick(governor)                    # the lane is quiet after the stop
        reason_id = self.owner_line(governor)
        arrived = len(governor.host.fake.requests)
        first = self.tick(governor)
        woken = [one for one in (first.dispatch or {}).get("woken") or ()
                 if one.get("reason_id") == reason_id]
        self.assertEqual(len(woken), 1,
                         "the owner's line after the stop woke nothing: %s"
                         % (first.dispatch,))
        second = self.tick(governor)
        after = self.prompts(governor, sid, arrived)
        self.assertEqual(len(after), 1,
                         "the owner's line woke the lane %d times: %s"
                         % (len(after), [(second.dispatch or {}).get("woken")],))

    def test_a_turn_that_ended_by_itself_is_still_told_to_go_on(self):
        """A lane no stop touched wakes as today: the go-on is not withdrawn."""
        governor = self.governor()
        sid = self.lane_with_a_queue(governor, queued=False)
        governor.host.fake.finish(sid, "completed")
        arrived = len(governor.host.fake.requests)
        report = self.tick(governor)
        sent = [one for one in ((report.turns or {}).get("woken") or {})
                .get("sent") or ()]
        self.assertEqual([one.get("reason_id") for one in sent],
                         ["turn:%s:turn_001" % (sid,)],
                         "a turn that ended by itself was not told to go on: %s"
                         % (report.turns,))
        after = self.prompts(governor, sid, arrived)
        self.assertEqual(len(after), 1,
                         "the go-on was not sent: %s"
                         % ([one.get("path") for one in after],))

    def test_another_lane_is_untouched_by_a_stop(self):
        """Lane B's own ended turn still goes on while lane A is stopped."""
        governor = self.governor()
        self.lane_with_a_queue(governor)
        self.lane_with_a_queue(governor, lane=OTHER, sid=OTHER_SID,
                               queued=False, prefix="q")
        governor.host.fake.finish(OTHER_SID, "completed")
        self.cancel(governor)
        reports = self.ticks_until_closed(governor)
        self.assertFalse((reports[-1].stops or {}).get("still_open"),
                         "the stop did not finish: %s" % (reports[-1].stops,))
        settled = [one for one in
                   ((self.stop_row().get("sessions_named")) or ())]
        self.assertEqual(settled, [SID],
                         "the stop of lane A named another lane's session: %s"
                         % (settled,))
        # lane B's turn ended by itself: the sweep still sends its go-on
        found = []
        for report in reports:
            found.extend(((report.turns or {}).get("woken") or {})
                         .get("sent") or ())
        for _ in range(2):
            body = self.tick(governor)
            found.extend((body.turns or {}).get("woken", {}).get("sent") or ())
        b_sent = [one for one in found if one.get("lane") == OTHER]
        self.assertEqual(len(b_sent), 1,
                         "another lane's turn was not told to go on: %s"
                         % (found,))
        self.assertTrue(str(b_sent[0].get("reason_id")).startswith(
            "turn:%s:" % (OTHER_SID,)),
            "another lane's turn was settled by the stop: %s" % (b_sent,))
        self.assertEqual(b_sent[0].get("effect"), "go_on", b_sent)


class Held(Base):
    """The hold that stops lanes behaves as today, and its stop is not undone."""

    def test_a_hold_on_the_stop_action_still_stops_and_is_not_undone(self):
        import grant_register
        governor = self.governor()
        sid = self.lane_with_a_queue(governor)
        register = grant_register.AuthorityRegister(
            governor.store(), clock=lambda: "2026-12-24T10:00:00")
        register.place_hold(
            "stop", "nothing runs", "github:comment:1",
            (ifc.HoldPredicate("ticket_status", ticket_key="PROJ-1",
                               ticket_state="DONE"),))
        arrived = len(governor.host.fake.requests)
        first = self.tick(governor)
        body = (first.hold or {}).get("stop")
        self.assertIsNotNone(body, "the tick has no stop step: %s"
                             % (sorted(first.hold or {}),))
        self.assertEqual(body.get("not_proven"), [LANE], body)
        second = self.tick(governor)
        self.assertEqual((second.hold.get("stop") or {}).get("stopped"), [LANE],
                         second.hold)
        self.assertEqual(self.stop_row().get("state"), "closed",
                         "the hold's stop did not close: %s"
                         % (self.stop_row(),))
        for _ in range(2):
            self.tick(governor)
        after = self.prompts(governor, sid, arrived)
        self.assertEqual(after, [],
                         "the hold's stop was undone by the governor's wake: %s"
                         % ([one.get("path") for one in after],))


if __name__ == "__main__":
    unittest.main()
