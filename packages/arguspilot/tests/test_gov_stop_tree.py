#!/usr/bin/env python3
"""GOV-4's third step (the tree), through the shipped tick.

`upkeep.STOP_STEPS` takes one step of a stop per tick — abort the queue, then
cancel, then the tree — and `stop.stop()` accepted only `abort` and `cancel`, so
the third pass was refused for its own word before it did anything: a stop that
was not quiet after its second pass ended `given_up`, and the page named
`['tree'] is not a step of a stop` instead of what was still standing.

Two cases, both through `Governor.tick()` over as many ticks as the stop takes:

* a lane whose turn and queue stand after the abort and the cancel: the third
  pass reads the tree back and the page names the session that survived and its
  queued prompt — never a refusal of the pass's own word,
* a lane with a process the store recorded on its lease and that is still alive
  after the cancel: the third pass ends it by pid **and** creation time, the
  stop closes with the process in its proof, and a process the harness did not
  record is left alone.

Run: python -m unittest test_gov_stop_tree -v
"""
import json
import os
import subprocess
import sys
import time
import types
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
import upkeep  # noqa: E402

LANE = "s7a/lane-a"
SID = "session_tree"
SLEEP = "import time; time.sleep(120)"


class Base(GovCase):
    """A lane, its sessions and its processes; the names one test shares."""

    PATH_TEXT = ("the log is at C:\\review-fixture\\worker.log and the argv is "
                 "python fixture_worker.py --stage review")

    def lane_with_a_queue(self, governor, lane=LANE, sid=SID, key=None):
        """One live session of the lane, a running turn and a queued prompt.

        The prompts are landed in the fake host's own state (`land_prompt`), not
        sent over the loopback wire: a send a starved host drops leaves the
        session without the turn or the queue this fixture says it made, and the
        cases below cannot tell that from the state they meant to build.
        """
        fake = governor.host.fake
        fake.add(sid, ">> " + lane, metadata={"bvh_lane": lane})
        lease = governor.leases().acquire(
            "session", key or lane + "/stop", "governor/" + lane,
            (ifc.ProcessIdentity.current(),), 3600)
        governor.leases().acquire_slot(lane, sid, None, 3600, lease.lease_id)
        self.conn.execute(
            "INSERT INTO sessions(sid, name, state, lane, lease_id) "
            "VALUES(?, ?, 'active', ?, ?)", (sid, ">> " + lane, lane,
                                             lease.lease_id))
        self.conn.commit()
        # host 2.10.1's own behaviour: a cancel starts the next queued prompt
        fake.drop_queue_on_cancel = False
        fake.land_prompt(sid, "p-1", "the work of the lane")
        fake.land_prompt(sid, "p-2", "the queued one")
        self.assertTrue(fake.sessions[sid].get("turn"),
                        "the fixture has no running turn: %s"
                        % (fake.sessions[sid],))
        self.assertEqual([one["prompt_id"] for one in
                          fake.sessions[sid]["queued"]], ["p-2"],
                         "the fixture's queue is not the one it made: %s"
                         % (fake.sessions[sid],))
        return sid, lease.lease_id

    def cancel(self, governor, lane=LANE, request_id="stop-tree-1"):
        request = ifc.StateRequest(
            request_id=request_id, sid="ops", verb="cancel",
            register_revision=0, payload={"scope": lane})
        state_service.write_request(Path(governor.spool), request)
        return request

    def stop_body(self, governor, scope=LANE):
        """The newest row of the stop's own episode, as data."""
        row = self.conn.execute(
            "SELECT payload FROM events WHERE entity_type='stop' AND "
            "entity_id=? ORDER BY seq DESC LIMIT 1", (scope,)).fetchone()
        return json.loads(row[0]) if row is not None else None

    def tick_until(self, governor, passes, seconds=120.0, scope=LANE):
        """Tick until the stop has taken `passes` steps; bounded by time."""
        deadline = time.monotonic() + seconds
        while True:
            self.tick(governor)
            body = self.stop_body(governor, scope=scope) or {}
            if int(body.get("passes") or 0) >= passes:
                return body
            left = deadline - time.monotonic()
            if left <= 0:
                self.fail("the stop took %s of %d passes in %.0fs: %s"
                          % (body.get("passes"), passes, seconds, body))
            time.sleep(min(2.0, left))

    def pages(self, governor):
        """Every page the governor posted for an unproven stop."""
        return [str(one.body) for one in governor._raw_tracker.comments.get(
            gov_kit.adapter_doubles.TICKET, ()) if "stop_unproven" in str(one.body)]

    def refuse_one_comment(self, governor, needle="stop_unproven"):
        """The tracker refuses the first comment whose key names `needle`."""
        tracker = governor._raw_tracker
        real = tracker.comment
        state = {"refused": False}

        def comment(key, body, intent_key):
            if not state["refused"] and needle in str(intent_key):
                state["refused"] = True
                raise ifc.InterfaceRefused("TrackerAdapter", "comment",
                                           ifc.ADAPTER_REFUSED,
                                           "the tracker is not taking it now")
            return real(key, body, intent_key)

        tracker.comment = comment
        self.addCleanup(lambda: setattr(tracker, "comment", real))
        return state

    def conditions(self, governor, code="stop_unproven"):
        """The page conditions' states, oldest first."""
        out = []
        for row in self.conn.execute(
                "SELECT entity_id, payload FROM events WHERE "
                "entity_type='page_condition' ORDER BY seq").fetchall():
            if not str(row["entity_id"]).startswith(code + ":"):
                continue
            out.append(json.loads(row["payload"]).get("state"))
        return out

    def unreadable_session(self, governor, sid):
        """A session whose read fails with a message full of path and command."""
        real = governor.host.session

        def session(one, **kwargs):
            if one == sid:
                raise ifc.InterfaceRefused(
                    "Host", "session", ifc.ADAPTER_UNKNOWN, self.PATH_TEXT)
            return real(one, **kwargs)

        governor.host.session = session

    def lane_with_sessions(self, governor, count, lane=LANE, prompts=4,
                           sid_prefix="session_busy"):
        """`count` live sessions of the lane, each with a turn and a queue."""
        lease = governor.leases().acquire(
            "session", lane + "/many", "governor/" + lane,
            (ifc.ProcessIdentity.current(),), 3600)
        ids = []
        for index in range(count):
            sid = "%s_%02d" % (sid_prefix, index)
            governor.host.fake.add(sid, ">> " + lane,
                                   metadata={"bvh_lane": lane})
            governor.leases().acquire_slot(lane, sid, None, 3600,
                                           lease.lease_id)
            self.conn.execute(
                "INSERT INTO sessions(sid, name, state, lane, lease_id) "
                "VALUES(?, ?, 'active', ?, ?)",
                (sid, ">> " + lane, lane, lease.lease_id))
            for number in range(prompts):
                # the host's own state, not a wire send a starved host may drop
                governor.host.fake.land_prompt(
                    sid, "%s-p%d" % (sid, number), "work %d" % number)
            ids.append(sid)
        self.conn.commit()
        governor.host.fake.ignore_cancel = True
        return ids


