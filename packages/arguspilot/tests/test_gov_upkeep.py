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
import time
import unittest
from pathlib import Path

_HERE = Path(__file__).resolve().parent
if str(_HERE) not in sys.path:
    sys.path.insert(0, str(_HERE))

import gov_kit  # noqa: E402
from gov_kit import GovCase  # noqa: E402

import interfaces as ifc  # noqa: E402
import state_service  # noqa: E402
import stop  # noqa: E402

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

    def until_closed(self, governor, seconds=45.0):
        """Tick until the stop closes, bounded by **time**, not by a tick count.

        A slow machine needs more ticks than a fast one for the same stop, and a
        tick closer than GOV-4's own wait (2 s, read from the ledger's clock) is
        skipped — so the wait is a deadline, and the gap between two ticks is
        never shorter than that wait.
        """
        import time as time_module
        seen = []
        deadline = time_module.monotonic() + seconds
        while True:
            report = self.tick(governor)
            seen.append(getattr(report, "stops", {}) or {})
            if not (report.stops or {}).get("still_open"):
                break
            left = deadline - time_module.monotonic()
            if left <= 0:
                break
            time_module.sleep(min(2.0, left))
        return seen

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
        first = self.answer(governor, request)
        self.assertTrue(first.ok, "the cancel was refused: %s" % (first,))
        self.assertEqual((first.payload or {}).get("state"), "open",
                         "the first pass is one step of a stop, not its end: %s"
                         % (first.payload,))
        self.until_closed(governor)
        # an answer is written once: the receipt names the stop's row, and the
        # proof is that row's own last event
        import json
        row = self.conn.execute(
            "SELECT payload FROM events WHERE entity_type='stop' "
            "ORDER BY seq DESC LIMIT 1").fetchone()
        final = json.loads(row[0])
        self.assertEqual(final.get("state"), "closed", final)
        self.assertTrue((final.get("proven") or {}).get("quiet"), final)
        self.assertEqual(final.get("stepped"), "cancel",
                         "the second pass was not the cancel: %s" % (final,))
        self.assertTrue((first.payload or {}).get("event"), first.payload)
        payload = first.payload or {}
        self.assertEqual(payload.get("verb"), "cancel", first)
        self.assertEqual(payload.get("state"), "open",
                         "the first pass answered a stop it had not proven")
        self.assertEqual(payload.get("sessions_named"), [sid], payload)
        self.assertEqual(self.queued(governor, sid), [],
                         "the queued prompt survived the stop")
        proven = payload.get("proven") or {}
        self.assertFalse(proven.get("quiet"), payload)
        self.assertEqual(proven.get("with_a_queued_prompt"), [], proven)
        self.assertEqual(payload.get("aborted") and
                         [one["prompt_id"] for one in payload["aborted"]], ["p-2"],
                         "the abort did not go by the queue's own id: %s"
                         % (payload.get("aborted"),))

    def test_the_stop_ends_the_tree_the_launcher_recorded(self):
        """GOV-4: the shipped caller ends a tree only a launcher recorded.

        No shipped code writes a lane's processes to its session lease today
        (`add_process` is called only for a measurement, and a start records the
        governor itself). What this shows is the shipped caller's behaviour when
        a launcher **has** recorded one: the spool's cancel ends the role-named
        tree through `upkeep.stop_lane`'s `kill_started` (pid with its creation
        time, read back with `alive`), and a process recorded as the governor
        survives — the exclusion is the row's role, never a pid, because the
        tick that started the lane may still be alive.
        """
        import subprocess
        import sys
        import time as time_module
        governor = self.governor()
        sid = self.lane_with_a_queue(governor)
        lease_id = self.conn.execute(
            "SELECT lease_id FROM sessions WHERE sid=?", (sid,)).fetchone()[0]
        tree = subprocess.Popen([sys.executable, "-c",
                                 "import time; time.sleep(120)"])
        # a second live process recorded on the same lease **as the governor**:
        # an overlapping or hung tick's own identity. It must survive.
        governor_like = subprocess.Popen([sys.executable, "-c",
                                          "import time; time.sleep(120)"])
        stranger = subprocess.Popen([sys.executable, "-c",
                                     "import time; time.sleep(120)"])
        self.addCleanup(lambda: (stranger.kill(), stranger.wait(10)))
        self.addCleanup(lambda: (governor_like.kill(), governor_like.wait(10)))
        try:
            governor_row = ifc.ProcessIdentity(
                governor_like.pid,
                ifc.process_creation_time(governor_like.pid))
            self.conn.execute(
                "INSERT INTO lease_processes(lease_id, pid, created_at, role) "
                "VALUES(?, ?, ?, 'governor')",
                (lease_id, governor_row.pid, governor_row.created_at))
            self.conn.commit()
            tree_ident = ifc.ProcessIdentity(
                tree.pid, ifc.process_creation_time(tree.pid))
            self.conn.execute(
                "INSERT INTO lease_processes(lease_id, pid, created_at, role) "
                "VALUES(?, ?, ?, 'tree')",
                (lease_id, tree_ident.pid, tree_ident.created_at))
            self.conn.commit()
            self.assertTrue(stop.alive(tree_ident), "the tree never started")
            request = self.cancel(governor)
            self.tick(governor)
            self.until_closed(governor)
            import json
            row = self.conn.execute(
                "SELECT payload FROM events WHERE entity_type='stop' "
                "ORDER BY seq DESC LIMIT 1").fetchone()
            final = json.loads(row[0])
            self.assertFalse(stop.alive(tree_ident),
                             "the recorded tree survived the stop: %s" % (final,))
            self.assertTrue(stop.alive(ifc.ProcessIdentity(
                stranger.pid, ifc.process_creation_time(stranger.pid))),
                "a process the governor did not start was killed")
            self.assertTrue(stop.alive(governor_row),
                            "a process recorded as the governor was killed: the "
                            "exclusion must be the recorded role, not this pid")
            self.assertEqual(final.get("state"), "closed", final)
            self.assertTrue((final.get("proven") or {}).get("quiet"), final)
            self.assertIn(tree_ident.pid,
                          [int(one.get("pid")) for one in
                           (final.get("processes_recorded") or ())],
                          "the proof does not name the tree it ended: %s"
                          % (final,))
            self.assertTrue(self.answer(governor, request).ok)
        finally:
            if tree.poll() is None:
                tree.kill()
            tree.wait(timeout=10)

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
        pages = []
        for number in range(4):
            report = self.tick(governor)
            pages += [one for one in report.pages
                      if one.get("code") == "stop_unproven"]
            if number == 0:
                first = report
        state = governor.store().connection().execute(
            "SELECT payload FROM events WHERE entity_type='stop' "
            "ORDER BY seq DESC LIMIT 1").fetchone()
        import json
        body = json.loads(state[0])
        self.assertEqual(body.get("state"), "given_up", body)
        self.assertTrue([one for one in pages],
                        "the stop that could not be proven paged nothing")
        self.tick(governor)
        comments = [one for one in governor._raw_tracker.comments.get(
            gov_kit.adapter_doubles.TICKET, ())
            if "stop_unproven" in str(one.body)]
        self.assertEqual(len(comments), 1,
                         "the unproven stop was paged %d times" % len(comments))


