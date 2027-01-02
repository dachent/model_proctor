#!/usr/bin/env python3
"""GOV-4 r3: a stop that stays stopped — the lead's A to E.

The outside read (`read-x-15b.md`) refused the identity rule twice: it asked the
**newest stop row** which turn a stop found, and that reading is one row's
answer to a question about two episodes. The rule this file states:

* **A.** Before anything is sent to a lane, dispatch asks two facts about
  **now**: does a standing hold of the register cover this lane's stop, whatever
  other stop rows exist; and is a **cancel** episode that names this session
  still open (neither closed nor given up). While either stands nothing is sent
  and nothing is consumed, and what the owner writes meanwhile waits and goes
  out once after it.
* **B.** A **cancel** settles whatever the sweep finds ended in a session it
  names, while the episode is open or in the very tick that ends it: no go-on,
  no question's or dependency's resume, no provider retry — no identity needed,
  so an unreadable first pass or a queued prompt that moved up changes nothing.
  A turn first seen ended in a later tick is an ordinary one; only a cancel that
  **gave up** keeps the turn still running at its last pass. Reasons pending
  from before the episode's first row are dropped, in every lane of the named
  tree, once.
* **C.** A **hold** drops nothing: on release the interrupted turn gets one
  go-on, and an unsent first prompt is sent.
* **D.** A cancel and a hold on one scope are two episodes, each carried to its
  own end; neither hides the other, and their rows never share a key.
* **E.** A row from before this change: an episode's beginning is its first row,
  looked up, never the previous pass.

Every node drives the real `Governor.tick()`, one per defect of the reader's
list, 1 to 6, plus the tree's own "0 processes and tasks remain", a crash
between passes and an unreadable read-back.

Run: python -m unittest test_gov_stop_stands -v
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
from gov_kit import GovCase  # noqa: E402,F401 - the counter reads a base by name

import interfaces as ifc  # noqa: E402
import reasons  # noqa: E402
import test_gov_stop_settles as r0  # noqa: E402
import test_gov_stop_settles_r1 as r1  # noqa: E402

LANE = r0.LANE
SID = r0.SID
TICKET = gov_kit.adapter_doubles.TICKET


class Base(r1.Base):
    """r1's fixtures, plus reading the stop's own episodes and the sends."""

    # -- the ledger ---------------------------------------------------------
    def stop_rows(self):
        """Every stop row, oldest first, as data (its id and ledger `seq` too)."""
        out = []
        for row in self.conn.execute(
                "SELECT id, seq, at, entity_id, payload FROM events "
                "WHERE entity_type='stop' ORDER BY seq").fetchall():
            body = json.loads(row["payload"] or "{}")
            body.update({"event": row["id"], "seq": int(row["seq"]),
                         "scope": row["entity_id"], "at": row["at"]})
            out.append(body)
        return out

    def episodes(self, scope=LANE):
        """The newest row of **each** episode of one scope, by its own key (D)."""
        latest = {}
        for one in self.stop_rows():
            if one.get("scope") != scope:
                continue
            latest[(one["scope"], one.get("episode") or "")] = one
        return latest

    def episode(self, episode, scope=LANE):
        """One episode's newest row, as data ({} when it never wrote one)."""
        return self.episodes(scope).get((scope, episode)) or {}

    def reason_rows(self, reason_id):
        """Every row of one reason, oldest first, as data."""
        out = []
        for row in self.conn.execute(
                "SELECT payload FROM events WHERE entity_type='wake_reason' "
                "ORDER BY seq").fetchall():
            body = json.loads(row["payload"] or "{}")
            if body.get("reason_id") == reason_id:
                out.append(body)
        return out

    # -- what was sent, and the stop's state at that moment ------------------
    def watch(self, governor):
        """Every wake this governor makes, with the stop read at that moment.

        The hard part of the reader's hardening: a count of prompts cannot tell
        an early send from a deferred one, so each send carries the state it
        found — the standing holds, and every episode's state.
        """
        if getattr(self, "_sends", None) is not None:
            return self._sends
        import hold_eval
        saved = governor.host.wake
        seen = []
        self._sends = seen

        def wake(sid, text, prompt_id, **kwargs):
            try:
                holds = [str(getattr(one, "hold_id", ""))
                         for one in hold_eval.active(governor.register())]
            except Exception:                  # noqa: BLE001 - an unreadable hold
                holds = ["<unreadable>"]
            seen.append({"sid": sid, "prompt_id": prompt_id,
                         "holds": holds,
                         "episodes": {key[1]: one.get("state")
                                      for key, one in self.episodes().items()}})
            return saved(sid, text, prompt_id, **kwargs)
        governor.host.wake = wake
        self.addCleanup(lambda: setattr(governor.host, "wake", saved))
        return seen

    def assert_never_sent_while_open(self, seen):
        """No send happened while a cancel of this lane was open (A)."""
        for one in seen:
            open_now = [name for name, state in one["episodes"].items()
                        if state == "open" and str(name).startswith("cancel:")]
            self.assertEqual(open_now, [],
                             "the governor sent while the cancel was open: %s"
                             % (one,))

    def assert_never_sent_while_held(self, seen):
        """No send happened while a hold of the register stood (A)."""
        for one in seen:
            self.assertEqual(one["holds"], [],
                             "the governor sent while the hold stood: %s"
                             % (one,))

    # -- the tree -----------------------------------------------------------
    def tree_sids(self):
        """Every session of the tree the store knows, children included."""
        return [row[0] for row in self.conn.execute(
            "SELECT sid FROM sessions ORDER BY sid").fetchall()]

    def tree_state(self, governor):
        """Every session of the tree as the host holds it now (GOV-4)."""
        out = []
        for sid in self.tree_sids():
            record = governor.host.session(sid)
            queue = governor.host.prompts(sid)
            active = getattr(queue, "active", None)
            turns = [one for one in (governor.host.turns(sid) or ())
                     if isinstance(one, dict)]
            out.append({
                "sid": sid,
                "activity": getattr(record, "activity", None),
                "active": (active or {}).get("prompt_id")
                if isinstance(active, dict) else None,
                "queued": [one.get("prompt_id") for one in
                           (getattr(queue, "queued", ()) or ())],
                "running": [one.get("turn_id") for one in turns
                            if str(one.get("status") or "").lower() == "running"]})
        return out

    # -- fixtures the defects need -----------------------------------------
    def owner_line_without_the_input_row(
            self, governor, ticket=TICKET, ruling="r-1", directive="d-1"):
        """The owner's directive as a register write only, with no ledger row.

        Its age is then unreadable (`gov/reasons.py::_input_seq` answers None),
        so no rule about age can place it: only a fact about **now** can.
        """
        import hashlib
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
        return "directive:%s" % directive

    def legacy_row(self, sid, state, passes, at, episode="cancel:legacy",
                   scope=LANE):
        """A stop row of a build before this one: no `opened`, its own passes."""
        import ledger as ledger_module
        body = {"state": state, "scope": scope, "why": "a row of an older build",
                "episode": episode, "passes": passes, "stepped": "abort",
                "sessions_named": [sid], "active": [], "survivors": [],
                "failures": [], "readback": {}, "aborted": [],
                "abort_refusals": [], "processes_recorded": [],
                "proven": {"quiet": False}}
        ledger = ledger_module.Ledger(conn=self.conn)
        ledger.append(self.conn, ifc.Event(
            event_id="stop:%s:%s:p%d" % (scope, at, passes), kind="state",
            entity_type="stop", entity_id=str(scope), at=at,
            actor="governor", actor_role="governor", payload=body),
            ledger.current_revision(self.conn, "stop", str(scope)))
        return episode

    def fail_naming(self, kind="both"):
        """The stop's own naming read cannot be read (defect 5's first pass).

        `both`: neither the turn list nor the queue answers, so the row names
        nothing at all. `turns`: the queue answers and the turn list does not —
        the prompt-only naming the reader's retry case used.
        """
        import stop as stop_module
        saved = stop_module._named_work

        def named(host, settled):
            class NoTurns:
                def turns(self, sid):
                    raise ifc.InterfaceRefused(
                        "host", "turns", ifc.ADAPTER_UNKNOWN,
                        "the turn list cannot be read")

                def prompts(self, sid):
                    if kind == "turns":
                        return host.prompts(sid)
                    raise ifc.InterfaceRefused(
                        "host", "prompts", ifc.ADAPTER_UNKNOWN,
                        "the queue cannot be read")
            return saved(NoTurns(), settled)
        stop_module._named_work = named
        self.addCleanup(lambda: setattr(stop_module, "_named_work", saved))

    def fail_readback(self, times=1):
        """The stop's own read-back cannot be read: a pass that proves nothing."""
        import stop as stop_module
        saved = stop_module.read_tree
        left = {"n": times}

        def read_tree(*args, **kwargs):
            if left["n"] > 0:
                left["n"] -= 1
                raise stop_module.StopRefused("readback", ifc.ADAPTER_UNKNOWN,
                                              "the tree cannot be read")
            return saved(*args, **kwargs)
        stop_module.read_tree = read_tree
        self.addCleanup(lambda: setattr(stop_module, "read_tree", saved))

    def tick_at_one_instant(self, governor, seconds=-3600.0):
        """One tick at one instant, in the past: the moment a collision needs.

        A cancel applied in the spool and a hold's pass in the hold stage both
        write a stop row in one tick, and rows only share a key when they share
        the moment (`stop:<scope>:<episode>:<at>:<suffix>`). The reader's run had
        them in one second; this tick makes that moment one, and a stamp in the
        past leaves every later pass past GOV-4's own wait. The clock is the
        fixture's again after it.
        """
        import clock as clock_module
        saved = governor._clock.at
        governor._clock.set(clock_module.after(governor.now(), seconds))
        try:
            return self.tick(governor)
        finally:
            governor._clock.set(saved)

    def turn_id(self, governor, sid):
        """The turn the fixture put on the session, as the host holds it now."""
        return str(((governor.host.fake.sessions.get(sid) or {}).get("turn")
                    or {}).get("turn_id") or "")

    def pass_wait(self, seconds=2.1):
        """Wait out GOV-4's own wait, so the next tick takes the next pass."""
        time.sleep(seconds)


