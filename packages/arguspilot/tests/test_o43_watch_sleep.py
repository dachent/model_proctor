#!/usr/bin/env python3
"""GOV-2's watch is ONE sleep, and a failed turn is the retry's (lane F-26).

The six missing table cases of `S4-repairs-review-12.md` Part AG, and the notes
the same change settles, each through the real `Governor.tick()` on the kit's
fake host:

| # | row | what the row proves (the deciding clause) |
|---|---|---|
| 1 | `provider_429_empty_text` | an empty-text 429 waits its retry (AG-1a) |
| 2 | `provider_429_over_open_dependency` | a 429 after a resumed dependency retries, not holds (AG-1b) |
| 3 | `owner_release_then_another_turn_holds_again` | a release that names no turn answers nothing (AG-2) |
| 4 | `watched_turns_do_not_spend_a_dependency_resume` | watches are not dependency resumes (AG-3a) |
| 5 | `a_429_turn_does_not_spend_a_dependency_resume` | failures are not dependency resumes (AG-3b) |
| 6 | `a_release_starts_the_dependency_limit_anew` | a release begins the limit anew (AG-3c) |
| 7 | `a_future_watch_with_no_child_sleeps` | the watch is asked with no dependency (AG-4) |
| 8 | `a_child_with_a_live_process_on_its_lease_is_open` | a lease's live process is a dependency, for closer and turn (AG-5) |
| 9 | `a_finished_child_spends_the_watch_it_was_waited_on` | the close spends the watch (AG-6) |
| 10 | `any_wake_spends_the_watch` | any wake spends the armed watch; a spent one sleeps no later turn (AG-6/AG-7a) |
| 11 | `a_same_lane_childs_watch_does_not_replace_the_parents` | a watch belongs to its session (AG-7b) |
| 12 | `another_lanes_watch_costs_one_sleep` | the cross-lane watch costs one sleep, named as a limit (AG-7a) |
| 13 | `a_running_turn_is_not_judged` | only an ENDED turn is judged (AG-8) |
| 14 | `a_stall_falls_only_when_no_dependency_is_open` | one sleep, one close (AG-13) |
| 15 | `a_kill_between_the_reason_and_the_spend_wakes_once` | nothing twice, nothing withdrawn (the crash rule) |

Run: python -m unittest discover -s packages/arguspilot/tests -p "test_o43_watch_sleep.py" -v
"""
import hashlib
import itertools
import json
import subprocess
import sys
import unittest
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
import state_service  # noqa: E402
from gov_kit import GovCase  # noqa: E402

LANE = "s7a/lane-a"
LANE_B = "s7a/lane-b"
TICKET = adapter_doubles.TICKET
OTHER_TICKET = "PROJ-2"
NORMAL = "I passed it on; the child carries it."
EMPTY = ""
#: Ids a fixture makes come from a counter of the process, never from the clock:
#: GitHub's Windows clock is coarse, and two calls in one tick get one number.
_IDS = itertools.count(1)