class TreeStep(Base):
    def test_a_lane_that_stands_after_the_cancel_names_what_survived(self):
        """The third pass is a tree pass, and its page names the survivors.

        The cancel is answered but not honoured (the turn runs on), and a prompt
        the lane takes while it is being stopped stands queued behind that turn,
        so both the session and its queue are still there when the tree pass
        comes. What the page says is what survived — the session and its queued
        prompt — not the word `tree` the pass could not use.
        """
        governor = self.governor()
        sid, _lease = self.lane_with_a_queue(governor)
        fake = governor.host.fake
        fake.ignore_cancel = True
        self.cancel(governor)
        first = self.tick_until(governor, passes=1)
        self.assertEqual(first.get("stepped"), "abort", first)
        # the work the lane still queues behind its running turn, after the
        # abort step has had its one turn (the host starts queued work at once);
        # it is landed in the host's own state, so the queue the case asserts on
        # is the one it made
        fake.land_prompt(sid, "p-3", "work queued while the lane was stopping")
        body = self.tick_until(governor, passes=upkeep.STOP_LIMIT)
        # the fixture's own fact: the work of the lane outlived both steps
        self.assertIsNotNone(fake.sessions[sid].get("turn"),
                             "the fixture's turn had already ended")
        self.assertTrue(fake.sessions[sid]["queued"],
                        "the fixture's queue had already gone")
        self.assertEqual(body.get("stepped"), "tree",
                         "the third pass was not the tree: %s" % (body,))
        failures = [str(one) for one in body.get("failures") or ()]
        self.assertEqual(body.get("state"), "given_up", body)
        self.assertTrue([one for one in failures
                         if sid in one and "activity" in one],
                        "the read-back does not name the session that "
                        "survived: %s" % (failures,))
        self.assertTrue([one for one in failures
                         if sid in one and "queued" in one],
                        "the read-back does not name the queued prompt that "
                        "survived: %s" % (failures,))
        self.assertEqual([one for one in failures
                          if "is not a step of a stop" in one], [],
                         "the pass that reads the tree back reported a "
                         "refusal of its own word: %s" % (failures,))
        pages = self.pages(governor)
        self.assertEqual(len(pages), 1,
                         "the unproven stop was paged %d times" % len(pages))
        self.assertIn(sid, pages[0],
                      "the page does not name the session that survived: %s"
                      % (pages[0],))
        self.assertIn("activity", pages[0],
                      "the page does not name what the session did: %s"
                      % (pages[0],))
        self.assertNotIn("is not a step of a stop", pages[0],
                         "the page names a refusal of the pass's own word: %s"
                         % (pages[0],))

    def test_the_third_pass_ends_the_process_the_lease_recorded(self):
        """The tree pass ends the tree the store recorded, and only that.

        The turn ends between the cancel and the tree pass and the helper it
        started outlives it; the launcher records the helper on the lane's lease
        (pid with its creation time). The read-back ends it — a recorded root is
        ended on every pass, so this is the pass that finds this row — the stop
        closes with the process in its proof, and a process the harness did not
        record is not touched.
        """
        governor = self.governor()
        sid, lease_id = self.lane_with_a_queue(governor)
        governor.host.fake.ignore_cancel = True
        stranger = subprocess.Popen([sys.executable, "-c", SLEEP])
        self.addCleanup(lambda: (stranger.kill(), stranger.wait(10)))
        helper = subprocess.Popen([sys.executable, "-c", SLEEP])
        self.addCleanup(lambda: (helper.kill(), helper.wait(10)))
        helper_now = ifc.ProcessIdentity(helper.pid,
                                         ifc.process_creation_time(helper.pid))
        stranger_now = ifc.ProcessIdentity(
            stranger.pid, ifc.process_creation_time(stranger.pid))
        self.assertTrue(stop.alive(helper_now), "the helper never started")
        self.cancel(governor)
        self.tick_until(governor, passes=2)
        # the turn ends by itself; the helper it started is what is left of it,
        # and the launcher's record of it lands on the lane's lease
        governor.host.fake.finish(sid, "interrupted")
        self.assertEqual(governor.host.fake.sessions[sid].get("activity"),
                         "idle", "the fixture's turn did not end")
        self.conn.execute(
            "INSERT INTO lease_processes(lease_id, pid, created_at, role) "
            "VALUES(?, ?, ?, 'helper')",
            (lease_id, helper_now.pid, helper_now.created_at))
        self.conn.commit()
        self.assertTrue(stop.alive(helper_now),
                        "the recorded helper had already gone")
        body = self.tick_until(governor, passes=3)
        self.assertFalse(stop.alive(helper_now),
                         "the process the lease recorded survived the third "
                         "pass: %s" % (body,))
        self.assertEqual(body.get("stepped"), "tree", body)
        self.assertEqual(body.get("state"), "closed",
                         "the third pass did not close the stop it proved: %s"
                         % (body,))
        self.assertTrue((body.get("proven") or {}).get("quiet"), body)
        self.assertIn(helper_now.pid,
                      [int(one.get("pid")) for one in
                       (body.get("processes_recorded") or ())],
                      "the proof does not name the process it ended: %s"
                      % (body,))
        self.assertTrue(stop.alive(stranger_now),
                        "the third pass ended a process the harness did not "
                        "record")
        self.assertEqual(self.pages(governor), [],
                         "a proven stop paged")


