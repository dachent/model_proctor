#!/usr/bin/env python3
"""GOV-2 watches and stalls, third pass (S4-O31): one place decides `state(lane)`.

Every node here runs the real `Governor.tick()`; the table in `CaseTable` is the
whole truth table the clause names — dependency x watch x text x hold — and each
finding of the independent review (part P) has its own node beside it:

* a child of a child, as a process (the wrapper exited) and as a session;
* a stall hold that stands while ITS dependency is open and falls by itself when
  it closes, and a release that is not an ended turn;
* a question, a claim or empty text that no longer short-circuits the dependency
  and the watch;
* a due watch that does not wake a held lane (it is spent and named), and
  dependency resumes counted per lane with GOV-3's limit;
* a process id WITH its creation time, and every lease of the session;
* a watch only from the session it belongs to, open, the newest replacing the
  older; a watch row without an id spent by its event;
* a crash between the record and the wake, and between a watch's reason and its
  spend: the second tick answers once, and nothing is withdrawn.

Run: python -m unittest discover -s packages/arguspilot/tests -p "test_o31_state.py" -v
"""
import itertools
import json
import subprocess
import sys
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

_HERE = Path(__file__).resolve().parent
_PKG = _HERE.parent
_REPO = _PKG.parents[1]
for _path in (_HERE, _PKG, str(_PKG / "gov"), str(_REPO / "core"),
              str(_REPO / "core" / "tests")):
    if str(_path) not in sys.path:
        sys.path.insert(0, str(_path))

import adapter_doubles  # noqa: E402
import gov_kit  # noqa: E402
import interfaces as ifc  # noqa: E402
import ops  # noqa: E402
import state_service  # noqa: E402
from gov_kit import GovCase  # noqa: E402

LANE = "s7a/lane-a"
LANE_B = "s7a/lane-b"
TICKET = adapter_doubles.TICKET
OTHER_TICKET = "PROJ-2"
NORMAL = "I passed it on; the child carries it."
QUESTION = "Child started; the watch is armed. Shall I wait?"
CLAIM = "All the tests passed and everything is complete and done."
#: Ids a fixture makes come from a counter of the process, never from the clock:
#: GitHub's Windows clock is coarse, and two calls in one tick get one number.
_IDS = itertools.count(1)
EMPTY = ""


