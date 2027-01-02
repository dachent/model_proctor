#!/usr/bin/env python3
"""GOV-4's given-up stop, the third round, through the shipped tick.

The outside reader (`read-x-11c.md`) refused the last round of this repair on
five points, and each is a node here:

* the episode that a stop gave up on was closed over a still-running **child**
  of the process its row recorded, and over a process whose creation time could
  not be read — `_cause_standing` asked `stop.alive` and nothing else, where the
  pass asks the whole read-back (`stop.read_tree`),
* one episode's fault reached every other episode of the tick, and an activity
  that is not a word the host enumerates crashed the page,
* numbers a page prints were printed as text when the stored row held text, and
  a single phrase that had to be cut claimed "and 1 more" with nothing more,
* the same session and the same process table were read once per episode,
* a missing **queue** of a session that is there was read as "the session is
  gone" (`gov/stop.py:297`), which is the older defect that also fed closure.

Every case drives the shipped `Governor.run_tick()` over as many ticks as the
stop takes; nothing here calls a helper the tick does not call.

Run: python -m unittest test_gov_stop_cause -v
"""
import json
import sys
import time
import types
import unittest
from pathlib import Path

_HERE = Path(__file__).resolve().parent
if str(_HERE) not in sys.path:
    sys.path.insert(0, str(_HERE))

from gov_kit import GovCase  # noqa: E402

import gov_kit  # noqa: E402
import interfaces as ifc  # noqa: E402
import lease_store  # noqa: E402
import state_service  # noqa: E402
import upkeep  # noqa: E402

LANE = "s7a/lane-a"
SID = "session_tree"


class Base(GovCase):
    """A lane, its sessions and its processes; the names one case shares.

    The same fixtures `test_gov_stop_tree` uses, written here: a test module of
    this suite stands on `gov_kit` alone (`scripts/count_tests.py` refuses a base
    it cannot resolve to a class of this tree).
    """

    def lane_with_a_queue(self, governor, lane=LANE, sid=SID, key=None):
        """One live session of the lane, a running turn and a queued prompt.

        The two prompts are landed in the fake host's own state (`land_prompt`),
        not sent over the loopback wire: a send a starved host drops leaves the
        session without the turn or the queue the cases are about, and no test
        can tell that from the state it meant to make.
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
        """The operator's cancel of one lane, written into the spool."""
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

    def stop_at(self, governor, scope=LANE):
        """The newest stop row's own time: the episode's key's other half."""
        row = self.conn.execute(
            "SELECT at FROM events WHERE entity_type='stop' AND entity_id=? "
            "ORDER BY seq DESC LIMIT 1", (scope,)).fetchone()
        return row[0] if row is not None else None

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