class PageBody(Base):
    """The unproven stop's page is built from facts, never from a failure's text.

    `gov/pages.py`'s rule: a body carries no path, no exception's text and no
    command line. `gov/stop.py` answers its read-back as data
    (`stop.read_tree`), and the page is built from that: an id, an activity, a
    count, a pid, a code — the ledger keeps the sentence.
    """

    def refusing_abort(self, governor, prompt_id, host_code=50010):
        """A host that refuses one queued prompt's abort for good."""
        import session_host
        real = governor.host.abort

        def abort(sid, one, **kwargs):
            if one == prompt_id:
                return session_host.Outcome(
                    call="abort", state="not_done",
                    detail="the queue cannot be aborted", host_code=host_code)
            return real(sid, one, **kwargs)

        governor.host.abort = abort

    def test_the_page_names_the_survivors_and_no_exception_text(self):
        """Session, queue, refusal code, unreadable session — and no path.

        The abort of the queued prompt is refused on every pass, so the refusal
        of the first pass still stands at the tree pass and is named with its
        code; a second session of the tree cannot be read, and its message (a
        path and a command line) stays in the ledger.
        """
        governor = self.governor()
        sid, _lease = self.lane_with_a_queue(governor)
        blind = "session_blind"
        governor.host.fake.add(blind, ">> " + LANE,
                               metadata={"bvh_lane": LANE})
        self.conn.execute(
            "INSERT INTO sessions(sid, name, state, lane, lease_id) "
            "VALUES(?, ?, 'active', ?, (SELECT lease_id FROM sessions "
            "WHERE sid=?))", (blind, ">> " + LANE, LANE, sid))
        self.conn.commit()
        governor.host.fake.ignore_cancel = True
        self.refusing_abort(governor, "p-2")
        self.unreadable_session(governor, blind)
        self.cancel(governor)
        body = self.tick_until(governor, passes=upkeep.STOP_LIMIT)
        self.assertEqual(body.get("state"), "given_up", body)
        # the ledger keeps the failure's text, as it does today
        ledger = " ".join(str(one) for one in body.get("failures") or ())
        self.assertIn("review-fixture", ledger,
                      "the ledger no longer keeps the failed read's text: %s"
                      % (ledger,))
        pages = self.pages(governor)
        self.assertEqual(len(pages), 1,
                         "the unproven stop was paged %d times" % len(pages))
        page = pages[0]
        self.assertIn(sid, page,
                      "the page does not name the session: %s" % (page,))
        self.assertIn("activity", page,
                      "the page does not name the session's activity: %s"
                      % (page,))
        self.assertIn("1 queued", page,
                      "the page does not name the queued prompt: %s" % (page,))
        self.assertIn("50010", page,
                      "the page does not name the earlier pass's refusal: %s"
                      % (page,))
        self.assertIn(blind, page,
                      "the page does not name the session that cannot be "
                      "read: %s" % (page,))
        self.assertIn(ifc.ADAPTER_UNKNOWN, page,
                      "the page does not name the read's code: %s" % (page,))
        for forbidden in ("review-fixture", "worker.log", "fixture_worker",
                          "python ", "C:\\"):
            self.assertNotIn(forbidden, page,
                             "the page carries %r from an exception's text: %s"
                             % (forbidden, page))

    def test_the_page_is_capped_and_counts_what_it_left_out(self):
        """More survivors than the text may carry: the rest is counted."""
        governor = self.governor()
        self.lane_with_sessions(governor, count=6, prompts=4)
        self.cancel(governor)
        body = self.tick_until(governor, passes=upkeep.STOP_LIMIT)
        self.assertEqual(body.get("state"), "given_up", body)
        pages = self.pages(governor)
        self.assertEqual(len(pages), 1,
                         "the unproven stop was paged %d times" % len(pages))
        page = pages[0]
        self.assertIn("and ", page,
                      "the page says nothing about what it left out: %s"
                      % (page,))
        self.assertIn("more", page,
                      "the page does not count what it left out: %s" % (page,))
        self.assertLessEqual(len(page), getattr(upkeep, "PAGE_TEXT_MAX", 400) + 200,
                             "the page is longer than its own cap: %d chars"
                             % len(page))