class Held(Base):
    def test_a_hold_on_the_stop_action_ends_the_lane(self):
        import grant_register
        governor = self.governor()
        sid = self.lane_with_a_queue(governor)
        register = grant_register.AuthorityRegister(
            governor.store(), clock=lambda: "2026-12-24T10:00:00")
        hold = register.place_hold(
            "stop", "nothing runs", "github:comment:1",
            (ifc.HoldPredicate("ticket_status", ticket_key="PROJ-1",
                               ticket_state="DONE"),))
        report = self.tick(governor)
        body = report.hold.get("stop")
        self.assertIsNotNone(body, "the tick has no stop step: %s"
                             % (sorted(report.hold),))
        # GOV-4's steps are taken one per tick: the abort first, then the cancel
        self.assertEqual(body.get("not_proven"), [LANE], body)
        second = self.tick(governor)
        self.assertEqual((second.hold.get("stop") or {}).get("stopped"), [LANE],
                         second.hold)
        third = self.tick(governor)
        again = (third.hold.get("stop") or {}).get("stopped") or []
        self.assertEqual(again, [LANE],
                         "the proven stop was not reported as done: %s"
                         % (third.hold,))
        self.assertEqual(self.queued(governor, sid), [],
                         "the hold's lane kept its queue")
        import json
        hold_events = [json.loads(row["payload"]) for row in self.conn.execute(
            "SELECT payload FROM events WHERE entity_type='stop' ORDER BY seq")
            if json.loads(row["payload"]).get("episode") ==
            "hold:%s" % hold.hold_id]
        self.assertTrue(hold_events, "the hold's stop left no record")
        self.assertEqual(len(hold_events), int(hold_events[-1].get("passes") or 0),
                         "one pass per tick and scope was not kept: %s"
                         % ([one.get("stepped") for one in hold_events],))