class Kit(Base):
    """The fixtures of this round, over `test_gov_stop_tree`'s own."""

    #: Two numbers no process on the machine has: the store recorded them, and
    #: the fixture's own reads answer for them, so the case is the governor's
    #: rule and not a race with the operating system. They sit at the top of the
    #: range: the process table under them is the machine's own, and a small
    #: number (4104) can be a real process there, with real children.
    ROOT = 4294967280
    CHILD = 4294967284

    def lane_quiet(self, governor, lane=LANE, sid=SID):
        """One live session of the lane with nothing running in it."""
        governor.host.fake.add(sid, ">> " + lane, metadata={"bvh_lane": lane})
        lease = governor.leases().acquire(
            "session", lane + "/stop", "governor/" + lane,
            (ifc.ProcessIdentity.current(),), 3600)
        governor.leases().acquire_slot(lane, sid, None, 3600, lease.lease_id)
        self.conn.execute(
            "INSERT INTO sessions(sid, name, state, lane, lease_id) "
            "VALUES(?, ?, 'active', ?, ?)",
            (sid, ">> " + lane, lane, lease.lease_id))
        self.conn.commit()
        return sid, lease.lease_id

    def restore_reads(self):
        """The reads a fixture replaced, put back when the case ends."""
        saved = {"created": ifc.process_creation_time,
                 "running": lease_store._running,
                 "table": lease_store._process_table}
        self.addCleanup(lambda: (setattr(ifc, "process_creation_time",
                                         saved["created"]),
                                 setattr(lease_store, "_running",
                                         saved["running"]),
                                 setattr(lease_store, "_process_table",
                                         saved["table"])))
        return saved

    def recorded_tree(self, lease_id, *, made, runs, child=False):
        """The numbers recorded on the lease, and the reads that see them.

        `made` is the creation time each number answers and `runs` whether it
        is still running; every other number is read for real. With `child` the
        store's process table puts `CHILD` under `ROOT`.
        """
        saved = self.restore_reads()

        def creation(pid, *args, **kwargs):
            if int(pid) in made:
                return made[int(pid)]
            return saved["created"](pid, *args, **kwargs)

        def running(pid, *args, **kwargs):
            if int(pid) in runs:
                return runs[int(pid)]
            return saved["running"](pid, *args, **kwargs)

        def table(*args, **kwargs):
            out = dict(saved["table"](*args, **kwargs) or {})
            if child:
                out[self.CHILD] = self.ROOT
            return out

        ifc.process_creation_time = creation
        lease_store._running = running
        lease_store._process_table = table
        self.conn.execute(
            "INSERT INTO lease_processes(lease_id, pid, created_at, role) "
            "VALUES(?, ?, ?, 'helper')",
            (lease_id, self.ROOT, made[self.ROOT]))
        self.conn.commit()

    def tick_later(self, governor, seconds=1.1):
        """A tick with an `at` of its own: a tick's time is its identity here."""
        time.sleep(seconds)
        return self.tick(governor)

    def tick_until_body(self, governor, passes, scope=LANE, seconds=120.0):
        """Tick until the stop has taken `passes` steps; every report kept."""
        reports, body = [], {}
        deadline = time.monotonic() + seconds
        while True:
            reports.append(self.tick(governor))
            body = self.stop_body(governor, scope=scope) or {}
            if int(body.get("passes") or 0) >= passes:
                return body, reports
            left = deadline - time.monotonic()
            if left <= 0:
                self.fail("the stop took %s of %d passes: %s"
                          % (body.get("passes"), passes, body))
            time.sleep(min(2.0, left))

    def text_of(self, page):
        """A page's text: its body without the key line the adapter appends."""
        return page.rsplit("\n", 1)[0]

    def refusals(self, reports):
        """The stops stage's own refusals across a run of ticks."""
        return [report.stops for report in reports
                if isinstance(report.stops, dict)
                and report.stops.get("state") == "refused"]

    def causes(self):
        """The episodes' own closed rows, oldest first."""
        return [json.loads(row["payload"]) for row in self.conn.execute(
            "SELECT payload FROM events WHERE entity_type='stop_cause' "
            "ORDER BY seq").fetchall()]

    def given_up(self, governor, lease_id, *, made, runs, child=False):
        """A stop whose only survivors are the numbers the fixture recorded."""
        self.recorded_tree(lease_id, made=made, runs=runs, child=child)
        self.cancel(governor)
        body = self.tick_until(governor, passes=upkeep.STOP_LIMIT)
        self.assertEqual(body.get("state"), "given_up",
                         "the fixture's stop was proven quiet: %s" % (body,))
        self.assertEqual(len(self.pages(governor)), 1,
                         "the unproven stop did not page: %s"
                         % (body.get("failures"),))
        return body