class PageValues(Base):
    """A page prints only values from closed lists and numbers.

    `gov/pages.py`'s rule: no path, no exception's text, no command line — and,
    the reader's r2 finding, no id, activity, scope or code the governor did not
    itself enumerate. An id that does not fit the short pattern becomes
    "session 1", the scope "a lane", an activity the host does not enumerate
    "unknown", a code the interfaces do not name "unnamed"; a refused abort
    prefers the host's own number.
    """

    LONG = "python activity-marker.py --stage " + "x" * 1000

    def bad_session(self, governor, sid, activity):
        """A session whose host answer carries an activity nobody enumerated."""
        real = governor.host.session

        def session(one, **kwargs):
            record = real(one, **kwargs)
            if one == sid:
                return types.SimpleNamespace(activity=activity,
                                             last_turn_outcome=None,
                                             metadata=getattr(record,
                                                              "metadata", {}))
            return record

        governor.host.session = session

    def free_text_abort(self, governor, prompt_id, code):
        """A host that refuses one prompt's abort for good, with that code."""
        import session_host
        real = governor.host.abort

        def abort(sid, one, **kwargs):
            if one == prompt_id:
                return session_host.Outcome(call="abort", state="not_done",
                                            detail="the host refused it",
                                            code=code)
            return real(sid, one, **kwargs)

        governor.host.abort = abort

    def adapter_abort_answer(self, governor, sid, prompt_id):
        """The adapter's own answer to a host error (both of its codes)."""
        fake = governor.host.fake
        fake.error_on = "abort"
        fake.error = (50010, "the queue cannot be aborted")
        answer = governor.host.abort(sid, prompt_id)
        self.assertIsNotNone(getattr(answer, "host_code", None),
                             "the adapter answered no host code: %r"
                             % (answer,))

        def abort(one, prompt, **kwargs):
            if prompt == prompt_id:
                return answer
            return original(one, prompt, **kwargs)

        original = governor.host.abort
        governor.host.abort = abort
        return answer

    def text_of(self, page):
        """A page's text: its body without the key line the adapter appends."""
        return page.rsplit("\n", 1)[0]

    def test_an_unsayable_id_activity_scope_and_code_are_not_printed(self):
        """The lane, the session, the activity and the code are all unsayable."""
        lane, sid = "lane.with-dots/one", "zz.bad"
        governor = self.governor()
        self.lane_with_a_queue(governor, lane=lane, sid=sid)
        governor.host.fake.ignore_cancel = True
        self.bad_session(governor, sid, self.LONG)
        self.free_text_abort(governor, "p-2", "abort arbitrary text")
        self.cancel(governor, lane=lane)
        body = self.tick_until(governor, passes=upkeep.STOP_LIMIT, scope=lane)
        self.assertEqual(body.get("state"), "given_up", body)
        pages = self.pages(governor)
        self.assertEqual(len(pages), 1, "the stop paged %d times" % len(pages))
        text = self.text_of(pages[0])
        for wanted in ("a lane", "session 1", "unknown", "unnamed"):
            self.assertIn(wanted, text,
                          "the page does not say %r: %s" % (wanted, text))
        for forbidden in ("lane.with-dots", "zz.bad", "activity-marker",
                          "arbitrary text", "python "):
            self.assertNotIn(forbidden, text,
                             "the page prints %r, which is not a value the "
                             "governor enumerates: %s" % (forbidden, text))
        self.assertLessEqual(len(text), upkeep.PAGE_TEXT_MAX,
                             "the text is longer than its cap: %d" % len(text))

    def test_a_refused_abort_prefers_the_host_s_own_number(self):
        """The answer is the adapter's; the page names its number, not its word."""
        governor = self.governor()
        sid, _lease = self.lane_with_a_queue(governor)
        governor.host.fake.ignore_cancel = True
        answer = self.adapter_abort_answer(governor, sid, "p-2")
        self.cancel(governor)
        body = self.tick_until(governor, passes=upkeep.STOP_LIMIT)
        self.assertEqual(body.get("state"), "given_up", body)
        pages = self.pages(governor)
        self.assertEqual(len(pages), 1, "the stop paged %d times" % len(pages))
        text = self.text_of(pages[0])
        self.assertIn("50010", text,
                      "the page does not name the host's own code: %s" % text)
        if getattr(answer, "code", None):
            self.assertNotIn(str(answer.code), text,
                             "the page names the generic code instead of the "
                             "host's: %s" % text)
        rows = [one for one in body.get("abort_refusals") or ()
                if isinstance(one, dict)]
        self.assertEqual(len(rows), 1, body.get("abort_refusals"))
        self.assertEqual(rows[0].get("host_code"), 50010, rows[0])
        self.assertTrue(rows[0].get("code"),
                        "the ledger lost the adapter's own code: %s"
                        % (rows[0],))

    def test_the_cap_holds_for_the_whole_text_the_first_phrase_included(self):
        """A 1000-character activity is not a phrase a page carries at all."""
        governor = self.governor()
        sid, _lease = self.lane_with_a_queue(governor)
        governor.host.fake.ignore_cancel = True
        self.bad_session(governor, sid, self.LONG)
        self.cancel(governor)
        body = self.tick_until(governor, passes=upkeep.STOP_LIMIT)
        self.assertEqual(body.get("state"), "given_up", body)
        pages = self.pages(governor)
        self.assertEqual(len(pages), 1, "the stop paged %d times" % len(pages))
        text = self.text_of(pages[0])
        self.assertNotIn("activity-marker", text, text)
        self.assertLessEqual(len(text), upkeep.PAGE_TEXT_MAX,
                             "the text is %d characters, over its cap: %s"
                             % (len(text), text[:120]))