class StopPass(Base):
    def test_one_pass_per_tick_and_scope_and_never_closer_than_the_wait(self):
        import upkeep
        governor = self.governor()
        self.lane_with_a_queue(governor)
        first = upkeep.stop_lane(governor, LANE, at="2030-01-01T00:00:10Z",
                                 episode="hold:probe")
        same = upkeep.stop_lane(governor, LANE, at="2030-01-01T00:00:10Z",
                                episode="hold:probe")
        self.assertEqual(same.get("skipped"), "advanced this tick", same)
        self.assertEqual(same.get("passes"), first.get("passes"), same)
        near = upkeep.stop_lane(governor, LANE, at="2030-01-01T00:00:11Z",
                                episode="hold:probe")
        self.assertEqual(near.get("skipped"), "closer than GOV-4's wait",
                         near)
        self.assertEqual(near.get("passes"), first.get("passes"), near)
        later = upkeep.stop_lane(governor, LANE, at="2030-01-01T00:00:13Z",
                                 episode="hold:probe")
        self.assertNotEqual(later.get("passes"), first.get("passes"),
                            "a pass past the wait did not run: %s" % (later,))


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
        return self.conn.execute("SELECT at, payload FROM events WHERE "
                                 "entity_type=? ORDER BY seq", (kind,)).fetchall()

    def test_the_two_reads_and_the_restart_are_written(self):
        governor = self.governor()
        first = self.tick(governor)
        self.assertTrue(self._rows("tracker_read"),
                        "the tick read no board figure: %s"
                        % (first.figures,))
        self.assertTrue(self._rows("restriction_read"),
                        "the tick read no settings figure: %s"
                        % (first.figures,))
        # the first start is not a restart, and the figure counts restarts
        self.assertEqual(self._rows("governor_restart"), [],
                         "the first start was counted as a restart: %s"
                         % (first.figures,))
        self.assertEqual((first.figures.get("restart") or {}).get("state"),
                         "first", first.figures)
        self.tick(governor)
        self.assertEqual(self._rows("governor_restart"), [],
                         "an unchanged instance was counted as a restart")
        # another process: its own pid and creation time is a different instance
        import json
        import ledger as ledger_module
        ledger_module.Ledger(conn=self.conn).append(
            self.conn, ifc.Event(
                event_id="tick:probe", kind="measurement", entity_type="tick",
                entity_id="1", at=governor.now(), actor="governor",
                actor_role="governor",
                payload={"instance": "1/1"}), 0)
        after = self.tick(governor)
        self.assertEqual((after.figures.get("restart") or {}).get("state"),
                         "restarted",
                         "a different instance was not a restart: %s"
                         % (after.figures,))
        rows = self._rows("governor_restart")
        self.assertEqual(len(rows), 1, after.figures)
        self.assertTrue(json.loads(rows[-1]["payload"]).get("previous"),
                        "the restart event does not name the previous instance")

    def test_two_facts_in_one_second_are_two_rows_and_one_fact_twice_is_one(self):
        """GOV-5/OPS-1: the figure's id holds the fact, not only the instant.

        Red when the id is `figure:<kind>:<at>` alone: two ticks inside one
        second — a fast machine, a crash loop of two restarts, two 429s — write
        the first row and drop the second, and the doctor's count under-reports
        it. The same fact written twice stays one row.
        """
        import upkeep
        governor = self.governor()
        at = "2026-12-26T00:00:00Z"
        first = upkeep._event(governor, "tracker_read", at,
                              {"status": "READY", "ready": 1})
        second = upkeep._event(governor, "tracker_read", at,
                               {"status": "BLOCKED", "ready": 0})
        again = upkeep._event(governor, "tracker_read", at,
                              {"status": "READY", "ready": 1})
        self.assertIsNotNone(first, first)
        self.assertIsNotNone(second,
                             "a second fact in one second was dropped")
        self.assertIsNone(again, "the same fact twice wrote a second row")
        rows = self._rows("tracker_read")
        self.assertEqual(len(rows), 2, [dict(one) for one in rows])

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

    def test_a_code_host_429_is_counted_where_the_reply_is_seen(self):
        import adapters as adapters_module

        class Answer():
            def __init__(self, status, body):
                self.status = status
                self.body = body

        seen = []

        def transport(method, url, headers, body=None):
            seen.append((method, url))
            return Answer(429, {"retry_after": 42})

        wrapped = adapters_module._observe(transport)
        wrapped("GET", "https://host.invalid/comments", {})
        taken = adapters_module.take_rate_limits()
        self.assertEqual(len(taken), 1, taken)
        self.assertEqual(taken[0].get("retry_after_s"), 42, taken)
        self.assertEqual(adapters_module.take_rate_limits(), [],
                         "the drain did not empty the count")
        # the count reaches the tick: one event, and no provider failure counts
        governor = self.governor()
        wrapped("GET", "https://host.invalid/comments", {})
        report = self.tick(governor)
        rows = self._rows("code_host_429")
        self.assertEqual(len(rows), 1, "the tick did not write the 429: %s"
                         % (report.figures,))
        import json
        self.assertEqual(json.loads(rows[0]["payload"]).get("retry_after_s"), 42)
        sid = self.lane_with_a_queue(governor, queued=False)
        governor.host.fake.finish(
            sid, "completed",
            error={"status_code": 429, "message": "rate limited",
                   "code": "rate_limited"})
        self.tick(governor)
        self.assertEqual(len(self._rows("code_host_429")), 1,
                         "a provider's 429 was counted as the code host's")

    def test_the_anchor_state_is_written_when_it_changes(self):
        governor = self.governor()
        first = self.tick(governor)
        rows = self._rows("anchor_state")
        self.assertEqual(len(rows), 1, "the anchor's setting was not stated")
        import json
        self.assertEqual(json.loads(rows[0]["payload"]).get("state"),
                         "not_configured", rows[0]["payload"])
        self.assertIn("anchor", first.figures)
        # a daily fact is not this tick's news: a second tick writes nothing
        self.tick(governor)
        self.tick(governor)
        self.assertEqual(len(self._rows("anchor_state")), 1,
                         "the setting was written on every tick")
        # a changed configuration is a new fact (one governor at a time)
        governor.close()
        # no second to wait for: a figure's id holds the fact (the anchor row's
        # payload), so a changed configuration in the same second is a new row
        changed = self.governor(anchor_issue=gov_kit.adapter_doubles.TICKET,
                                anchor_author="author")
        self.tick(changed)
        rows = self._rows("anchor_state")
        self.assertEqual(len(rows), 2, "the change was not written")
        self.assertEqual(json.loads(rows[-1]["payload"]).get("state"),
                         "configured", rows[-1]["payload"])


if __name__ == "__main__":
    unittest.main()