class Hold(Base):
    """Defect 1: nothing is sent while a standing hold covers the lane's stop."""

    def test_a_standing_hold_withholds_the_send_though_a_cancel_is_the_newest_row(self):
        governor = self.governor()
        sid = self.lane_idle(governor)
        register, hold = self.hold_on_stop(governor)
        self.cancel(governor)                        # one moment, two episodes
        reason_id = self.owner_line_without_the_input_row(governor)
        arrived = len(governor.host.fake.requests)
        seen = self.watch(governor)
        self.tick_at_one_instant(governor)           # both stop, and the register holds
        after = self.prompts(governor, sid, arrived)
        self.assertEqual(after, [],
                         "the governor sent to the lane while the hold stood: %s"
                         % ([one.get("path") for one in after],))
        self.assert_never_sent_while_held(seen)
        self.assertEqual(self.reason_state(reason_id).get("state"),
                         reasons.PENDING,
                         "the hold consumed the owner's line: %s"
                         % (self.reason_state(reason_id),))
        self.assertEqual(self.episode("hold:%s" % hold.hold_id).get("state"),
                         "closed", self.episode("hold:%s" % hold.hold_id))
        cancel_row = self.episode("cancel:stop-1")
        self.assertEqual(cancel_row.get("state"), "closed", cancel_row)
        prompt_id = self.reason_state(reason_id).get("prompt_id")
        self.release(register, hold)
        self.tick(governor)
        after = self.prompts(governor, sid, arrived)
        got = [one for one in after if str(prompt_id) in str(one.get("path"))]
        self.assertEqual(len(got), 1,
                         "the owner's line was not sent once on release: %s"
                         % ([one.get("path") for one in after],))