class Cause(Kit):
    """An episode closes only when the whole read-back is quiet.

    The pass asks `stop.read_tree` — the sessions the row named and the
    processes it recorded, with their descendants, an unreadable creation time
    counting as alive — and the closure asks the same question over the same
    row. `[]` is the only quiet answer; anything else keeps the episode open
    and is named, never killed.
    """

    def test_a_child_of_a_recorded_process_keeps_the_cause_open(self):
        """The root is provably gone; its child is not."""
        governor = self.governor()
        _sid, lease_id = self.lane_quiet(governor)
        runs = {self.ROOT: False, self.CHILD: True}
        body = self.given_up(governor, lease_id,
                             made={self.ROOT: "133000000000000000"},
                             runs=runs, child=True)
        named = [str(one) for one in body.get("failures") or ()]
        self.assertTrue([one for one in named if str(self.CHILD) in one],
                        "the row does not name the child that survived: %s"
                        % (named,))
        self.assertEqual(self.causes(), [],
                         "the episode was closed before anything was read: %s"
                         % (self.causes(),))
        for _round in range(3):
            self.tick_later(governor)
        self.assertEqual(self.causes(), [],
                         "the episode was closed while a child of the recorded "
                         "process was still running: %s" % (self.causes(),))
        # the child ends too: the same read-back is now empty and the episode
        # gets its closed row — the closure is not merely disabled
        runs[self.CHILD] = False
        for _round in range(3):
            self.tick_later(governor)
            if self.causes():
                break
        self.assertEqual(len(self.causes()), 1,
                         "a cause the read-back proved quiet was never closed: "
                         "%s" % (self.causes(),))

    def test_a_process_whose_creation_time_cannot_be_read_keeps_the_cause_open(
            self):
        """The recorded number cannot be told from another process's."""
        governor = self.governor()
        _sid, lease_id = self.lane_quiet(governor)
        runs = {self.ROOT: True}
        body = self.given_up(governor, lease_id, made={self.ROOT: None},
                             runs=runs)
        named = [str(one) for one in body.get("failures") or ()]
        self.assertTrue([one for one in named if "cannot be read" in one],
                        "the row does not name the process it could not "
                        "identify: %s" % (named,))
        report = None
        for _round in range(3):
            report = self.tick_later(governor)
        self.assertEqual(self.causes(), [],
                         "the episode was closed while a process whose "
                         "creation time cannot be read was still running: %s"
                         % (self.causes(),))
        faults = [one for one in (report.stops or {}).get("faults") or ()
                  if isinstance(one, dict)]
        self.assertEqual([one.get("scope") for one in faults], [LANE],
                         "a process nobody can identify is not a fault of the "
                         "sweep: %s" % (report.stops,))
        self.assertEqual(faults[0].get("code"), ifc.ADAPTER_UNKNOWN,
                         "the fault carries no word the interfaces name: %s"
                         % (faults[0],))
        runs[self.ROOT] = False
        for _round in range(3):
            self.tick_later(governor)
            if self.causes():
                break
        self.assertEqual(len(self.causes()), 1,
                         "a cause the read-back proved quiet was never closed: "
                         "%s" % (self.causes(),))


