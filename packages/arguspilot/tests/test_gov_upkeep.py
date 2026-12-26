#!/usr/bin/env python3
"""GOV-4 through the governor (WIRE-E 2): a cancel and a stop hold end in stop.py.

`gov/stop.py` is the stop: abort each queued prompt by id, then cancel children
first, then read back. It had no caller in the governor, so an operator's
`cancel` was refused by the spool and a hold that says "nothing runs" stopped
nothing. This file drives the shipped tick:

* the spool's `cancel` reaches `upkeep.stop_lane` and its answer says what was
  proven (every session read, idle, no queued prompt, the recorded process
  gone),
* a host whose cancel starts the next queued prompt (host 2.10.1's own
  behaviour) is stopped all the same, because the queue is aborted first,
* an unproven stop pages once with its reason and the answer carries the
  failure,
* a hold whose scope is the action `stop` ends the lanes it covers.

Red before: the spool answers `request_invalid` (`cancel` is not one of the
governor's verbs), and the hold's body has no `stop`.

Run: python -m unittest discover -s packages/arguspilot/tests -p "test_gov_upkeep.py" -v
"""
import sys
import unittest
from pathlib import Path

_HERE = Path(__file__).resolve().parent
if str(_HERE) not in sys.path:
    sys.path.insert(0, str(_HERE))

import gov_kit  # noqa: E402
from gov_kit import GovCase  # noqa: E402

import interfaces as ifc  # noqa: E402
import state_service  # noqa: E402

LANE = "s7a/lane-a"
ANCHOR_DAY_S = 86401
SID = "session_stop"


class Base(GovCase):
    @staticmethod
    def _plus(stamp, seconds):
        from datetime import datetime, timedelta
        return (datetime.strptime(stamp, "%Y-%m-%dT%H:%M:%SZ")
                + timedelta(seconds=seconds)).strftime("%Y-%m-%dT%H:%M:%SZ")

    def lane_with_a_queue(self, governor, lane=LANE, sid=SID, queued=True):
        """One live session for the lane, a running turn and a queued prompt."""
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
        governor.host.prompt(sid, "the work of the lane", "p-1")
        if queued:
            governor.host.prompt(sid, "the queued one", "p-2")
        return sid

    def cancel(self, governor, lane=LANE, request_id="stop-1"):
        request = ifc.StateRequest(
            request_id=request_id, sid="ops", verb="cancel",
            register_revision=0, payload={"scope": lane})
        state_service.write_request(Path(governor.spool), request)
        return request

    def answer(self, governor, request):
        return state_service.read_answer(Path(governor.spool), request.sid,
                                         request.request_id)

    def queued(self, governor, sid=SID):
        return list(governor.host.fake.sessions[sid].get("queued") or ())


class Cancel(Base):
    def test_the_spool_s_cancel_is_applied_and_proven(self):
        governor = self.governor()
        sid = self.lane_with_a_queue(governor)
        self.assertTrue(self.queued(governor, sid),
                        "the fixture has no queued prompt to abort")
        request = self.cancel(governor)
        self.tick(governor)
        answer = self.answer(governor, request)
        self.assertTrue(answer.ok, "the cancel was refused: %s" % (answer,))
        payload = answer.payload or {}
        self.assertEqual(payload.get("verb"), "cancel", answer)
        self.assertEqual(payload.get("state"), "stopped", answer)
        self.assertEqual(payload.get("sessions_named"), [sid], payload)
        self.assertEqual(self.queued(governor, sid), [],
                         "the queued prompt survived the stop")
        proven = payload.get("proven") or {}
        self.assertTrue(proven.get("quiet"), "the stop is not quiet: %s" % (payload,))
        self.assertIn(sid, proven.get("idle") or [], proven)
        self.assertEqual(proven.get("with_a_queued_prompt"), [], proven)
        self.assertEqual(payload.get("aborted") and
                         [one["prompt_id"] for one in payload["aborted"]], ["p-2"],
                         "the abort did not go by the queue's own id: %s"
                         % (payload.get("aborted"),))

    def test_a_cancel_that_names_nothing_is_refused_not_guessed(self):
        governor = self.governor()
        request = ifc.StateRequest(request_id="stop-2", sid="ops",
                                   verb="cancel", register_revision=0,
                                   payload={})
        state_service.write_request(Path(governor.spool), request)
        self.tick(governor)
        answer = self.answer(governor, request)
        self.assertFalse(answer.ok, answer)
        self.assertEqual(answer.code, ifc.ARGUMENT_MISSING, answer)