class Base(GovCase):
    """The kit's start path and the helpers these rows need (no other test file)."""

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

    def end_turn(self, governor, sid, text=NORMAL):
        fake = governor.host.fake
        one = fake.sessions[sid]
        fake.finish(sid, "completed")
        fake._prompt(one, "p-%d" % next(_IDS),
                     {"content": [{"type": "text", "text": text}]})
        fake.finish(sid, "completed")

    def child_state(self, governor, sid):
        row = governor.store().connection().execute(
            "SELECT state FROM sessions WHERE sid=?", (sid,)).fetchone()
        return None if row is None else row["state"]

    def last_effect(self, report, lane=LANE):
        found = [row for row in (report.turns or {}).get("turns") or ()
                 if row.get("lane") == lane and row.get("effect")]
        return found[-1]["effect"] if found else None

    def woken(self, report, lane=None):
        return [str(one.get("reason_id"))
                for one in (report.dispatch or {}).get("woken") or ()
                if lane is None or one.get("lane") == lane]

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

    def arm(self, governor, watch_id, deadline):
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
        import ops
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
        from datetime import datetime, timedelta, timezone
        moment = datetime.now(timezone.utc) + timedelta(seconds=seconds)
        return moment.strftime("%Y-%m-%dT%H:%M:%SZ")

    def new_turn(self, governor, sid, text=NORMAL, error=None,
                 outcome="completed"):
        """One more turn on the session: end what runs, start and end one."""
        fake = governor.host.fake
        one = fake.sessions[sid]
        if one.get("turn"):
            fake.finish(sid, "completed")
        fake._prompt(one, "p-%d" % next(_IDS),
                     {"content": [{"type": "text", "text": text}]})
        fake.finish(sid, outcome, error=error)

    def tick_view(self, governor, sid, *, items=None, running=None):
        """One tick whose host shows this session's newest turn differently."""
        real = governor.host.turns

        def view(session, *args, **kwargs):
            turns = list(real(session, *args, **kwargs))
            if session != sid:
                return turns
            if items is not None and turns:
                turns[-1] = dict(turns[-1], items=items)
            if running is not None:
                turns = turns + [dict(running)]
            return turns
        governor.host.turns = view
        try:
            return self.tick(governor)
        finally:
            governor.host.turns = real

    def arm_for(self, governor, lane, sid, watch_id, deadline):
        import reasons as reasons_module
        return reasons_module.arm_watch(governor.store(), self.conn, lane,
                                        watch_id, deadline, sid=sid)

    def request_child(self, governor, parent, purpose="the one subtask"):
        request = ifc.StateRequest(
            request_id="r-child-%d" % next(_IDS), sid=parent,
            verb="child", register_revision=0, ticket_key=TICKET,
            payload={"parent": parent, "purpose": purpose,
                     "order": "Do the subtask.\n"},
            requested_at=governor.now(), resume_hash=None)
        state_service.write_request(governor.spool, request)
        return request

    def open_via_spool(self, governor, parent):
        self.request_child(governor, parent)
        opened = [one for one in (self.tick(governor).spool.get("children")
                                  or ()) if one.get("state") == "opened"]
        self.assertTrue(opened, "the child did not open")
        return opened[0]

    def lease_process(self, governor, lease_id, role="child"):
        """A real live process recorded on one lease, with its creation time."""
        child = subprocess.Popen(
            [sys.executable, "-c", "import time\ntime.sleep(120)"],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.addCleanup(lambda: (child.kill(), child.wait(timeout=30)))
        stamp = ifc.process_creation_time(child.pid)
        self.assertIsNotNone(stamp, "the fixture's creation time is unreadable")
        governor.leases().add_process(
            lease_id, ifc.ProcessIdentity(child.pid, stamp), role=role)
        return child, stamp

    def record_directive(self, governor, text="go on", ticket=TICKET):
        """The owner's directive on its rows, after the last wake (K2)."""
        stamp = governor.now()
        number = next(_IDS)
        ruling = "r-%d" % number
        self.conn.execute(
            "INSERT INTO rulings(id, kind, text, text_hash, source_id, "
            "author_kind, verbatim, created_at) VALUES(?, 'directive', ?, ?, "
            "?, 'owner', 1, ?)",
            (ruling, text, hashlib.sha256(text.encode("utf-8")).hexdigest(),
             "src-%d" % number, stamp))
        self.conn.execute(
            "INSERT INTO directives(id, ruling_id, ticket_key, text, "
            "created_at, written_back_at, written_back_comment_id) "
            "VALUES(?, ?, ?, ?, ?, ?, 'ticket:comment:1')",
            ("d-%d" % number, ruling, ticket, text, stamp, stamp))
        self.conn.commit()

    def pending_ids(self, lane=LANE):
        """Each reason's LATEST state (an older pending row is not pending)."""
        latest = {}
        for one in self.reasons(lane):
            latest[str(one.get("reason_id"))] = one.get("state")
        return sorted(rid for rid, state in latest.items()
                      if state == "pending")

    def record_of(self, report, lane=LANE):
        rows = [row for row in (report.turns or {}).get("turns") or ()
                if row.get("lane") == lane]
        return rows[-1] if rows else None

    def page_codes(self, report):
        return [one.get("code") for one in report.pages or ()]


class MissingRows(Base):
    """The review's six missing table cases and the notes' own, red first."""

    ROWS = (
        "provider_429_empty_text",
        "provider_429_over_open_dependency",
        "owner_release_then_another_turn_holds_again",
        "watched_turns_do_not_spend_a_dependency_resume",
        "a_429_turn_does_not_spend_a_dependency_resume",
        "a_release_starts_the_dependency_limit_anew",
        "a_future_watch_with_no_child_sleeps",
        "a_child_with_a_live_process_on_its_lease_is_open",
        "a_finished_child_spends_the_watch_it_was_waited_on",
        "any_wake_spends_the_watch",
        "a_same_lane_childs_watch_does_not_replace_the_parents",
        "another_lanes_watch_costs_one_sleep",
        "a_running_turn_is_not_judged",
        "a_stall_falls_only_when_no_dependency_is_open",
        "a_kill_between_the_reason_and_the_spend_wakes_once",
    )

    def test_the_table_lists_every_row(self):
        for name in self.ROWS:
            self.assertTrue(callable(getattr(self, "test_" + name, None)),
                            "the table's row %r has no node" % (name,))

    # 1 — AG-1a: an empty turn that the provider failed is the retry's, with
    # its wait, before any other answer (text or not, dependency or not).
    def test_provider_429_empty_text(self):
        governor, sid = self.start_lane(retry={"wait_base_s": 300})
        self.new_turn(governor, sid, EMPTY,
                      error={"status_code": 429, "code": "rate_limited",
                             "message": "429"})
        report = self.tick_view(governor, sid, items=[])
        self.assertEqual(self.woken(report), [],
                         "an empty 429 woke the lane with no wait: %s"
                         % (report.dispatch,))
        record = self.record_of(report) or {}
        self.assertEqual((record.get("failure") or {}).get("class"),
                         "rate_limited",
                         "the empty 429 is not the retry's: %s" % (record,))
        waiting = [one for one in self.reasons()
                   if str(one.get("reason_id") or "").startswith("provider:")
                   and one.get("state") == "pending"]
        self.assertTrue(waiting, "no provider reason is pending: %s"
                        % (self.reasons(),))
        self.assertGreater(str(waiting[-1].get("due_at") or ""),
                           str(report.at),
                           "the retry's wait is not on the row: %s"
                           % (waiting[-1],))

    # 2 — AG-1b: a 429 on a turn whose dependency was already resumed is not a
    # dependency stall: the retry answers it.
    def test_provider_429_over_open_dependency(self):
        governor, sid = self.start_lane(retry={"wait_base_s": 0})
        self.open_child(governor, sid, "c-429")
        self.end_turn(governor, sid)
        first = self.tick(governor)
        self.assertEqual((self.last_effect(first) or {}).get("kind"), "resume",
                         first.turns)
        self.new_turn(governor, sid, NORMAL,
                      error={"status_code": 429, "code": "rate_limited",
                             "message": "429"})
        report = self.tick(governor)
        self.assertFalse(self.held_ids(),
                         "a 429 turn held the lane: %s" % (self.held_ids(),))
        self.assertNotIn("dependency_stall", self.page_codes(report),
                         "a 429 turn paged a dependency stall: %s"
                         % (self.page_codes(report),))
        self.assertTrue(any(one.startswith("provider:")
                            for one in self.woken(report)),
                        "the 429 retry never ran: %s" % (report.dispatch,))
        record = self.record_of(report) or {}
        self.assertEqual((record.get("failure") or {}).get("class"),
                         "rate_limited", record)

    # 3 — AG-2: a release that names no turn answers nothing, so the next turn
    # with the dependency still open is held again (never silently asleep).
    def test_owner_release_then_another_turn_holds_again(self):
        governor, sid = self.start_lane()
        self.open_child(governor, sid, "c-rehold")
        self.end_turn(governor, sid)
        self.tick(governor)
        self.end_turn(governor, sid)
        held = self.tick(governor)
        self.assertEqual((self.last_effect(held) or {}).get("kind"), "held",
                         held.turns)
        self.record_directive(governor)
        released = self.tick(governor)
        self.assertTrue(any(one.startswith("directive:")
                            for one in self.woken(released)),
                        released.dispatch)
        self.assertFalse(self.held_ids(),
                         "the owner's release left the hold: %s"
                         % (self.held_ids(),))
        self.end_turn(governor, sid)
        again = self.tick(governor)
        self.assertEqual((self.last_effect(again) or {}).get("kind"), "held",
                         "the turn after the release was not held: %s"
                         % (again.turns,))
        self.assertTrue([one for one in self.held_ids()
                         if one.startswith("stall:")],
                        "the stall hold was not made again: %s"
                        % (self.held_ids(),))
        self.assertEqual(self.woken(again), [],
                         "a turn with the dependency open woke the lane: %s"
                         % (again.dispatch,))

    # 4 — AG-3a: watched turns are not dependency resumes.
    def test_watched_turns_do_not_spend_a_dependency_resume(self):
        governor, sid = self.start_lane()
        self.open_child(governor, sid, "c-watched")
        self.arm(governor, "w-s1", "2000-01-01T00:00:00Z")
        self.end_turn(governor, sid)
        first = self.tick(governor)
        self.assertEqual((self.last_effect(first) or {}).get("kind"),
                         "watches", first.turns)
        self.assertTrue(any(one.startswith("watch:w-s1")
                            for one in self.woken(first)), first.dispatch)
        self.arm(governor, "w-s2", "2000-01-01T00:00:00Z")
        self.end_turn(governor, sid)
        second = self.tick(governor)
        self.assertEqual((self.last_effect(second) or {}).get("kind"),
                         "watches", second.turns)
        self.assertTrue(any(one.startswith("watch:w-s2")
                            for one in self.woken(second)), second.dispatch)
        self.close_child(governor, "c-watched")
        self.open_child(governor, sid, "c-unwatched")
        self.end_turn(governor, sid)
        report = self.tick(governor)
        effect = self.last_effect(report) or {}
        self.assertEqual(effect.get("kind"), "resume",
                         "two watched turns bought a stall: %s" % (effect,))
        self.assertIn("c-unwatched", str(effect.get("reason_id")), effect)

    # 5 — AG-3b: a failed turn is not a dependency resume.
    def test_a_429_turn_does_not_spend_a_dependency_resume(self):
        governor, sid = self.start_lane(retry={"wait_base_s": 0})
        self.open_child(governor, sid, "c-p1")
        self.new_turn(governor, sid, NORMAL,
                      error={"status_code": 429, "code": "rate_limited",
                             "message": "429"})
        self.tick(governor)
        self.end_turn(governor, sid)
        resumed = self.tick(governor)
        self.assertEqual((self.last_effect(resumed) or {}).get("kind"),
                         "resume", resumed.turns)
        self.close_child(governor, "c-p1")
        self.open_child(governor, sid, "c-p2")
        self.end_turn(governor, sid)
        report = self.tick(governor)
        effect = self.last_effect(report) or {}
        self.assertEqual(effect.get("kind"), "resume",
                         "a 429 spent the dependency limit: %s" % (effect,))
        self.assertIn("c-p2", str(effect.get("reason_id")), effect)

    # 6 — AG-3c: the owner lets the lane go; the limit begins anew.
    def test_a_release_starts_the_dependency_limit_anew(self):
        governor, sid = self.start_lane()
        self.open_child(governor, sid, "c-1")
        self.end_turn(governor, sid)
        self.tick(governor)
        self.open_child(governor, sid, "c-2")
        self.end_turn(governor, sid)
        self.tick(governor)
        self.open_child(governor, sid, "c-3")
        self.end_turn(governor, sid)
        held = self.tick(governor)
        self.assertEqual((self.last_effect(held) or {}).get("kind"), "held",
                         held.turns)
        self.record_directive(governor)
        released = self.tick(governor)
        self.assertTrue(any(one.startswith("directive:")
                            for one in self.woken(released)),
                        released.dispatch)
        for name in ("c-1", "c-2", "c-3"):
            self.close_child(governor, name)
        self.open_child(governor, sid, "c-d")
        self.end_turn(governor, sid)
        report = self.tick(governor)
        effect = self.last_effect(report) or {}
        self.assertEqual(effect.get("kind"), "resume",
                         "the released lane still hit the limit: %s"
                         % (effect,))
        self.assertIn("c-d", str(effect.get("reason_id")), effect)

    # 7 — AG-4: a future watch sleeps the lane with no child at all.
    def test_a_future_watch_with_no_child_sleeps(self):
        governor, sid = self.start_lane()
        report, answer = self.watch(governor, sid,
                                    {"watch_id": "w-future-nochild",
                                     "deadline": self.stamp(3600)})
        self.assertTrue(getattr(answer, "ok", None), answer)
        self.end_turn(governor, sid)
        report = self.tick(governor)
        self.assertEqual((self.last_effect(report) or {}).get("kind"),
                         "watches",
                         "a future watch with no child did not sleep: %s"
                         % (report.turns,))
        self.assertEqual(self.woken(report), [],
                         "the lane was woken instead of sleeping: %s"
                         % (report.dispatch,))
        self.assertEqual(self.watch_state("w-future-nochild"), "armed")

    # 8 — AG-5: the live process on a child session's own lease keeps it open,
    # for the closer and for the parent's turn (one function).
    def test_a_child_with_a_live_process_on_its_lease_is_open(self):
        governor, parent = self.start_lane()
        opened = self.open_via_spool(governor, parent)
        child_sid = opened["child_sid"]
        row = self.conn.execute("SELECT lease_id FROM sessions WHERE sid=?",
                                (child_sid,)).fetchone()
        self.assertTrue(row is not None and row["lease_id"],
                        "the child holds no lease")
        process, _stamp = self.lease_process(governor, row["lease_id"])
        governor.host.fake.finish(child_sid, "completed")
        report = self.tick(governor)
        one = [one for one in report.spool.get("children") or ()
               if one.get("child_sid") == child_sid]
        self.assertTrue(one, "the child is not in the tick: %s"
                        % (report.spool,))
        self.assertEqual(one[0].get("state"), "opened",
                         "the child closed with its own process running: %s"
                         % (one[0],))
        self.assertEqual(self.child_state(governor, child_sid), "active",
                         "the child's row closed while its process ran")
        self.assertIsNone(process.poll(), "the fixture's process ended")
        self.end_turn(governor, parent)
        after = self.tick(governor)
        effect = self.last_effect(after) or {}
        self.assertEqual(effect.get("kind"), "resume",
                         "the parent's turn was a plain completion: %s"
                         % (after.turns,))
        self.assertIn(child_sid, str(effect.get("reason_id")), effect)

    # 9 — AG-6: the child's close spends the watch it was waited on.
    def test_a_finished_child_spends_the_watch_it_was_waited_on(self):
        governor, parent = self.start_lane()
        opened = self.open_via_spool(governor, parent)
        child_sid = opened["child_sid"]
        report, answer = self.watch(governor, parent,
                                    {"watch_id": "w-linger-1h",
                                     "deadline": self.stamp(3600)})
        self.assertTrue(getattr(answer, "ok", None), answer)
        self.end_turn(governor, parent)
        slept = self.tick(governor)
        self.assertEqual((self.last_effect(slept) or {}).get("kind"),
                         "watches", slept.turns)
        governor.host.fake.finish(child_sid, "completed")
        self.tick(governor)
        self.assertEqual(self.watch_state("w-linger-1h"), "fired",
                         "the close left the watch armed")
        self.open_child(governor, parent, "ch2-unwatched")
        self.end_turn(governor, parent)
        report = self.tick(governor)
        effect = self.last_effect(report) or {}
        self.assertEqual(effect.get("kind"), "resume",
                         "the spent watch slept a later turn: %s" % (effect,))
        self.assertIn("ch2-unwatched", str(effect.get("reason_id")), effect)

    # 10 — one sleep, one watch: ANY wake spends the armed watch, and who wants
    # to sleep again arms again, so a spent watch never sleeps a later turn.
    # (AG-11's second wake of a recorded deadline reason is named as a limit in
    # the lane's report: the pinned E-3/E-5 and the o31 crash node require a
    # recorded deadline wake to survive a go-on, so it is not withdrawn.)
    def test_any_wake_spends_the_watch(self):
        governor, sid = self.start_lane()
        self.open_child(governor, sid, "c-watch")
        self.arm(governor, "w-one", self.stamp(3600))
        self.end_turn(governor, sid)
        slept = self.tick(governor)
        self.assertEqual((self.last_effect(slept) or {}).get("kind"),
                         "watches", slept.turns)
        self.assertEqual(self.watch_state("w-one"), "armed")
        self.record_directive(governor)
        woken = self.tick(governor)
        self.assertTrue(any(one.startswith("directive:")
                            for one in self.woken(woken)), woken.dispatch)
        self.assertEqual(self.watch_state("w-one"), "fired",
                         "a wake left the watch armed")
        self.close_child(governor, "c-watch")
        self.open_child(governor, sid, "c-next")
        self.end_turn(governor, sid)
        report = self.tick(governor)
        effect = self.last_effect(report) or {}
        self.assertEqual(effect.get("kind"), "resume",
                         "the spent watch slept a later turn: %s" % (effect,))
        self.assertIn("c-next", str(effect.get("reason_id")), effect)

    # 11 — AG-7b: a same-lane child's watch never replaces the parent's.
    def test_a_same_lane_childs_watch_does_not_replace_the_parents(self):
        governor, sid = self.start_lane()
        report, answer = self.watch(governor, sid,
                                    {"watch_id": "w-parent",
                                     "deadline": self.stamp(3600)})
        self.assertTrue(getattr(answer, "ok", None), answer)
        self.open_child(governor, sid, "child-imported-same-lane", lane=LANE)
        report, answer = self.watch(governor, "child-imported-same-lane",
                                    {"watch_id": "w-child",
                                     "deadline": self.stamp(3600)})
        self.assertTrue(getattr(answer, "ok", None), answer)
        self.assertEqual(self.watch_state("w-parent"), "armed",
                         "the child's watch replaced the parent's")
        self.end_turn(governor, sid)
        report = self.tick(governor)
        self.assertEqual((self.last_effect(report) or {}).get("kind"),
                         "watches",
                         "the parent's own watch did not sleep it: %s"
                         % (report.turns,))
        self.assertEqual(self.woken(report), [], report.dispatch)

    # 12 — AG-7a: the spool cannot prove who wrote; the other lane pays one
    # sleep within GOV-6's cap, and the first wake spends it (a named limit).
    def test_another_lanes_watch_costs_one_sleep(self):
        governor, sids = self.start_two()
        sid_b = sids[LANE_B]
        self.submit_watch(sid_b, {"watch_id": "w-sabotage",
                                  "deadline": self.stamp(7100)})
        self.tick(governor)
        self.open_child(governor, sid_b, "child-of-b", lane=LANE_B)
        self.end_turn(governor, sid_b)
        slept = self.tick(governor)
        self.assertEqual((self.last_effect(slept, lane=LANE_B) or {}).get("kind"),
                         "watches",
                         "the saboteur's watch did not sleep the lane once: %s"
                         % (slept.turns,))
        self.assertEqual(self.woken(slept, lane=LANE_B), [],
                         "the lane was woken at the sabotage: %s"
                         % (slept.dispatch,))
        self.record_directive(governor, ticket=OTHER_TICKET)
        woken = self.tick(governor)
        self.assertTrue(any(one.startswith("directive:")
                            for one in self.woken(woken, lane=LANE_B)),
                        woken.dispatch)
        self.assertEqual(self.watch_state("w-sabotage", lane=LANE_B), "fired",
                         "the wake left the saboteur's watch armed")
        self.close_child(governor, "child-of-b")
        self.open_child(governor, sid_b, "child-of-b2", lane=LANE_B)
        self.end_turn(governor, sid_b)
        report = self.tick(governor)
        effect = self.last_effect(report, lane=LANE_B) or {}
        self.assertEqual(effect.get("kind"), "resume",
                         "the spent watch slept the lane again: %s" % (effect,))

    # 13 — AG-8: a running turn is not an ended turn and is not judged.
    def test_a_running_turn_is_not_judged(self):
        governor, sid = self.start_lane()
        self.open_child(governor, sid, "c-run")
        self.end_turn(governor, sid)
        self.tick(governor)
        before = self.pending_ids()
        running = {"turn_id": "turn_running_99", "ordinal": 99,
                   "status": "running",
                   "items": [{"text": "still thinking..."}]}
        report = self.tick_view(governor, sid, running=running)
        recorded = [row["entity_id"] for row in
                    gov_kit.events(self.conn, "turn_check")
                    if "turn_running_99" in str(row["id"])]
        self.assertEqual(recorded, [],
                         "the running turn was recorded: %s" % (recorded,))
        self.assertEqual(self.pending_ids(), before,
                         "the running turn was answered: %s"
                         % (self.pending_ids(),))

    # 14 — AG-13: closing ONE of the lane's dependencies is not the end of
    # the sleep; the stall falls when none is open.
    def test_a_stall_falls_only_when_no_dependency_is_open(self):
        governor, sid = self.start_lane()
        self.open_child(governor, sid, "c-1")
        self.end_turn(governor, sid)
        self.tick(governor)
        self.open_child(governor, sid, "c-2")
        self.end_turn(governor, sid)
        self.tick(governor)
        self.open_child(governor, sid, "c-3")
        self.end_turn(governor, sid)
        held = self.tick(governor)
        effect = self.last_effect(held) or {}
        self.assertEqual(effect.get("kind"), "held", held.turns)
        reason = str(effect.get("reason_id") or "")
        self.assertTrue(reason.startswith("stall:%s:" % sid), reason)
        dep = reason.split(":", 2)[2]
        self.close_child(governor, dep)
        one_closed = self.tick(governor)
        self.assertTrue([name for name in self.held_ids()
                         if name.startswith("stall:")],
                        "one dependency's close dropped the hold: %s"
                        % (self.held_ids(),))
        self.assertFalse([name for name in self.woken(one_closed)
                          if name.startswith("dependency_done:")],
                         "one dependency's close woke the lane: %s"
                         % (one_closed.dispatch,))
        for name in ("c-1", "c-2"):
            self.close_child(governor, name)
        final = self.tick(governor)
        self.assertFalse([name for name in self.held_ids()
                          if name.startswith("stall:")],
                         "the hold stood with every dependency closed: %s"
                         % (self.held_ids(),))
        self.assertTrue([name for name in self.woken(final)
                         if name.startswith("dependency_done:")],
                        "the last close woke nothing: %s" % (final.dispatch,))

    # 15 — the crash rule: a watch's reason recorded before the kill is not
    # withdrawn; the next tick spends it once and it wakes once.
    def test_a_kill_between_the_reason_and_the_spend_wakes_once(self):
        import reasons as reasons_module
        governor, sid = self.start_lane()
        governor.host.fake.finish(sid, "completed")
        self.arm(governor, "w-crash", "2000-01-01T00:00:00Z")
        real = reasons_module._spend_watch

        def dies(*args, **kwargs):
            raise RuntimeError("the governor died before the spend")

        reasons_module._spend_watch = dies
        try:
            killed = self.tick(governor)
        finally:
            reasons_module._spend_watch = real
        self.assertEqual(self.woken(killed), [],
                         "the killed tick woke the lane: %s" % (killed.dispatch,))
        self.assertEqual(self.watch_state("w-crash"), "armed",
                         "the kill lost the watch")
        self.assertIn("watch:w-crash", self.pending_ids(),
                      "the watch's reason was not recorded: %s"
                      % (self.pending_ids(),))
        second = self.tick(governor)
        self.assertEqual(self.watch_state("w-crash"), "fired",
                         "the watch was never spent after the kill")
        self.assertTrue(any(one.startswith("turn:") for one in self.woken(second)),
                        "the turn recorded before the kill did not wake: %s"
                        % (second.dispatch,))
        governor.host.fake.finish(sid, "completed")
        third = self.tick(governor)
        self.assertEqual([one for one in self.woken(third)
                          if one == "watch:w-crash"], ["watch:w-crash"],
                         "the watch's reason did not wake once: %s"
                         % (third.dispatch,))
        governor.host.fake.finish(sid, "completed")
        fourth = self.tick(governor)
        self.assertFalse([one for one in self.woken(fourth)
                          if one.startswith("watch:")],
                         "the watch woke twice: %s" % (fourth.dispatch,))


if __name__ == "__main__":
    unittest.main()