class Faults(Kit):
    """One episode's fault is that episode's; an activity is a word or "unknown".

    `stops()` walked the owed episodes with no boundary of its own, so a page
    the writer could not build, or an activity the host answered with a value
    that is not a string, ended the whole sweep: the tick recorded one refusal
    and the other episodes' owed pages were never asked for (`read-x-11c.md`,
    defect 2).
    """

    def list_activity(self, governor, sid):
        """The host's answer for one session carries a value that is not a word."""
        real = governor.host.session

        def session(one, **kwargs):
            record = real(one, **kwargs)
            if one != sid:
                return record
            return types.SimpleNamespace(
                activity=["a turn"], last_turn_outcome=None,
                metadata=getattr(record, "metadata", {}))

        governor.host.session = session
        self.addCleanup(lambda: setattr(governor.host, "session", real))

    def explode_once(self, governor, code="stop_unproven"):
        """The page writer raises a type nobody listed, on the first stop page."""
        real = governor._page
        state = {"raised": 0}

        def page(what, digest, body, report, *, at=None, parts=None):
            if what == code and not state["raised"]:
                state["raised"] = 1
                raise RuntimeError("the page writer exploded")
            return real(what, digest, body, report, at=at, parts=parts)

        governor._page = page
        self.addCleanup(lambda: setattr(governor, "_page", real))
        return state

    def test_an_activity_that_is_not_a_word_is_unknown(self):
        """A value nobody enumerated is printed as "unknown", not raised through."""
        governor = self.governor()
        sid, _lease = self.lane_with_a_queue(governor)
        governor.host.fake.ignore_cancel = True
        self.list_activity(governor, sid)
        self.cancel(governor)
        body, reports = self.tick_until_body(governor, upkeep.STOP_LIMIT)
        self.assertEqual(body.get("state"), "given_up", body)
        self.assertEqual(self.refusals(reports), [],
                         "an activity that is not a word stopped the stop's whole "
                         "sweep: %s" % (self.refusals(reports),))
        pages = self.pages(governor)
        self.assertEqual(len(pages), 1,
                         "the unproven stop was paged %d times: %s"
                         % (len(pages), body.get("failures")))
        text = self.text_of(pages[0])
        self.assertIn("activity unknown", text,
                      "the page does not say the activity is unknown: %s"
                      % (text,))
        self.assertNotIn("a turn", text,
                         "the page prints a value the governor did not "
                         "enumerate: %s" % (text,))

    def test_one_episode_s_fault_does_not_stop_another(self):
        """The writer explodes on one episode; the other's owed page is delivered."""
        governor = self.governor()
        self.lane_with_a_queue(governor)
        governor.host.fake.ignore_cancel = True
        self.cancel(governor, request_id="stop-a")
        first = self.tick_until(governor, passes=upkeep.STOP_LIMIT)
        self.assertEqual(first.get("state"), "given_up", first)
        self.assertEqual(len(self.pages(governor)), 1,
                         "the first episode did not page: %s" % (first,))
        # a second lane gives up while the tracker refuses its page: its page is
        # owed, and the first episode's is the one that will explode
        other = "s7a/lane-b"
        self.lane_with_a_queue(governor, lane=other, sid="session_other")
        governor.writer().settle_seconds = 0.0
        self.refuse_one_comment(governor)
        self.cancel(governor, lane=other, request_id="stop-b")
        second = self.tick_until(governor, passes=upkeep.STOP_LIMIT, scope=other)
        self.assertEqual(second.get("state"), "given_up", second)
        self.assertEqual(len(self.pages(governor)), 1,
                         "the refused page was delivered after all: %s"
                         % (self.pages(governor),))
        self.explode_once(governor)
        report = self.tick_later(governor)
        stops = report.stops if isinstance(report.stops, dict) else {}
        self.assertNotEqual(stops.get("state"), "refused",
                            "one episode's fault refused the whole sweep: %s"
                            % (stops,))
        faults = [one for one in stops.get("faults") or ()
                  if isinstance(one, dict)]
        self.assertEqual([one.get("scope") for one in faults], [LANE],
                         "the fault is not named, once, for its own episode: %s"
                         % (stops,))
        self.assertIn("the page writer exploded",
                      " ".join(str(one.get("detail")) for one in faults),
                      "the fault is not named by what it was: %s" % (faults,))
        self.assertEqual(len(self.pages(governor)), 2,
                         "the fault of one episode dropped another's owed page: "
                         "%s" % (self.pages(governor),))
        self.assertEqual(self.causes(), [],
                         "the episode whose page could not be built was closed: "
                         "%s" % (self.causes(),))
        # the tick after: nothing twice, nothing withdrawn
        again = self.tick_later(governor)
        self.assertEqual(len(self.pages(governor)), 2,
                         "a later tick posted a page twice or withdrew one: %s"
                         % (self.pages(governor),))
        self.assertEqual([one for one in (again.stops or {}).get("faults") or ()],
                         [], "a fault that did not recur was reported again: %s"
                         % (again.stops,))
        self.assertEqual(self.causes(), [],
                         "a later tick closed an episode whose page stands: %s"
                         % (self.causes(),))