class Unproven(Base):
    def test_a_cancel_the_lane_does_not_honour_pages_once_and_says_so(self):
        governor = self.governor()
        sid = self.lane_with_a_queue(governor, queued=False)
        # the host answers the cancel and does not honour it: the turn runs on,
        # and a busy session after the cancel is never quiet
        governor.host.fake.ignore_cancel = True
        request = self.cancel(governor)
        first = self.tick(governor)
        answer = self.answer(governor, request)
        self.assertEqual(answer.code, None, "the refusal lost the answer: %s"
                        % (answer,))
        payload = answer.payload or {}
        self.assertEqual(payload.get("state"), "not_proven", payload)
        self.assertTrue(payload.get("failures"), payload)
        self.assertFalse((payload.get("proven") or {}).get("quiet", True), payload)
        pages = [one for one in first.pages if one.get("code") == "stop_unproven"]
        self.assertTrue(pages, "the unproven stop paged nothing: %s"
                        % (first.pages,))
        again = self.tick(governor)
        twice = [one for one in again.pages if one.get("code") == "stop_unproven"]
        self.assertFalse(twice, "the same unproven stop paged twice: %s" % (twice,))


class Held(Base):
    def test_a_hold_on_the_stop_action_ends_the_lane(self):
        import grant_register
        governor = self.governor()
        sid = self.lane_with_a_queue(governor)
        register = grant_register.AuthorityRegister(
            governor.store(), clock=lambda: "2026-12-24T10:00:00")
        register.place_hold("stop", "nothing runs", "github:comment:1",
                            (ifc.HoldPredicate("ticket_status",
                                               ticket_key="PROJ-1",
                                               ticket_state="DONE"),))
        report = self.tick(governor)
        body = report.hold.get("stop")
        self.assertIsNotNone(body, "the tick has no stop step: %s"
                             % (sorted(report.hold),))
        self.assertEqual(body.get("stopped"), [LANE], body)
        self.assertEqual(body.get("not_proven"), [], body)
        self.assertEqual(self.queued(governor, sid), [],
                         "the hold's lane kept its queue")


if __name__ == "__main__":
    unittest.main()


class Anchor(Base):
    """LED-1 R21/R22 through the tick: read back, recompute, post or withhold."""

    def _governed(self, **over):
        body = dict(over)
        body.setdefault("anchor_issue", gov_kit.adapter_doubles.TICKET)
        body.setdefault("anchor_author", "author")
        return self.governor(**body)

    def _anchors(self, governor):
        import anchor as anchor_module
        rows = governor._raw_tracker.comments.get(
            gov_kit.adapter_doubles.TICKET, ())
        return [one for one in rows
                if anchor_module.parse_body(one.body) is not None]

    def test_the_head_is_posted_once_a_day(self):
        governor = self._governed()
        first = self.tick(governor)
        self.assertEqual(first.anchor.get("state"), "confirmed",
                         "the chain head was not posted: %s" % (first.anchor,))
        self.assertEqual(len(self._anchors(governor)), 1,
                         "the head was posted twice in one tick")
        again = self.tick(governor)
        self.assertEqual(again.anchor.get("state"), "not_due",
                         "a second post was due the same day: %s"
                         % (again.anchor,))
        self.assertEqual(len(self._anchors(governor)), 1,
                         "the head was posted twice in one day")
        governor._clock.set(self._plus(governor.now(), ANCHOR_DAY_S))
        later = self.tick(governor)
        self.assertEqual(later.anchor.get("state"), "confirmed",
                         "the next day's post did not happen: %s"
                         % (later.anchor,))
        self.assertEqual(len(self._anchors(governor)), 2)

    def test_a_rewritten_prefix_withholds_and_opens_one_incident(self):
        governor = self._governed()
        posted = self.tick(governor)
        self.assertEqual(posted.anchor.get("state"), "confirmed",
                         posted.anchor)
        # the prefix is rewritten behind the anchor's back: the tracker states a
        # head at the anchored seq that the store does not compute
        import anchor as anchor_module
        import interfaces as ifc
        stated = self._anchors(governor)[0]
        parsed = anchor_module.parse_body(stated.body)
        governor._raw_tracker.comments[gov_kit.adapter_doubles.TICKET].append(
            ifc.Comment("rewritten", "author", "2026-12-26T00:00:00",
                        body=anchor_module.body_for("anchor-rewritten", parsed[1],
                                                    "f" * 64),
                        key="bvh:anchor-rewritten"))
        stated_before = len(self._anchors(governor))

        governor._clock.set(self._plus(governor.now(), ANCHOR_DAY_S))
        withheld = self.tick(governor)
        self.assertEqual(withheld.anchor.get("state"), "withheld",
                         "a rewritten prefix was posted over: %s"
                         % (withheld.anchor,))
        self.assertEqual(len(self._anchors(governor)), stated_before,
                         "the withheld tick posted an anchor comment anyway")
        incident = withheld.anchor.get("incident") or {}
        self.assertEqual(incident.get("state"), "open", withheld.anchor)
        # the tick's own incident step pages it, once, by the incident's id
        again = self.tick(governor)
        self.assertTrue([one for one in again.pages
                         if one.get("code") == "open_incident"],
                        "the incident was not paged: %s" % (again.pages,))
        self.tick(governor)
        comments = [one for one in governor._raw_tracker.comments.get(
            gov_kit.adapter_doubles.TICKET, ())
            if "open_incident" in str(one.body)]
        self.assertEqual(len(comments), 1,
                         "the incident was paged %d times" % len(comments))