class Window(Base):
    """Defect 2: a cancel consumes no fresh instruction before it ends."""

    def test_the_owner_s_line_inside_the_window_waits_and_goes_out_once(self):
        governor = self.governor()
        sid = self.lane_idle(governor)                # the parent: idle, wakable
        child = self.child_session(governor, parent=sid)   # the child keeps it open
        self.cancel(governor)
        self.tick(governor)                           # pass 1: nothing aborted
        row = self.episode("cancel:stop-1")
        self.assertEqual(row.get("state"), "open",
                         "the fixture's first pass proved the stop: %s" % (row,))
        reason_id = self.owner_line_without_the_input_row(governor)
        arrived = len(governor.host.fake.requests)
        seen = self.watch(governor)
        governor.host.fake.ignore_cancel = True       # the child's turn survives
        try:
            self.tick(governor)                       # pass 2: still open
        finally:
            governor.host.fake.ignore_cancel = False
        self.assertEqual(self.episode("cancel:stop-1").get("state"), "open",
                         "the fixture's second pass proved the stop: %s"
                         % (self.episode("cancel:stop-1"),))
        self.assertEqual(self.prompts(governor, sid, arrived), [],
                         "the owner's line was sent while the cancel was open: %s"
                         % ([one.get("path") for one in
                             self.prompts(governor, sid, arrived)],))
        self.assert_never_sent_while_open(seen)
        self.assertEqual(self.reason_state(reason_id).get("state"),
                         reasons.PENDING,
                         "the open cancel consumed the owner's line: %s"
                         % (self.reason_state(reason_id),))
        governor.host.fake.finish(child, "interrupted")
        self.ticks_until_closed(governor)
        self.assertEqual(self.episode("cancel:stop-1").get("state"), "closed",
                         self.episode("cancel:stop-1"))
        self.tick(governor)
        prompt_id = self.reason_state(reason_id).get("prompt_id")
        after = self.prompts(governor, sid, arrived)
        got = [one for one in after if str(prompt_id) in str(one.get("path"))]
        self.assertEqual(len(got), 1,
                         "the owner's line did not go out once after the cancel: "
                         "%s" % ([one.get("path") for one in after],))
        self.assert_never_sent_while_open(seen)