class PageNumbers(Kit):
    """A page prints a number as a number, or says "unknown".

    A page is built from the row that a stop gave up on, and a replayed row is
    the one place a stored field is not one the pass built: a pid, a descendant's
    root and a queue's count are printed only when they are integers, and a
    single phrase that had to be cut does not claim a phrase that does not exist
    (`read-x-11c.md`, defect 3).
    """

    def replay(self, scope=LANE, at="2026-01-01T00:00:00Z", survivors=(),
               episode="cancel:replayed"):
        """A given-up row of this build's shape, as a stored one is read back."""
        import ledger as ledger_module
        body = {"state": "given_up", "scope": scope, "why": "a replayed row",
                "episode": episode, "passes": upkeep.STOP_LIMIT,
                "stepped": "tree", "sessions_named": [],
                "survivors": [dict(one) for one in survivors],
                "failures": ["a replayed row"]}
        ledger = ledger_module.Ledger(conn=self.conn)
        ledger.append(
            self.conn,
            ifc.Event(event_id="stop:%s:%s:given_up" % (scope, at),
                      kind="state", entity_type="stop", entity_id=str(scope),
                      at=at, actor="governor", actor_role="governor",
                      payload=body),
            ledger.current_revision(self.conn, "stop", str(scope)))

    def replayed_page(self, governor, survivors):
        """The page one replayed row is paged with."""
        self.replay(survivors=survivors)
        self.tick(governor)
        pages = self.pages(governor)
        self.assertEqual(len(pages), 1,
                         "the replayed episode was paged %d times: %s"
                         % (len(pages), pages))
        return self.text_of(pages[0])

    def test_a_stored_pid_root_or_count_that_is_not_a_number_is_not_printed(self):
        """Text where a number goes is not a number: the page says "unknown"."""
        governor = self.governor()
        text = self.replayed_page(governor, [
            {"kind": "process", "pid": "x8"},
            {"kind": "descendant", "pid": "x9", "root": "y9"},
            {"kind": "unreadable", "pid": "xA"},
            {"kind": "session", "sid": "session_q", "activity": "idle",
             "why": "queued", "queued": "several"},
        ])
        for one in ("x8", "x9", "y9", "xA", "several"):
            self.assertNotIn(one, text,
                             "the page prints %r, which is not a number the row "
                             "proved: %s" % (one, text))
        self.assertIn("unknown", text,
                      "the page does not say a value it cannot print is "
                      "unknown: %s" % (text,))
        self.assertNotIn("more", text,
                         "the page counts what it left out of a page that left "
                         "nothing out: %s" % (text,))

    def test_a_single_phrase_that_had_to_be_cut_does_not_claim_one_more(self):
        """One phrase over the cap: it is cut, and no phrase is claimed beside it.

        The cap is a bound, not a behaviour, and with the values a page may
        print one phrase never reaches 400 characters: the fixture lowers the
        bound so that a first phrase has to be cut at all.
        """
        saved = upkeep.PAGE_TEXT_MAX
        upkeep.PAGE_TEXT_MAX = 100
        self.addCleanup(lambda: setattr(upkeep, "PAGE_TEXT_MAX", saved))
        text = self.replayed_page(self.governor(), [
            {"kind": "session", "sid": "s" * 64, "activity": "idle",
             "why": "queued", "queued": 3},
        ])
        self.assertNotIn("more", text,
                         "a page whose one phrase was cut claims a phrase it does "
                         "not have: %s" % (text,))
        self.assertTrue(text.startswith("The governor could not prove that "),
                        "the cut dropped the phrase it was showing: %s" % (text,))
        self.assertLessEqual(len(text), upkeep.PAGE_TEXT_MAX,
                             "the text is %d characters, over its cap: %s"
                             % (len(text), text[:120]))