class Owed(Base):
    """A given-up episode's page and condition, one rule (GOV-4 r2).

    The scan is per **episode**, not per a scope's latest row: a later stop of
    the same lane does not take an earlier episode's owed page with it. Only
    rows this version wrote count (they carry `survivors`). Once the page stands,
    the tick reads back only what that row named — no kill, no abort, no cancel —
    and when all of it is quiet or gone the episode is closed and its condition
    closes by the normal way.
    """

    def ledger(self):
        import ledger as ledger_module
        return ledger_module.Ledger(conn=self.conn)

    def old_row(self, scope, at="2026-01-01T00:00:00Z", episode="cancel:old"):
        """A given-up row an older build wrote: no `survivors` in it."""
        self.ledger().append(
            self.conn,
            ifc.Event(event_id="stop:legacy:1", kind="state",
                      entity_type="stop", entity_id=scope, at=at,
                      actor="governor", actor_role="governor",
                      payload={"state": "given_up", "scope": scope,
                               "episode": episode, "passes": 3,
                               "stepped": "tree", "failures": ["old"]}),
            self.ledger().current_revision(self.conn, "stop", str(scope)))
        return at

    def causes(self):
        return [json.loads(row["payload"]) for row in self.conn.execute(
            "SELECT payload FROM events WHERE entity_type='stop_cause' "
            "ORDER BY seq").fetchall()]

    def test_a_replacement_stop_does_not_drop_an_owed_page(self):
        """The new stop closes; the old episode's page is still delivered."""
        governor = self.governor()
        sid, _lease = self.lane_with_a_queue(governor)
        governor.host.fake.ignore_cancel = True
        governor.writer().settle_seconds = 0.0
        refused = self.refuse_one_comment(governor)
        self.cancel(governor, request_id="stop-old")
        first = self.tick_until(governor, passes=upkeep.STOP_LIMIT)
        self.assertEqual(first.get("state"), "given_up", first)
        self.assertTrue(refused["refused"], "the fixture's page was not refused")
        self.assertEqual(self.pages(governor), [],
                         "the fixture's page was delivered after all")
        # the lane's work ends, and the operator stops the lane again: a second
        # episode, proven quiet on its first pass
        governor.host.fake.finish(sid, "interrupted")
        self.cancel(governor, request_id="stop-new")
        for _round in range(4):
            self.tick(governor)
            if self.pages(governor):
                break
        pages = self.pages(governor)
        self.assertEqual(len(pages), 1,
                         "the earlier episode's owed page was dropped by the "
                         "replacement stop: %s" % (pages,))
        self.assertIn("a prompt is active", pages[0],
                      "the page is not the old episode's: %s" % (pages[0],))

    def test_a_recovered_stop_closes_its_row_and_its_condition(self):
        """The cause ends: a closed row for that episode, the condition closed."""
        governor = self.governor()
        sid, _lease = self.lane_with_a_queue(governor)
        governor.host.fake.ignore_cancel = True
        self.cancel(governor, request_id="stop-recover")
        body = self.tick_until(governor, passes=upkeep.STOP_LIMIT)
        self.assertEqual(body.get("state"), "given_up", body)
        self.assertEqual(len(self.pages(governor)), 1,
                         "the page did not stand before the cause was read")
        # the work of the row ends; a new session of the lane does not count
        governor.host.fake.finish(sid, "interrupted")
        self.lane_with_a_queue(governor, sid="session_new",
                               key=LANE + "/new")
        self.assertEqual(self.causes(), [],
                         "the episode was closed before anything was read")
        arrived = len(governor.host.fake.requests)
        killed = []
        real_end = stop.end
        stop.end = lambda one, **kwargs: killed.append(one) or real_end(one, **kwargs)
        try:
            for _round in range(3):
                self.tick(governor)
                if self.causes():
                    break
        finally:
            stop.end = real_end
        rows = self.causes()
        self.assertEqual(len(rows), 1,
                         "a recovered stop was never closed: %s" % (rows,))
        self.assertEqual(rows[0].get("state"), "closed", rows[0])
        self.assertEqual(killed, [],
                         "the read-back ended a process: %s" % (killed,))
        after = [one["route"] for one in governor.host.fake.requests[arrived:]]
        self.assertEqual([one for one in after if one in ("abort", "cancel")],
                         [], "the read-back aborted or cancelled: %s" % (after,))
        self.assertEqual(self.conditions(governor)[-1:], ["closed"],
                         "the condition of a cured episode is not closed: %s"
                         % (self.conditions(governor),))

    def test_a_row_an_older_build_wrote_is_left_alone(self):
        """No `survivors`, no page and no condition: the old row is not read."""
        governor = self.governor()
        self.lane_with_a_queue(governor, sid="session_legacy")
        self.old_row(LANE)
        self.tick(governor)
        self.tick(governor)
        self.assertEqual(self.pages(governor), [],
                         "an old given-up row was paged: %s"
                         % (self.pages(governor),))
        self.assertEqual(self.conditions(governor), [],
                         "an old given-up row opened a condition: %s"
                         % (self.conditions(governor),))