class Legacy(Base):
    """Defect 3 / E: an episode's beginning is its first row, looked up."""

    def test_the_beginning_is_the_first_row_not_the_previous_pass(self):
        governor = self.governor()
        sid = self.lane_idle(governor)
        self.legacy_row(sid, "open", 1, "2027-01-01T00:00:10Z")
        reason_id = self.owner_line(governor)         # between the two rows
        self.legacy_row(sid, "open", 2, "2027-01-01T00:00:20Z")
        arrived = len(governor.host.fake.requests)
        self.tick(governor)                           # the episode's next pass
        row = self.episode("cancel:legacy")
        self.assertEqual(row.get("state"), "closed",
                         "the legacy episode did not close: %s" % (row,))
        prompt_id = self.reason_state(reason_id).get("prompt_id")
        after = self.prompts(governor, sid, arrived)
        got = [one for one in after if str(prompt_id) in str(one.get("path"))]
        self.assertEqual(len(got), 1,
                         "the owner's line written between the episode's rows was "
                         "read as older than its previous pass: %s (%s)"
                         % ([one.get("path") for one in after],
                            self.reason_state(reason_id)))


class Two(Base):
    """Defect 4 / D: a cancel and a hold are two episodes on one scope."""

    def test_a_cancel_and_a_hold_at_one_moment_keep_their_own_rows(self):
        governor = self.governor()
        sid = self.lane_with_a_queue(governor)
        before = self.waiting_reason(governor, sid=sid)
        register, hold = self.hold_on_stop(governor)   # a second episode, one scope
        self.cancel(governor)
        seen = self.watch(governor)
        arrived = len(governor.host.fake.requests)
        report = self.tick_at_one_instant(governor)    # both take their first pass
        rows = [one for one in self.stop_rows()
                if one.get("at") == report.at]
        episodes = sorted(str(one.get("episode") or "") for one in rows)
        self.assertEqual(episodes,
                         sorted(["cancel:stop-1", "hold:%s" % hold.hold_id]),
                         "the two episodes share a row: %s" % (rows,))
        for _ in range(3):
            self.pass_wait()
            self.tick(governor)
        cancel_row = self.episode("cancel:stop-1")
        hold_row = self.episode("hold:%s" % hold.hold_id)
        self.assertEqual(cancel_row.get("state"), "closed",
                         "the hold hid the open cancel: %s" % (cancel_row,))
        self.assertEqual(hold_row.get("state"), "closed",
                         "the hold's own stop did not close: %s" % (hold_row,))
        self.assertNotEqual(cancel_row.get("event"), hold_row.get("event"),
                            "the two episodes share a row: %s / %s"
                            % (cancel_row.get("event"), hold_row.get("event")))
        self.assert_never_sent_while_held(seen)
        self.release(register, hold)
        self.tick(governor)
        settled = self.reason_state(before["reason_id"])
        self.assertEqual(settled.get("state"), reasons.DROPPED,
                         "what the cancel dropped came back after the release: %s"
                         % (settled,))
        prompt_id = before.get("prompt_id")
        after = self.prompts(governor, sid, arrived)
        self.assertEqual([one for one in after
                          if str(prompt_id) in str(one.get("path"))], [],
                         "the release sent what the cancel had settled: %s"
                         % ([one.get("path") for one in after],))