class OneRead(Kit):
    """One tick reads a session, and the process table, once (`read-x-11c.md` 5).

    Every owed episode asks the same two questions of its row's sessions, and a
    lane's episodes share a session: the answers are one tick's, taken once and
    used by every episode that names them.
    """

    def two_episodes(self, governor):
        """Two given-up episodes of one lane, both pages delivered."""
        self.lane_with_a_queue(governor)
        governor.host.fake.ignore_cancel = True
        for request in ("stop-1", "stop-2"):
            self.cancel(governor, request_id=request)
            body = self.tick_until(governor, passes=upkeep.STOP_LIMIT)
            self.assertEqual(body.get("state"), "given_up", body)
        self.assertEqual(len(self.pages(governor)), 2,
                         "the two episodes did not page: %s"
                         % (self.pages(governor),))

    def count_reads(self, governor):
        """Count what the stops stage reads: each session, and the table."""
        counts = {"session": 0, "prompts": 0, "table": 0}
        taken = dict(counts)
        saved = {"session": governor.host.session,
                 "prompts": governor.host.prompts,
                 "table": lease_store._process_table,
                 "stops": upkeep.stops}

        def session(one, **kwargs):
            counts["session"] += 1
            return saved["session"](one, **kwargs)

        def prompts(one, **kwargs):
            counts["prompts"] += 1
            return saved["prompts"](one, **kwargs)

        def table(*args, **kwargs):
            counts["table"] += 1
            return saved["table"](*args, **kwargs)

        def stops(each, report=None, at=None):
            for key in counts:
                counts[key] = 0
            try:
                return saved["stops"](each, report=report, at=at)
            finally:
                # the tick's later stages read the host too: this stage's own
                # reads are what is counted
                taken.update(counts)

        governor.host.session = session
        governor.host.prompts = prompts
        lease_store._process_table = table
        upkeep.stops = stops

        def restore():
            governor.host.session = saved["session"]
            governor.host.prompts = saved["prompts"]
            lease_store._process_table = saved["table"]
            upkeep.stops = saved["stops"]
        self.addCleanup(restore)
        return taken

    def test_one_tick_reads_the_session_and_the_table_once(self):
        """Two episodes name one session; the tick reads it once."""
        governor = self.governor()
        self.two_episodes(governor)
        counts = self.count_reads(governor)
        report = self.tick_later(governor)
        self.assertEqual(len(self.pages(governor)), 2,
                         "the counting tick posted a page again: %s"
                         % (self.pages(governor),))
        self.assertEqual(counts, {"session": 1, "prompts": 1, "table": 1},
                         "two episodes naming one session read it %s times: %s"
                         % (counts, report.stops))