class Readback(Base):
    """One session's read-back: a failure's code has its own key (r2, defect 6)."""

    def test_a_failed_read_names_its_code_under_its_own_key(self):
        governor = self.governor()
        _sid, _lease = self.lane_with_a_queue(governor)
        blind = "session_blind"
        governor.host.fake.add(blind, ">> " + LANE,
                               metadata={"bvh_lane": LANE})
        self.conn.execute(
            "INSERT INTO sessions(sid, name, state, lane, lease_id) "
            "VALUES(?, ?, 'active', ?, (SELECT lease_id FROM sessions "
            "WHERE lane=? LIMIT 1))", (blind, ">> " + LANE, LANE, LANE))
        self.conn.commit()
        self.unreadable_session(governor, blind)
        self.cancel(governor)
        body = self.tick_until(governor, passes=2)
        row = (body.get("readback") or {}).get(blind)
        self.assertIsInstance(row, dict, body.get("readback"))
        self.assertEqual(row.get("read"), "failed", row)
        self.assertEqual(row.get("code"), ifc.ADAPTER_UNKNOWN, row)
        self.assertNotIn("active", row,
                         "a failed read put its code where the active prompt "
                         "of a readable session goes: %s" % (row,))
        self.assertIn("review-fixture", str(row.get("activity")),
                      "the ledger lost the failed read's own text: %s" % (row,))