class Identity(Base):
    """Defect 5 / B: the window, not the first pass's naming."""

    def test_an_unreadable_first_pass_does_not_let_the_turn_go_on(self):
        governor = self.governor()
        sid = self.lane_with_a_queue(governor, queued=False)
        self.fail_naming()
        arrived = len(governor.host.fake.requests)
        self.cancel(governor)
        self.ticks_until_closed(governor)
        row = self.episode("cancel:stop-1")
        self.assertEqual(row.get("state"), "closed", row)
        named = row.get("active") or []
        self.assertTrue(named and not named[0].get("turn")
                        and not named[0].get("prompt"),
                        "the fixture's naming read answered after all: %s"
                        % (named,))
        for _ in range(2):
            self.pass_wait()
            self.tick(governor)
        after = self.prompts(governor, sid, arrived)
        self.assertEqual(after, [],
                         "the governor told the turn its own stop ended to go "
                         "on: %s" % ([one.get("path") for one in after],))

    def test_a_turn_found_ended_in_the_window_is_not_told_to_go_on(self):
        governor = self.governor()
        sid = self.lane_with_a_queue(governor)         # a turn, and p-2 queued
        turn = self.turn_id(governor, sid)
        governor.host.fake.finish(sid, "completed")    # it ends; the queue moves up
        self.cancel(governor)
        arrived = len(governor.host.fake.requests)
        seen = self.watch(governor)
        self.tick(governor)
        self.assertEqual(self.episode("cancel:stop-1").get("state"), "open",
                         self.episode("cancel:stop-1"))
        self.ticks_until_closed(governor)
        reason = self.reason_state("turn:%s:%s" % (sid, turn))
        self.assertEqual(reason.get("state"), reasons.DROPPED,
                         "the turn found ended in the cancel's window was told "
                         "to go on: %s" % (reason,))
        self.assertEqual(self.prompts(governor, sid, arrived), [],
                         "the governor prompted the lane its cancel covered: %s"
                         % ([one.get("path") for one in
                             self.prompts(governor, sid, arrived)],))
        self.assert_never_sent_while_open(seen)


class Retry(Base):
    """Defect 6: a stop settles the retry of the turn it found, by name."""

    def test_the_provider_retry_of_the_found_turn_is_settled(self):
        governor = self.governor(retry={"wait_base_s": 0})
        sid = self.lane_with_a_queue(governor, queued=False)
        turn = self.turn_id(governor, sid)
        self.fail_naming(kind="turns")                 # the naming: prompt only
        self.cancel(governor)
        self.tick(governor)                            # pass 1: open
        self.assertEqual(self.episode("cancel:stop-1").get("state"), "open",
                         self.episode("cancel:stop-1"))
        governor.host.fake.finish(sid, "failed",
                                  error={"status_code": 429,
                                         "code": "rate_limited",
                                         "message": "rate limited"})
        arrived = len(governor.host.fake.requests)
        self.ticks_until_closed(governor)
        self.pass_wait()
        self.tick(governor)
        reason = self.reason_state("provider:%s:%s" % (sid, turn))
        self.assertEqual(reason.get("state"), reasons.DROPPED,
                         "the provider retry of the turn the stop found was not "
                         "settled: %s" % (reason,))
        self.assertEqual(self.prompts(governor, sid, arrived), [],
                         "the governor woke the lane with the provider retry: %s"
                         % ([one.get("path") for one in
                             self.prompts(governor, sid, arrived)],))