class Base(GovCase):
    def start_lane(self, **over):
        governor = self.governor(**over)
        report = self.tick(governor)
        for one in report.dispatch.get("started") or ():
            if one.get("lane") == LANE:
                return governor, one["session_id"]
        raise AssertionError("the lane did not start: %s" % (report.dispatch,))

    def start_two(self):
        other = dict(gov_kit.TARGET)
        other.update(key="t-2", lane=LANE_B, tracker_ticket=OTHER_TICKET,
                     selection={"keys": [OTHER_TICKET]})
        governor = self.governor(targets=[dict(gov_kit.TARGET), other])
        report = self.tick(governor)
        sids = {one["lane"]: one["session_id"]
                for one in report.dispatch.get("started") or ()}
        self.assertIn(LANE, sids, report.dispatch)
        self.assertIn(LANE_B, sids, report.dispatch)
        return governor, sids

    def open_child(self, governor, parent_sid, sid, state="active", lane=LANE):
        conn = governor.store().connection()
        conn.execute("INSERT INTO sessions(sid, name, lane, parent_sid, state) "
                     "VALUES(?, ?, ?, ?, ?)",
                     (sid, ">> " + lane, lane, parent_sid, state))
        conn.commit()

    def close_child(self, governor, sid, state="closed"):
        conn = governor.store().connection()
        conn.execute("UPDATE sessions SET state=? WHERE sid=?", (state, sid))
        conn.commit()

    def last_turn_id(self, governor, sid):
        turns = list(governor.host.turns(sid) or ())
        return None if not turns else str(turns[-1].get("turn_id")
                                         or turns[-1].get("ordinal") or "")

    def _hold(self, governor, kind, turn_id=None):
        """A hold on its row: GOV-3's reason for a turn, or the owner's own."""
        if kind == "gov3":
            import reasons as reasons_module
            extra = {"turn_id": turn_id} if turn_id else None
            reasons_module.hold(governor.store(), self.conn, LANE,
                                "provider:test:held", "a GOV-3 limit",
                                extra=extra)
        elif kind == "owner":
            governor.register().place_hold(
                LANE, "a rule", "github:comment:%d" % next(_IDS),
                (ifc.HoldPredicate("ticket_status", ticket_key=TICKET,
                                   ticket_state="DONE"),))

    def child_state(self, governor, sid):
        row = governor.store().connection().execute(
            "SELECT state FROM sessions WHERE sid=?", (sid,)).fetchone()
        return None if row is None else row["state"]

    def end_turn(self, governor, sid, text=NORMAL):
        fake = governor.host.fake
        one = fake.sessions[sid]
        fake.finish(sid, "completed")
        fake._prompt(one, "p-%d" % next(_IDS),
                     {"content": [{"type": "text", "text": text}]})
        fake.finish(sid, "completed")

    def tick_empty(self, governor, sid):
        """One tick whose host shows the last turn with no items at all (empty)."""
        real = governor.host.turns

        def no_text(session, *args, **kwargs):
            turns = list(real(session, *args, **kwargs))
            return [dict(turns[-1], items=[])] if turns else turns

        governor.host.turns = no_text
        try:
            return self.tick(governor)
        finally:
            governor.host.turns = real

    def last_effect(self, report, lane=LANE):
        found = [row for row in (report.turns or {}).get("turns") or ()
                 if row.get("lane") == lane and row.get("effect")]
        return found[-1]["effect"] if found else None

    def woken(self, report, lane=None):
        return [str(one.get("reason_id"))
                for one in (report.dispatch or {}).get("woken") or ()
                if lane is None or one.get("lane") == lane]

    def decision_row(self, report, lane=LANE):
        """The dispatch's own row for this lane, whichever list it landed in."""
        body = report.dispatch or {}
        for key in ("started", "woken", "running", "ready", "refused",
                    "no_start"):
            for one in body.get(key) or ():
                if isinstance(one, dict) and one.get("lane") == lane:
                    return one
        return None

    def no_start(self, report, lane=LANE):
        for one in (report.dispatch or {}).get("no_start") or ():
            if one.get("lane") == lane:
                return one
        return None

    def reasons(self, lane=LANE):
        out = []
        for row in gov_kit.events(self.conn, "wake_reason"):
            if str(row["entity_id"]) != lane:
                continue
            try:
                body = json.loads(row["payload"] or "{}")
            except ValueError:
                continue
            if isinstance(body, dict):
                out.append(body)
        return out

    def held_ids(self, lane=LANE):
        import reasons as reasons_module
        return [str(one.get("reason_id"))
                for one in reasons_module.held(self.conn, lane)]

    def dependency_reasons(self, lane=LANE):
        return [row for row in self.reasons(lane)
                if row.get("kind") == "turn_ended"
                and str(row.get("reason_id") or "").startswith("dependency:")]

    def arm(self, governor, watch_id, deadline):
        """A watch on its row: the verb refuses a past deadline, the store does not."""
        import reasons as reasons_module
        return reasons_module.arm_watch(governor.store(), self.conn, LANE,
                                        watch_id, deadline)

    def watch_state(self, watch_id, lane=LANE):
        state = None
        for row in gov_kit.events(self.conn, "watch"):
            if str(row["entity_id"]) != lane:
                continue
            body = json.loads(row["payload"] or "{}")
            if body.get("watch_id") == watch_id:
                state = body.get("state")
        return state

    def submit_watch(self, sid, payload):
        return ops.submit(str(self.roots.state), "watch", sid=sid,
                          spool_root=str(self.roots.spool), payload=payload)

    def answer(self, sid, request):
        return state_service.read_answer(Path(self.roots.spool), sid,
                                         request["request_id"])

    def watch(self, governor, sid, payload):
        request = self.submit_watch(sid, payload)
        report = self.tick(governor)
        return report, self.answer(sid, request)

    @staticmethod
    def stamp(seconds=0):
        moment = datetime.now(timezone.utc) + timedelta(seconds=seconds)
        return moment.strftime("%Y-%m-%dT%H:%M:%SZ")

    def wire(self, sid, rows):
        """A session's wire log and its marker, where the scan reads them."""
        folder = Path(self.roots.state) / "ended"
        folder.mkdir(parents=True, exist_ok=True)
        log = Path(self.roots.tmp) / ("wire-%s.jsonl" % sid)
        log.write_text("\n".join(json.dumps(row) for row in rows) + "\n",
                       encoding="utf-8")
        (folder / ("%s.json" % sid)).write_text(
            json.dumps({"sid": sid, "log": str(log), "trace": str(log)}),
            encoding="utf-8")

    def child_process(self, governor, sid, role="child", created=True):
        """A real live child process recorded on the lane's current lease."""
        row = self.conn.execute("SELECT lease_id FROM sessions WHERE sid=?",
                                (sid,)).fetchone()
        self.assertTrue(row is not None and row["lease_id"],
                        "the lane's session names no lease")
        child = subprocess.Popen(
            [sys.executable, "-c", "import time\ntime.sleep(120)"],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.addCleanup(lambda: (child.kill(), child.wait(timeout=30)))
        stamp = ifc.process_creation_time(child.pid) if created else None
        self.assertIsNotNone(stamp or not created,
                             "the child's creation time is unreadable")
        governor.leases().add_process(
            row["lease_id"], ifc.ProcessIdentity(child.pid, stamp), role=role)
        return child, row["lease_id"], stamp


class CaseTable(Base):
    """The whole truth table, each row through the real tick.

    The state is the first that holds: a hold / an open dependency with a live
    future watch (sleep) / an open dependency without one (one resume per
    dependency, then a hold for this dependency) / a question, claim or empty
    text / normal. The expected answer is the row's own.
    """

    ROWS = (
        # name, hold, deps, watch, text, expected
        ("owner-hold-spends-watch", "owner", (), "due", NORMAL,
         {"effect": None, "woken": [], "gate": True, "spent": "w-due"}),
        ("gov3-hold-never-wakes", "gov3", ("child-h",), "due", QUESTION,
         {"effect": "watches", "woken": [], "held": "gov3", "spent": "w-due",
          "marked": True}),
        ("dependency-fresh-is-resumed", None, ("child-a",), None, NORMAL,
         {"effect": "resume", "dep": "child-a"}),
        ("dependency-and-watch-sleeps-question", None, ("child-a",), "future",
         QUESTION, {"effect": "watches", "woken": []}),
        ("dependency-and-watch-sleeps-claim", None, ("child-a",), "future",
         CLAIM, {"effect": "watches", "woken": []}),
        ("dependency-and-due-watch-sleeps-empty", None, ("child-a",), "due",
         EMPTY, {"effect": "watches", "woken": ["watch:w-due"]}),
        ("dependency-claim-is-resumed", None, ("child-a",), None, CLAIM,
         {"effect": "resume", "dep": "child-a"}),
        ("dependency-resumed-is-held", None, ("resumed",), None, NORMAL,
         {"effect": "held", "held": "stall:", "page": "dependency_stall"}),
        ("dependency-resumed-question-is-a-question", None, ("resumed",), None,
         QUESTION, {"effect": "resume", "reason": "question:"}),
        ("dependency-resumed-with-watch-sleeps", None, ("resumed",), "future",
         NORMAL, {"effect": "watches"}),
        ("dependencies-unreadable-is-held", None, "unreadable", None, NORMAL,
         {"effect": "held", "named": "adapter_unknown"}),
        ("question-is-resumed", None, (), "future", QUESTION,
         {"effect": "resume", "reason": "question:"}),
        ("claim-is-counted", None, (), None, CLAIM, {"effect": "counted"}),
        ("empty-is-unreadable-once", None, (), None, EMPTY,
         {"effect": "unreadable", "woken": ["turn:"]}),
        ("due-watch-wakes-its-lane", None, (), "due", NORMAL,
         {"effect": None, "woken": ["turn:"], "spent": "w-due"}),
        ("normal-is-go-on", None, (), None, NORMAL,
         {"effect": None, "woken": ["turn:"]}),
        ("closed-child-is-not-a-dependency", None, ("closed",), None, NORMAL,
         {"effect": None, "woken": ["turn:"]}),
        ("foreign-watch-does-not-sleep", None, ("child-a",), "foreign", NORMAL,
         {"effect": "resume", "dep": "child-a"}),
        ("watch-without-id-is-spent", None, ("child-a",), "bad", NORMAL,
         {"effect": "watches", "woken": ["watch:None"], "spent": None}),
    )

    def _fresh(self):
        import os
        roots = gov_kit.Roots(revision=gov_kit.REVISION)
        self.addCleanup(roots.close)
        conn = roots.migrated_store()
        self.addCleanup(conn.close)
        self.roots, self.conn = roots, conn
        # a start cuts a worktree under the worktree root; every row has its own
        # root, so it has its own worktree root (the kit sets one per case)
        wt = roots.tmp / "wt"
        wt.mkdir(parents=True, exist_ok=True)
        os.environ["BVH_PATH_WT"] = str(wt)

    def _deps(self, governor, sid, deps):
        if deps == "unreadable":
            return
        if deps == ("resumed",):
            return
        for name in deps:
            if name == "closed":
                self.open_child(governor, sid, "child-closed", state="closed")
            elif name != "resumed":
                self.open_child(governor, sid, name)

    def _watch(self, governor, sid, watch):
        if watch == "future":
            self.arm(governor, "w-future", self.stamp(3600))
        elif watch == "due":
            self.arm(governor, "w-due", "2000-01-01T00:00:00Z")
        elif watch == "foreign":
            store = governor.store()
            conn = store.connection()
            revision = store.current_revision(conn, "watch", LANE)
            store.append(conn, ifc.Event(
                event_id="watch:%s:w-foreign" % LANE, kind="note",
                entity_type="watch", entity_id=LANE, at=governor.now(),
                payload={"watch_id": "w-foreign", "state": "armed",
                         "sid": "another-session",
                         "deadline": self.stamp(3600), "at": governor.now()}),
                revision)
        elif watch == "bad":
            store = governor.store()
            conn = store.connection()
            revision = store.current_revision(conn, "watch", LANE)
            store.append(conn, ifc.Event(
                event_id="watch:%s:broken" % LANE, kind="note",
                entity_type="watch", entity_id=LANE, at=governor.now(),
                payload={"watch_id": None, "state": "armed",
                         "deadline": "bad-time", "at": governor.now()}),
                revision)

    def _row(self, row):
        name, hold, deps, watch, text, expect = row
        self._fresh()
        governor, sid = self.start_lane()
        try:
            resumed_prior = deps == ("resumed",)
            if resumed_prior:
                self.open_child(governor, sid, "child-r")
                self.end_turn(governor, sid)
                first = self.tick(governor)
                self.assertEqual((self.last_effect(first) or {}).get("kind"),
                                 "resume", "%s: the first resume: %s"
                                 % (name, first.turns))
                self.end_turn(governor, sid, text)
                deps = ("child-r",)
            if not resumed_prior:
                self._deps(governor, sid, deps)
            if hold == "owner":
                self._hold(governor, hold)
            self._watch(governor, sid, watch)
            if text == CLAIM:
                self.wire(sid, [{"tool": "read", "id": "r1", "result": "pass"}])
            if deps == "unreadable":
                import child_sessions
                real = child_sessions.open_children

                def unreadable(conn, parent_sid):
                    raise RuntimeError("the child sessions cannot be read")

                child_sessions.open_children = unreadable
                try:
                    self.end_turn(governor, sid, text)
                    if hold == "gov3":
                        self._hold(governor, hold,
                                   self.last_turn_id(governor, sid))
                    report = self.tick(governor)
                finally:
                    child_sessions.open_children = real
            else:
                self.end_turn(governor, sid, text)
                if hold == "gov3":
                    self._hold(governor, hold, self.last_turn_id(governor, sid))
                report = (self.tick_empty(governor, sid) if text == EMPTY
                          else self.tick(governor))
            # a second tick on the same facts: nothing twice, nothing withdrawn
            self.tick(governor)
        finally:
            governor.close()
        effect = self.last_effect(report)
        woken = self.woken(report)
        if expect.get("marked"):
            rows = [row for row in (report.turns or {}).get("turns") or ()
                    if row.get("lane") == LANE]
            self.assertTrue(rows and rows[-1].get("held_by"),
                            "%s: the turn is not marked held: %s"
                            % (name, rows))
        if "effect" in expect:
            self.assertEqual((effect or {}).get("kind"), expect["effect"],
                             "%s: effect %r" % (name, effect))
        if expect.get("dep"):
            self.assertIn(expect["dep"], str(effect.get("reason_id")),
                          "%s: %s" % (name, effect))
        if expect.get("reason"):
            self.assertTrue(str(effect.get("reason_id")).startswith(
                expect["reason"]), "%s: %s" % (name, effect))
        if expect.get("woken") == []:
            self.assertEqual(woken, [], "%s: woken %s" % (name, woken))
        for prefix in expect.get("woken") or ():
            self.assertTrue(any(one.startswith(prefix) for one in woken),
                            "%s: woken %s, wanted %s" % (name, woken, prefix))
        if expect.get("held"):
            held = self.held_ids()
            self.assertTrue(held, "%s: no hold stands" % name)
            if expect["held"] != "gov3":
                self.assertTrue(any(expect["held"] in one for one in held),
                                "%s: held %s" % (name, held))
        if expect.get("gate"):
            row_out = self.decision_row(report)
            self.assertIsNotNone(row_out, "%s: no dispatch row %s"
                                 % (name, report.dispatch))
            self.assertTrue(row_out.get("gated_by"),
                            "%s: not gated: %s" % (name, row_out))
        if expect.get("named"):
            named = (report.turns.get("woken") or {}).get("named") or []
            self.assertTrue(any(one.get("code") == expect["named"]
                                for one in named),
                            "%s: named %s" % (name, named))
        if expect.get("page"):
            self.assertTrue([one for one in report.pages
                             if one.get("code") == expect["page"]],
                            "%s: pages %s" % (name, report.pages))
        if "spent" in expect:
            spent = expect["spent"]
            self.assertEqual(self.watch_state(spent if spent else None),
                             "fired", "%s: the watch %r is %r"
                             % (name, spent,
                                self.watch_state(spent if spent else None)))
        if expect.get("spent"):
            row_out = self.decision_row(report) or {}
            if row_out.get("state") in ("held", "ready"):
                named_spent = [one.get("watch_id")
                               for one in row_out.get("spent_watches") or ()]
                self.assertIn(expect["spent"], named_spent,
                              "%s: the spent watch is not named: %s"
                              % (name, row_out))

    def test_the_whole_table_runs_through_the_real_tick(self):
        for row in self.ROWS:
            with self.subTest(row=row[0]):
                self._row(row)


class ChildOfChild(Base):
    """P-1: a child of a child is an open dependency, as process and session."""

    def test_a_grandchild_process_that_outlives_its_wrapper_is_open(self):
        governor, sid = self.start_lane()
        row = self.conn.execute("SELECT lease_id FROM sessions WHERE sid=?",
                                (sid,)).fetchone()
        wrapper = subprocess.Popen(
            [sys.executable, "-c",
             "import subprocess, sys\n"
             "child = subprocess.Popen([sys.executable, '-c', "
             "'import time; time.sleep(120)'])\n"
             "print(child.pid, flush=True)\n"],
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True)
        self.addCleanup(lambda: wrapper.poll() is not None or wrapper.kill())
        line = wrapper.stdout.readline().strip()
        self.assertTrue(line.isdigit(), "the wrapper named no grandchild")
        grandchild = int(line)
        created = ifc.process_creation_time(wrapper.pid)
        self.assertIsNotNone(created)
        self.addCleanup(lambda: wrapper.stdout.close())
        governor.leases().add_process(
            row["lease_id"], ifc.ProcessIdentity(wrapper.pid, created),
            role="child")
        wrapper.wait(timeout=60)
        self.assertEqual(governor.leases().liveness(
            ifc.ProcessIdentity(wrapper.pid, created)), "dead",
            "the wrapper did not exit")
        state, answer = governor.leases()._children_alive(
            [ifc.ProcessIdentity(wrapper.pid, created)])
        self.assertEqual(state, "alive",
                         "the grandchild is not seen by the walk: %r" % (answer,))
        self.assertIn(grandchild, answer or [])
        try:
            self.end_turn(governor, sid)
            report = self.tick(governor)
        finally:
            try:
                subprocess.run(["taskkill", "/PID", str(grandchild), "/F"],
                               capture_output=True, timeout=30)
            except OSError:
                pass
        effect = self.last_effect(report)
        self.assertIsNotNone(effect, report.turns)
        self.assertEqual(effect["kind"], "resume", effect)
        self.assertIn("pid:%d" % wrapper.pid, str(effect.get("reason_id")),
                      effect)

    def test_a_grandchild_session_keeps_the_lane_open_after_its_parent_closed(self):
        governor, sid = self.start_lane()
        self.open_child(governor, sid, "child-mid", state="closed")
        self.open_child(governor, "child-mid", "child-deep", state="active")
        self.end_turn(governor, sid)
        report = self.tick(governor)
        effect = self.last_effect(report)
        self.assertIsNotNone(effect, "the grandchild was invisible: %s"
                             % (report.turns,))
        self.assertEqual(effect["kind"], "resume", effect)
        self.assertIn("child-deep", str(effect.get("reason_id")), effect)

    def test_a_child_with_its_own_child_is_not_closed(self):
        import child_sessions
        import state_service
        governor, parent = self.start_lane()
        request = ifc.StateRequest(
            request_id="r-child-1", sid=parent, verb="child",
            register_revision=0, ticket_key=TICKET,
            payload={"parent": parent, "purpose": "a subtask of a subtask",
                     "order": "Do the subtask.\n"},
            requested_at=governor.now(), resume_hash=None)
        state_service.write_request(governor.spool, request)
        opened = [one for one in (self.tick(governor).spool.get("children") or ())
                  if one.get("state") == "opened"]
        self.assertTrue(opened, "the child did not open")
        child_sid = opened[0]["child_sid"]
        self.open_child(governor, child_sid, "child-of-child", state="active")
        latest = {}
        for row in gov_kit.events(self.conn, "child_session"):
            latest[row["entity_id"]] = json.loads(row["payload"] or "{}")
        key = sorted(latest)[-1]
        body = dict(latest[key], order_step={"state": "done"})
        self.end_turn(governor, child_sid, text="handing it to the subagent")
        ended = child_sessions._finish_step(governor, key, body,
                                            at=governor.now())
        self.assertEqual(ended.get("state"), "opened",
                         "a child with an open child of its own was closed")
        self.assertEqual(self.child_state(governor, child_sid), "active")


class StallHold(Base):
    """P-2: the hold stands while ITS dependency is open, and falls by itself."""

    def test_the_hold_stands_and_falls_with_its_child_and_no_release_wakes(self):
        import reasons as reasons_module
        governor, sid = self.start_lane()
        self.open_child(governor, sid, "child-never")
        self.end_turn(governor, sid)
        first = self.tick(governor)
        self.assertEqual((self.last_effect(first) or {}).get("kind"), "resume",
                         first.turns)
        self.end_turn(governor, sid)
        second = self.tick(governor)
        self.assertEqual((self.last_effect(second) or {}).get("kind"), "held",
                         second.turns)
        self.assertTrue(any("stall:" in one for one in self.held_ids()),
                        self.held_ids())
        # a turn ends while the child is STILL open: the hold is not released
        self.end_turn(governor, sid)
        third = self.tick(governor)
        self.assertTrue(any("stall:" in one for one in self.held_ids()),
                        "the hold was released while the child ran: %s"
                        % (third.turns,))
        held_effect = self.last_effect(third) or {}
        self.assertEqual(held_effect.get("kind"), "held", held_effect)
        self.assertTrue(held_effect.get("held_by"), held_effect)
        self.assertFalse([one for one in self.woken(third)
                          if "released" in one],
                         "a release woke the lane as an ended turn: %s"
                         % (self.woken(third),))
        # a tick with no new turn: the lane is held and named, not asleep
        fourth = self.tick(governor)
        held_row = self.no_start(fourth)
        self.assertIsNotNone(held_row, fourth.dispatch)
        self.assertEqual(held_row.get("state"), "held", held_row)
        # the child closes: the hold falls by itself and the lane is told on
        self.close_child(governor, "child-never")
        fifth = self.tick(governor)
        self.assertFalse(self.held_ids(), "the hold outlived its child")
        self.assertTrue(any(one.startswith("dependency_done:")
                            for one in self.woken(fifth)),
                        "the fall woke nothing: %s" % (self.woken(fifth),))
        sixth = self.tick(governor)
        self.assertFalse(self.woken(sixth), "the fall woke twice: %s"
                         % (self.woken(sixth),))

    def test_a_released_hold_is_not_an_ended_turn(self):
        import reasons as reasons_module
        governor, sid = self.start_lane()
        self.open_child(governor, sid, "child-never")
        self.end_turn(governor, sid)
        self.tick(governor)
        self.end_turn(governor, sid)
        self.tick(governor)
        reasons_module.release(governor.store(), self.conn, LANE,
                               "the owner answered")
        report = self.tick(governor)
        self.assertFalse([one for one in self.woken(report)
                          if "released" in one],
                         "the release row was taken for an ended turn: %s"
                         % (self.woken(report),))


class TextAfterDependency(Base):
    """P-3: a question, a claim, empty text never short-circuit the dependency."""

    def test_a_question_does_not_wake_a_watched_twin(self):
        governor, sid = self.start_lane()
        self.open_child(governor, sid, "child-q")
        self.arm(governor, "w-q", self.stamp(600))
        self.end_turn(governor, sid, QUESTION)
        report = self.tick(governor)
        effect = self.last_effect(report)
        self.assertEqual(effect["kind"], "watches", effect)
        self.assertFalse([one for one in self.woken(report)
                          if one.startswith("question:")], self.woken(report))

    def test_a_claim_does_not_bypass_the_one_resume(self):
        governor, sid = self.start_lane()
        self.open_child(governor, sid, "child-claim")
        self.end_turn(governor, sid, CLAIM)
        first = self.tick(governor)
        effect = self.last_effect(first)
        self.assertEqual(effect["kind"], "resume", effect)
        self.assertNotEqual(effect["kind"], "counted", effect)
        self.tick(governor)
        self.end_turn(governor, sid, CLAIM)
        second = self.tick(governor)
        self.assertEqual((self.last_effect(second) or {}).get("kind"), "held",
                         second.turns)
        self.assertEqual(len(self.dependency_reasons()), 1,
                         self.dependency_reasons())

    def test_empty_text_is_recorded_once_and_sleeps_a_watched_twin(self):
        governor, sid = self.start_lane()
        self.open_child(governor, sid, "child-empty")
        self.arm(governor, "w-empty", self.stamp(600))
        self.end_turn(governor, sid, EMPTY)
        report = self.tick_empty(governor, sid)
        effect = self.last_effect(report)
        self.assertEqual(effect["kind"], "watches", effect)
        self.assertFalse(self.woken(report), self.woken(report))
        again = self.tick(governor)
        self.assertEqual(again.turns.get("state"), "not_due", again.turns)
        self.assertFalse([one for one in (again.named or ())
                          if "duplicate_event" in str(one)],
                         "the same turn was written twice: %s" % (again.named,))


class HeldLane(Base):
    """P-4 (a): a due watch does not wake a held lane; it is spent and named."""

    def test_a_due_watch_is_spent_and_named_for_a_held_lane(self):
        import reasons as reasons_module
        governor, sid = self.start_lane()
        self.arm(governor, "w-on-held", "2000-01-01T00:00:00Z")
        self.end_turn(governor, sid)
        # the hold is written by the tick that sees the turn, for that turn
        self._hold(governor, "gov3", self.last_turn_id(governor, sid))
        report = self.tick(governor)
        self.assertEqual(self.woken(report), [], report.dispatch)
        self.assertTrue(reasons_module.held(self.conn, LANE),
                        "the hold was released")
        self.assertEqual(self.watch_state("w-on-held"), "fired",
                         "the due watch was not spent")
        row = self.no_start(report)
        self.assertEqual(row.get("state"), "held", row)
        spent = [one.get("watch_id") for one in row.get("spent_watches") or ()]
        self.assertIn("w-on-held", spent,
                      "the spent watch is not named: %s" % (row,))
        self.assertFalse([one for one in report.pages
                          if one.get("code") == "dependency_stall"],
                         report.pages)

    def test_new_children_do_not_buy_endless_resumes(self):
        governor, sid = self.start_lane()
        for number in range(1, 6):
            self.open_child(governor, sid, "child-loop-%d" % number)
            self.end_turn(governor, sid)
            self.tick(governor)
        resumes = self.dependency_reasons()
        self.assertEqual(len(resumes), 2,
                         "resumes without progress: %s" % (resumes,))
        self.assertTrue(any("stall:" in one for one in self.held_ids()),
                        "the lane is not held: %s" % (self.held_ids(),))


class ProcessIdentity(Base):
    """P-5: the process id WITH its creation time, every lease of the session."""

    def test_a_reused_pid_with_a_new_creation_time_is_a_new_dependency(self):
        import reasons as reasons_module
        governor, sid = self.start_lane()
        child, _lease, created = self.child_process(governor, sid)
        reasons_module.record(
            governor.store(), self.conn, LANE, "turn_ended",
            "dependency:%s:pid:%d" % (sid, child.pid),
            "a resume for the old process",
            detail="the resumed old process")
        self.end_turn(governor, sid)
        report = self.tick(governor)
        effect = self.last_effect(report)
        self.assertEqual(effect["kind"], "resume",
                         "the new process got no resume: %s" % (effect,))
        self.assertIn("pid:%d:%s" % (child.pid, created),
                      str(effect.get("reason_id")), effect)

    def test_a_lease_rotation_does_not_blind_the_governor(self):
        governor, sid = self.start_lane()
        child, lease_id, created = self.child_process(governor, sid)
        owner = "governor/%s" % LANE.strip("/")
        governor.leases().release(lease_id, owner, "the review's rotation")
        self.end_turn(governor, sid)
        first = self.tick(governor)
        self.assertEqual((self.last_effect(first) or {}).get("kind"), "resume",
                         first.turns)
        row = self.conn.execute("SELECT lease_id FROM sessions WHERE sid=?",
                                (sid,)).fetchone()
        self.assertNotEqual(row["lease_id"], lease_id, "no new lease was taken")
        self.end_turn(governor, sid)
        second = self.tick(governor)
        effect = self.last_effect(second)
        self.assertIsNotNone(effect, "the live child was not seen: %s"
                             % (second.turns,))
        self.assertEqual(effect["kind"], "held", effect)
        self.assertIn("pid:%d" % child.pid, str(effect.get("reason_id")),
                      effect)


class WatchSession(Base):
    """P-6 (a): a watch only from its own session, and that session open."""

    def test_a_closed_session_arms_no_watch(self):
        import reasons as reasons_module
        governor, sid = self.start_lane()
        self.open_child(governor, sid, "child-of-a", state="closed")
        report, answer = self.watch(
            governor, "child-of-a",
            {"watch_id": "w-from-closed",
             "deadline": self.stamp(7100)})
        self.assertFalse(answer.ok, answer)
        self.assertEqual(gov_kit.events(self.conn, "watch"), [],
                         "a closed session armed a watch")
        self.assertEqual(reasons_module.watches(self.conn, LANE), [])

    def test_another_sessions_watch_never_sleeps_this_lane(self):
        governor, sids = self.start_two()
        report, answer = self.watch(
            governor, sids[LANE_B],
            {"watch_id": "w-other-session", "deadline": self.stamp(3600)})
        self.assertTrue(answer.ok, answer)
        self.open_child(governor, sids[LANE], "child-a")
        self.end_turn(governor, sids[LANE])
        report = self.tick(governor)
        effect = self.last_effect(report)
        self.assertEqual(effect["kind"], "resume", effect)
        self.assertIn("child-a", str(effect.get("reason_id")), effect)


class WatchNewest(Base):
    """P-6 (b): the newest watch replaces the older one."""

    def test_an_older_armed_watch_does_not_sleep_after_a_newer_fires(self):
        import reasons as reasons_module
        governor, sid = self.start_lane()
        governor.host.fake.finish(sid, "completed")   # the start's turn ends
        self.arm(governor, "w-long", self.stamp(3600))
        self.arm(governor, "w-short", "2000-01-01T00:00:00Z")
        first = self.tick(governor)
        self.assertEqual(reasons_module.watches(self.conn, LANE), [],
                         "an older watch is still armed: %s"
                         % (self.woken(first),))
        self.open_child(governor, sid, "child-a")
        self.end_turn(governor, sid)
        second = self.tick(governor)
        effect = self.last_effect(second)
        self.assertEqual(effect["kind"], "resume",
                         "the older watch slept the lane: %s" % (effect,))


class WatchNoId(Base):
    """P-7: a watch row without an id is spent by its event."""

    def test_a_watch_row_without_an_id_is_spent(self):
        import reasons as reasons_module
        governor, sid = self.start_lane()
        store = governor.store()
        conn = store.connection()
        revision = store.current_revision(conn, "watch", LANE)
        store.append(conn, ifc.Event(
            event_id="watch:%s:broken" % LANE, kind="note",
            entity_type="watch", entity_id=LANE, at=governor.now(),
            payload={"watch_id": None, "state": "armed",
                     "deadline": "bad-time", "at": governor.now()}), revision)
        self.open_child(governor, sid, "child-a")
        self.end_turn(governor, sid)
        first = self.tick(governor)
        self.assertTrue(any(one.startswith("watch:")
                            for one in self.woken(first)), self.woken(first))
        self.assertEqual(reasons_module.watches(self.conn, LANE), [],
                         "the id-less row is still armed")
        again = self.tick(governor)
        self.assertFalse(any(one.startswith("watch:None")
                             for one in self.woken(again)), self.woken(again))


class Crash(Base):
    """A kill in the middle, then a second tick: once, nothing withdrawn."""

    def test_a_kill_between_the_record_and_the_wake_loses_nothing(self):
        import turns as turns_module
        governor, sid = self.start_lane()
        self.open_child(governor, sid, "child-a")
        self.end_turn(governor, sid)
        lane_view = {"lanes": {LANE: {"session_id": sid}}}
        turns_module.scan(governor, type("R", (), {"dispatch": lane_view})())
        report = self.tick(governor)
        self.assertTrue(any(one.startswith("dependency:")
                            for one in self.woken(report)),
                        "the recorded resume was withdrawn: %s"
                        % (self.woken(report),))
        again = self.tick(governor)
        self.assertFalse(any(one.startswith("dependency:")
                             for one in self.woken(again)),
                         "the recovered resume was sent twice")
        self.assertEqual(len(self.dependency_reasons()), 1,
                         self.dependency_reasons())

    def test_a_kill_between_the_reason_and_the_spend_spends_once(self):
        import reasons as reasons_module
        governor, sid = self.start_lane()
        governor.host.fake.finish(sid, "completed")   # the start's turn ends
        self.arm(governor, "w-due", "2000-01-01T00:00:00Z")
        real = reasons_module._spend_watch

        def dies(*args, **kwargs):
            raise RuntimeError("the governor died before the spend")

        reasons_module._spend_watch = dies
        try:
            first = self.tick(governor)
        finally:
            reasons_module._spend_watch = real
        self.assertTrue(any(row.get("kind") == "watch_due"
                            for row in self.reasons()),
                        "the watch's reason was not recorded: %s"
                        % (first.dispatch,))
        self.assertEqual(self.watch_state("w-due"), "armed",
                         "the kill lost the watch")
        second = self.tick(governor)
        self.assertEqual(self.watch_state("w-due"), "fired",
                         "the watch was never spent after the kill")
        # the turn the earlier wake started ends; the watch's reason is next
        governor.host.fake.finish(sid, "completed")
        later = self.tick(governor)
        self.assertTrue(any(one == "watch:w-due" for one in self.woken(later)),
                        "the watch did not wake after the kill: %s"
                        % (self.woken(later),))
        again = self.tick(governor)
        self.assertFalse(any(one == "watch:w-due" for one in self.woken(again)),
                         self.woken(again))

    def test_an_unreadable_process_is_held_and_named(self):
        governor, sid = self.start_lane()
        self.child_process(governor, sid, created=False)
        self.end_turn(governor, sid)
        report = self.tick(governor)
        effect = self.last_effect(report)
        self.assertEqual(effect["kind"], "held", effect)
        named = (report.turns.get("woken") or {}).get("named") or []
        self.assertTrue(any(one.get("code") == "adapter_unknown"
                            for one in named), named)
        self.assertFalse(self.woken(report), self.woken(report))


if __name__ == "__main__":
    unittest.main()