class Identity(Base):
    """A recorded number that is now another process is not ended (R24).

    The store's rows are identities: a pid **and** the creation time it had. A
    number whose creation time no longer matches is somebody else's process —
    never this lane's — and the read-back neither ends it nor names it. The
    lease is the other half: a row on another lane's lease is not this tree.
    """

    def test_a_recorded_number_that_is_now_another_process_is_not_ended(self):
        governor = self.governor()
        _sid, lease_id = self.lane_with_a_queue(governor)
        sleeper = subprocess.Popen([sys.executable, "-c", SLEEP])
        self.addCleanup(lambda: (sleeper.kill(), sleeper.wait(10)))
        now = ifc.process_creation_time(sleeper.pid)
        self.assertIsNotNone(now, "the sleeper's creation time cannot be read")
        # one 100-ns tick earlier: the same number, another creation time
        stale = str(int(now) - 1)
        self.conn.execute(
            "INSERT INTO lease_processes(lease_id, pid, created_at, role) "
            "VALUES(?, ?, ?, 'helper')", (lease_id, sleeper.pid, stale))
        self.conn.commit()
        self.cancel(governor)
        body = self.tick_until(governor, passes=2)
        self.assertEqual(body.get("state"), "closed", body)
        self.assertTrue(stop.alive(ifc.ProcessIdentity(sleeper.pid, now)),
                        "a process whose recorded creation time is another's "
                        "was ended: %s" % (body,))
        self.assertEqual(body.get("failures") or [], [], body)

    def test_a_process_recorded_on_another_lane_s_lease_is_not_ended(self):
        governor = self.governor()
        _sid, _lease = self.lane_with_a_queue(governor)
        _other, other_lease = self.lane_with_a_queue(
            governor, lane="s7a/lane-b", sid="session_other")
        helper = subprocess.Popen([sys.executable, "-c", SLEEP])
        self.addCleanup(lambda: (helper.kill(), helper.wait(10)))
        helper_now = ifc.ProcessIdentity(helper.pid,
                                         ifc.process_creation_time(helper.pid))
        self.assertTrue(stop.alive(helper_now), "the helper never started")
        self.conn.execute(
            "INSERT INTO lease_processes(lease_id, pid, created_at, role) "
            "VALUES(?, ?, ?, 'helper')",
            (other_lease, helper_now.pid, helper_now.created_at))
        self.conn.commit()
        self.cancel(governor)
        body = self.tick_until(governor, passes=2)
        self.assertEqual(body.get("state"), "closed", body)
        self.assertTrue(stop.alive(helper_now),
                        "a process recorded on another lane's lease was ended "
                        "by this lane's stop: %s" % (body,))
        self.assertEqual([int(one.get("pid")) for one in
                          body.get("processes_recorded") or ()], [],
                         "the stop read another lane's lease as its own tree: "
                         "%s" % (body,))