class Figures(Base):
    """OPS-1's five figures and GOV-5's usage, written by the shipped tick."""

    def _rows(self, kind):
        conn = self.conn
        return conn.execute("SELECT at, payload FROM events WHERE entity_type=? "
                            "ORDER BY seq", (kind,)).fetchall()

    def test_the_two_reads_and_the_restart_are_written(self):
        governor = self.governor()
        first = self.tick(governor)
        self.assertTrue(self._rows("tracker_read"),
                        "the tick read no board figure: %s"
                        % (first.figures,))
        self.assertTrue(self._rows("restriction_read"),
                        "the tick read no settings figure: %s"
                        % (first.figures,))
        restarts = self._rows("governor_restart")
        self.assertEqual(len(restarts), 1,
                         "the first tick did not count its own start: %s"
                         % (first.figures,))
        self.tick(governor)
        self.assertEqual(len(self._rows("governor_restart")), 1,
                         "an unchanged instance was counted again")
        # another process: its own pid and creation time is a different instance
        import json
        import ledger as ledger_module
        ledger_module.Ledger(conn=self.conn).append(
            self.conn, ifc.Event(
                event_id="tick:probe", kind="measurement", entity_type="tick",
                entity_id="1", at=governor.now(), actor="governor",
                actor_role="governor",
                payload={"env": {"instance": "1/1"}}), 0)
        after = self.tick(governor)
        self.assertEqual((after.figures.get("restart") or {}).get("state"),
                         "restarted",
                         "a different instance was not a restart: %s"
                         % (after.figures,))
        rows = self._rows("governor_restart")
        self.assertEqual(len(rows), 2, after.figures)
        self.assertTrue(json.loads(rows[-1]["payload"]).get("restart"),
                        "the restart event does not say it was one")

    def test_a_turn_without_usage_is_stored_unknown_never_zero(self):
        governor = self.governor()
        sid = self.lane_with_a_queue(governor, queued=False)
        governor.host.fake.finish(sid, "completed")
        report = self.tick(governor)
        rows = self.conn.execute(
            "SELECT usage_state, input_tokens, output_tokens FROM usage "
            "WHERE lane=?", (LANE,)).fetchall()
        self.assertTrue(rows, "no usage row for the finished turn: %s"
                        % (report.figures,))
        self.assertEqual([row["usage_state"] for row in rows], ["unknown"],
                         "a turn the host reported nothing for was counted: %s"
                         % ([dict(row) for row in rows],))
        self.assertIsNone(rows[0]["input_tokens"])
        self.assertIsNone(rows[0]["output_tokens"])

    def test_usage_the_host_reports_is_stored_as_reported(self):
        import clock
        import usage_log
        log = usage_log.UsageLog(self.roots.db)
        try:
            row = log.record("lane", lane=LANE, session_id="s-1",
                             input_tokens=12, output_tokens=7,
                             reported_at=clock.now(), source="the host",
                             report_key="turn:s-1:t-1")
        finally:
            log.close()
        self.assertEqual(row.usage_state, "reported")
        total = self.conn.execute(
            "SELECT COUNT(*) AS n FROM usage WHERE usage_state='reported'"
        ).fetchone()
        self.assertEqual(total["n"], 1, "a reported row was not readable")

    def test_a_rate_limited_turn_is_counted_once(self):
        governor = self.governor(retry={"wait_base_s": 0})
        sid = self.lane_with_a_queue(governor, queued=False)
        governor.host.fake.finish(
            sid, "completed",
            error={"status_code": 429, "message": "rate limited",
                   "code": "rate_limited"})
        self.tick(governor)
        rows = self._rows("code_host_429")
        self.assertTrue(rows, "the 429 was not counted: the figure has no writer")
        self.tick(governor)
        self.assertEqual(len(self._rows("code_host_429")), len(rows),
                         "the same 429 was counted twice")