class MissingQueue(Kit):
    """Only the session read may say the session is gone (`gov/stop.py:297`).

    The two reads shared one missing-key handler, so a host that answered "no
    such queue" for a session it had just described was read as a session that
    is gone: the stop read the lane as quiet and closed it over a queue it never
    saw (`read-x-11c.md`, the older defect; it also fed the closure).
    """

    def missing_queue(self, governor, sid):
        """The host has the session and answers no such queue for it."""
        real = governor.host.prompts

        def prompts(one, **kwargs):
            if one == sid:
                raise ifc.InterfaceRefused("Host", "prompts",
                                          ifc.KEY_LOOKUP_MISSING,
                                          "no such queue")
            return real(one, **kwargs)

        governor.host.prompts = prompts
        self.addCleanup(lambda: setattr(governor.host, "prompts", real))

    def local_session(self, governor, sid, activity="turn"):
        """The host's answer for one session, from the fixture: no wire at all.

        The case is about how a **queue's** missing key is read. The session's
        own answer is the fixture's, so a loopback call the host drops cannot
        make the session read — rather than the queue's — the failure measured.
        """
        real = governor.host.session
        record = types.SimpleNamespace(activity=activity, last_turn_outcome=None,
                                       metadata={"bvh_lane": LANE})

        def session(one, **kwargs):
            if one == sid:
                return record
            return real(one, **kwargs)

        governor.host.session = session
        self.addCleanup(lambda: setattr(governor.host, "session", real))

    def test_a_missing_queue_of_a_session_that_is_there_is_a_failed_read(self):
        """The session answers; its queue does not. The stop is not quiet."""
        governor = self.governor()
        sid, _lease = self.lane_with_a_queue(governor)
        governor.host.fake.ignore_cancel = True
        self.local_session(governor, sid)
        self.missing_queue(governor, sid)
        self.cancel(governor)
        first = self.tick_until(governor, passes=1)
        self.assertNotEqual(first.get("state"), "closed",
                            "a missing queue was read as a session that is gone: "
                            "%s" % (first,))
        body = self.tick_until(governor, passes=upkeep.STOP_LIMIT)
        self.assertEqual(body.get("state"), "given_up", body)
        row = (body.get("readback") or {}).get(sid) or {}
        self.assertEqual(row.get("read"), "failed", row)
        self.assertEqual(row.get("code"), ifc.KEY_LOOKUP_MISSING, row)
        pages = self.pages(governor)
        self.assertEqual(len(pages), 1,
                         "the unproven stop was paged %d times: %s"
                         % (len(pages), body.get("failures")))
        self.assertIn(ifc.KEY_LOOKUP_MISSING, self.text_of(pages[0]),
                      "the page does not name the failed read's code: %s"
                      % (self.text_of(pages[0]),))


class Standing(Kit):
    """A page stands once any occurrence of the episode's key has its receipt.

    A condition that closed and came back (a tick without the page ticket, then
    delivery) pages under its next occurrence (`pages.key_for`). Asking only for
    the first occurrence's key reads that receipt as no receipt, so the episode
    is never closed and the page is never sent again: one comment, no closure,
    for ever (`read-x-11d.md`, "This change" 1).
    """

    def test_a_page_that_stood_at_its_second_occurrence_still_closes(self):
        """Refused first delivery, one tick without the ticket, then the cause ends."""
        governor = self.governor()
        sid, _lease = self.lane_with_a_queue(governor)
        governor.host.fake.ignore_cancel = True
        governor.writer().settle_seconds = 0.0
        refused = self.refuse_one_comment(governor)
        self.cancel(governor)
        body = self.tick_until(governor, passes=upkeep.STOP_LIMIT)
        self.assertEqual(body.get("state"), "given_up", body)
        self.assertTrue(refused["refused"],
                        "the fixture's first page was never refused")
        self.assertEqual(self.pages(governor), [],
                         "the refused page was delivered after all")
        # one tick with the optional page ticket unset: the page is not asked
        # for, so the ordinary clear closes the condition it stands for
        ticket = governor.page_ticket
        governor.page_ticket = None
        self.tick_later(governor)
        governor.page_ticket = ticket
        for _round in range(4):
            self.tick_later(governor)
            if self.pages(governor):
                break
        self.assertEqual(len(self.pages(governor)), 1,
                         "the episode's page was never delivered: %s"
                         % (self.pages(governor),))
        # the work of the lane ends: only the cause read can keep it open
        governor.host.fake.finish(sid)
        governor.host.fake.finish(sid)
        for _round in range(4):
            self.tick_later(governor)
            if self.causes():
                break
        self.assertEqual(len(self.pages(governor)), 1,
                         "one episode was paged twice: %s"
                         % (self.pages(governor),))
        self.assertEqual(len(self.causes()), 1,
                         "an episode whose page stood at its second occurrence "
                         "was never closed: %s" % (self.causes(),))