class Held(Base):
    """The identity check and the termination are one window (`stop.end`).

    A pid whose creation time was read is the process only while the check and
    the kill are one act: by the time `taskkill` is given a number, Windows may
    have handed it to another process. The handle `stop.end` takes is what makes
    the window: it is opened before the identity is read and closed only after
    the kill has returned, and **no kill happens without it**. This is the order
    of the calls, not a race with the operating system.
    """

    def patch(self, name, value):
        saved = getattr(stop, name, None)
        had = name in vars(stop)
        setattr(stop, name, value)

        def restore():
            if had:
                setattr(stop, name, saved)
            else:
                delattr(stop, name)
        self.addCleanup(restore)

    def test_the_handle_is_held_from_the_check_to_the_end_of_the_kill(self):
        order, calls = [], {"running": 0}
        identity = ifc.ProcessIdentity(
            os.getpid(), ifc.process_creation_time(os.getpid()))
        self.assertTrue(identity.readable, "the fixture has no identity")

        def hold(pid):
            order.append(("hold", pid))
            return "handle-1"

        def release(handle):
            order.append(("release", handle))

        def created(pid):
            order.append(("created", pid))
            return identity.created_at

        def running(pid):
            calls["running"] += 1
            order.append(("running", pid))
            return calls["running"] == 1      # alive first, gone after the kill

        def kill(argv, **kwargs):
            order.append(("kill", argv[-1]))

        self.patch("hold", hold)
        self.patch("release", release)
        self.patch("subprocess", types.SimpleNamespace(run=kill))
        self.assertTrue(stop.end(identity, creation_time=created,
                                 running=running),
                        "a process it killed is not gone")
        self.assertEqual(
            [one[0] for one in order],
            ["hold", "created", "running", "kill", "running", "release"],
            "the handle was not held from the identity check to the end of the "
            "kill: %s" % (order,))
        self.assertEqual(order[0][1], identity.pid, order)
        self.assertEqual(order[-1][1], "handle-1", order)
        self.assertEqual(order[3][1], str(identity.pid), order)

    def test_a_creation_time_that_cannot_be_read_takes_no_handle_and_kills_nothing(self):
        order = []
        self.patch("hold", lambda pid: order.append(("hold", pid)))
        self.patch("subprocess", types.SimpleNamespace(
            run=lambda *a, **k: order.append(("kill", a))))
        self.assertIsNone(stop.end(ifc.ProcessIdentity(os.getpid(), None)))
        self.assertEqual(order, [], "an unreadable identity was acted on: %s"
                         % (order,))

    def test_no_handle_ends_nothing_and_answers_not_ended(self):
        """An acquisition that fails is not a licence to give a number away."""
        identity = ifc.ProcessIdentity(
            os.getpid(), ifc.process_creation_time(os.getpid()))
        self.patch("hold", lambda pid: None)
        self.patch("subprocess", types.SimpleNamespace(
            run=lambda *a, **k: self.fail("a process was killed without a "
                                          "handle: %r" % (a,))))
        self.assertIsNone(stop.end(identity, creation_time=lambda pid: None,
                                   running=lambda pid: True),
                          "an unheld process was answered ended")
        # the same, but the store's own rule proves it gone: that is absence
        self.assertTrue(stop.end(identity, creation_time=lambda pid: None,
                                 running=lambda pid: False),
                        "a process proven gone was answered not ended")

    def test_a_fresh_creation_time_that_cannot_be_read_is_not_gone(self):
        identity = ifc.ProcessIdentity(
            os.getpid(), ifc.process_creation_time(os.getpid()))
        self.patch("hold", lambda pid: "handle-1")
        self.patch("release", lambda handle: None)
        self.patch("subprocess", types.SimpleNamespace(
            run=lambda *a, **k: self.fail("a process was killed on a creation "
                                          "time nobody could read: %r" % (a,))))
        self.assertIsNone(stop.end(identity, creation_time=lambda pid: None,
                                   running=lambda pid: True),
                          "an unreadable creation time was answered gone")


class Delivery(Base):
    """A page the tracker refused is a delivery still owed (GOV-4, LED-4)."""

    def test_a_refused_page_is_delivered_by_a_later_tick_and_one_episode_is_one_page(self):
        """A refused page is retried; the condition stays open while it stands.

        The tracker refuses the comment at give-up. The stop is over, so no
        later pass can owe the page — a later ordinary tick must deliver it, and
        a second one must not post it again while the cause stands; a tick that
        opened no condition because the page was lost is closed by the next
        tick, which would take the standing cause for a cure.

        The fixture does not wait the writer's own settle window (120 s) for a
        write it refused: the window is the writer's, and the retry is the
        stop's.
        """
        governor = self.governor()
        self.lane_with_a_queue(governor)
        governor.host.fake.ignore_cancel = True
        governor.writer().settle_seconds = 0.0
        refused = self.refuse_one_comment(governor)
        self.cancel(governor)
        body = self.tick_until(governor, passes=upkeep.STOP_LIMIT)
        self.assertEqual(body.get("state"), "given_up", body)
        self.assertTrue(refused["refused"],
                        "the fixture's page was never refused")
        self.assertEqual(self.pages(governor), [],
                         "the fixture's page was delivered after all")
        for _round in range(4):
            self.tick(governor)
            if self.pages(governor):
                break
        self.assertEqual(len(self.pages(governor)), 1,
                         "the ticks after the refused page did not deliver it: "
                         "%s" % (self.pages(governor),))
        self.tick(governor)
        self.assertEqual(len(self.pages(governor)), 1,
                         "one stop episode was paged twice: %s"
                         % (self.pages(governor),))
        self.assertNotIn("closed", self.conditions(governor),
                         "an ordinary tick closed the page's condition while "
                         "the cause stands: %s" % (self.conditions(governor),))
        self.assertEqual(self.conditions(governor)[-1:], ["open"],
                         "the page's condition is not open: %s"
                         % (self.conditions(governor),))


if __name__ == "__main__":
    unittest.main()