class Tree(Base):
    """GOV-4's sentence: 0 processes and tasks remain, for every session."""

    def test_no_turn_runs_and_no_prompt_queues_in_any_session_after_the_tick(self):
        governor = self.governor()
        sid = self.lane_with_a_queue(governor)
        child = self.child_session(governor, parent=sid)
        self.fail_naming()
        self.cancel(governor)
        self.ticks_until_closed(governor)
        self.assertEqual(self.episode("cancel:stop-1").get("state"), "closed",
                         self.episode("cancel:stop-1"))
        self.pass_wait()
        self.tick(governor)                            # the tick after the stop
        state = self.tree_state(governor)
        self.assertEqual([one["sid"] for one in state], sorted([sid, child]),
                         "the fixture's tree is not these sessions: %s"
                         % (state,))
        for one in state:
            self.assertEqual(one["running"], [],
                             "%s: a turn is still running: %s"
                             % (one["sid"], (one, state)))
            self.assertEqual(one["queued"], [],
                             "%s: a prompt is still queued: %s"
                             % (one["sid"], (one, state)))
            self.assertIsNone(one["active"],
                              "%s: a prompt is still active: %s"
                              % (one["sid"], (one, state)))
            self.assertEqual(one["activity"], "idle",
                             "%s: the session is not idle: %s"
                             % (one["sid"], (one, state)))


class Crash(Base):
    """A death between the passes: nothing twice, nothing withdrawn."""

    def test_a_restart_between_the_passes_settles_once_and_loses_nothing(self):
        governor = self.governor()
        sid = self.lane_with_a_queue(governor, queued=False)
        turn = self.turn_id(governor, sid)
        self.cancel(governor)
        self.tick(governor)                            # pass 1: open
        self.assertEqual(self.episode("cancel:stop-1").get("state"), "open",
                         self.episode("cancel:stop-1"))
        reason_id = self.owner_line(governor)          # written between the passes
        sessions = governor.host.fake.sessions
        try:
            governor.close()                           # the process dies here
        except Exception:                              # noqa: BLE001 - already gone
            pass
        fresh = self.governor()
        fresh.host.fake.sessions.update(sessions)
        arrived = len(fresh.host.fake.requests)
        self.ticks_until_closed(fresh)
        self.assertEqual(self.episode("cancel:stop-1").get("state"), "closed",
                         self.episode("cancel:stop-1"))
        self.tick(fresh)
        self.assertEqual(
            len([one for one in self.reason_rows("turn:%s:%s" % (sid, turn))
                 if one.get("state") == reasons.DROPPED]), 1,
            "the same reason was settled twice or not at all: %s"
            % (self.reason_rows("turn:%s:%s" % (sid, turn)),))
        prompt_id = self.reason_state(reason_id).get("prompt_id")
        after = self.prompts(fresh, sid, arrived)
        got = [one for one in after if str(prompt_id) in str(one.get("path"))]
        self.assertEqual(len(got), 1,
                         "the owner's line written between the passes was lost: "
                         "%s (%s)" % ([one.get("path") for one in after],
                                      self.reason_state(reason_id)))


class Named(Base):
    """What cannot be read is held and named, and nothing is sent on it."""

    def test_an_unreadable_read_back_keeps_the_episode_open_and_names_it(self):
        governor = self.governor()
        sid = self.lane_with_a_queue(governor, queued=False)
        self.cancel(governor)
        self.tick(governor)                            # pass 1: open
        self.assertEqual(self.episode("cancel:stop-1").get("state"), "open",
                         self.episode("cancel:stop-1"))
        arrived = len(governor.host.fake.requests)
        seen = self.watch(governor)
        self.fail_readback()
        self.pass_wait()
        self.tick(governor)                            # pass 2: the read fails
        row = self.episode("cancel:stop-1")
        self.assertEqual(row.get("state"), "open",
                         "a pass that could not read closed the episode: %s"
                         % (row,))
        self.assertIn("the tree cannot be read", " ".join(
            str(one) for one in (row.get("failures") or ())),
            "the episode does not name the read that failed: %s" % (row,))
        self.assert_never_sent_while_open(seen)
        self.ticks_until_closed(governor)
        self.assertEqual(self.episode("cancel:stop-1").get("state"), "closed",
                         self.episode("cancel:stop-1"))
        after = self.prompts(governor, sid, arrived)
        self.assertEqual(after, [],
                         "the governor sent after a pass it could not read: %s"
                         % ([one.get("path") for one in after],))


if __name__ == "__main__":
    unittest.main()