class SameSecond(Kit):
    """The tick's own run remembers its page, never the clock.

    "Already tried this tick" was read off a stored timestamp, and a later tick
    carrying the same UTC second is a different tick: the episode was skipped,
    the ordinary clear closed its condition, and the next reading opened the
    next occurrence and sent a second comment for one episode
    (`read-x-11d.md`, "This change" 2).
    """

    def test_a_tick_sharing_the_give_up_s_second_is_a_tick_of_its_own(self):
        """The next tick is at the give-up's own second: one page, one condition."""
        governor = self.governor()
        self.lane_with_a_queue(governor)
        governor.host.fake.ignore_cancel = True
        self.cancel(governor)
        body = self.tick_until(governor, passes=upkeep.STOP_LIMIT)
        self.assertEqual(body.get("state"), "given_up", body)
        self.assertEqual(len(self.pages(governor)), 1,
                         "the stop did not page: %s" % (body.get("failures"),))
        self.assertEqual(self.conditions(governor), ["open"],
                         "the page's condition is not open: %s"
                         % (self.conditions(governor),))
        second = self.stop_at(governor)
        self.assertTrue(second, "the stop's own row carries no time")
        clock = governor._clock
        governor._clock = lambda at=None: second
        try:
            self.tick(governor)
        finally:
            governor._clock = clock
        self.assertNotIn("closed", self.conditions(governor),
                         "a second tick in the give-up's own second closed the "
                         "condition its page stands for: %s"
                         % (self.conditions(governor),))
        self.assertEqual(len(self.pages(governor)), 1,
                         "a second tick in the give-up's own second paged again: "
                         "%s" % (self.pages(governor),))
        # the ticks after it, at times of their own
        for _round in range(2):
            self.tick_later(governor)
        self.assertEqual(len(self.pages(governor)), 1,
                         "one episode was paged twice: %s"
                         % (self.pages(governor),))
        self.assertNotIn("closed", self.conditions(governor),
                         "the condition closed while the cause stands: %s"
                         % (self.conditions(governor),))


class RecoveryRead(Kit):
    """A recovery read that failed is the sweep's own fault, named once a tick.

    `_cause_standing` answers facts and the sweep read them as a boolean, so an
    episode held open by a read that failed (or by a process nobody can
    identify) stood there silently: no code, no episode, no fault
    (`read-x-11d.md`, "This change" 3).
    """

    def test_a_failed_recovery_read_is_named_and_the_cause_survives_it(self):
        """The queue read fails once; the fault says so and the episode stays open."""
        governor = self.governor()
        sid, _lease = self.lane_with_a_queue(governor)
        governor.host.fake.ignore_cancel = True
        self.cancel(governor)
        body = self.tick_until(governor, passes=upkeep.STOP_LIMIT)
        self.assertEqual(body.get("state"), "given_up", body)
        self.assertEqual(len(self.pages(governor)), 1,
                         "the stop did not page: %s" % (body.get("failures"),))
        fake = governor.host.fake
        fake.error = (50001, "the queue is unavailable")
        fake.error_on = "prompts"
        report = self.tick_later(governor)
        stops = report.stops if isinstance(report.stops, dict) else {}
        faults = [one for one in stops.get("faults") or ()
                  if isinstance(one, dict)]
        self.assertEqual([one.get("scope") for one in faults], [LANE],
                         "a failed recovery read was named nowhere: %s"
                         % (stops,))
        self.assertIn(faults[0].get("code"), ifc.CODES,
                      "the fault's code is not one the interfaces name: %s"
                      % (faults[0],))
        self.assertIn(sid, str(faults[0].get("detail")),
                      "the fault does not say which session could not be read: "
                      "%s" % (faults[0],))
        self.assertEqual(self.causes(), [],
                         "an episode was closed on a read that failed: %s"
                         % (self.causes(),))
        self.assertEqual(len(self.pages(governor)), 1,
                         "the failed read paged the episode again: %s"
                         % (self.pages(governor),))
        # the read is healthy again and the work ends: the same episode closes
        fake.finish(sid)
        fake.finish(sid)
        for _round in range(4):
            self.tick_later(governor)
            if self.causes():
                break
        self.assertEqual(len(self.causes()), 1,
                         "the episode never closed on a healthy read: %s"
                         % (self.causes(),))


if __name__ == "__main__":
    unittest.main()
