#!/usr/bin/env python3
"""The wake's own identity (lane F-30, S4-O48): BD-1, BD-2, BD-3.

Three blockers of `S4-repairs-review-18.md` Part BD, each through the real
`Governor.tick()` on the kit's fake host (nothing here calls a helper the tick
does not call):

| clause | what the node proves |
|---|---|
| BD-1 | a wake's prompt id is the reason's own ledger id, one to one: two watches whose names differ only by a space are two host prompts |
| BD-2 | a turn whose judgement was "held: something could not be read" is not judged: every tick asks it again until the facts are readable, then it gets the ordinary answer once |
| BD-3 | whether a watch still counts is derived from the ledger: a watch armed before the lane's own newest recorded wake is spent, so a crash between the wake and its spend changes nothing — killed at every write boundary of the wake |

Run: python -m unittest discover -s packages/arguspilot/tests -p "test_o48_wake_identity.py" -v
"""
import contextlib
import hashlib
import itertools
import json
import os
import subprocess
import sys
import time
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
from gov_kit import GovCase  # noqa: E402

LANE = "s7a/lane-a"
TICKET = adapter_doubles.TICKET
NORMAL = "I passed it on; the child carries it."
#: Ids a fixture makes come from a counter of the process, never from the clock:
#: GitHub's Windows clock is coarse, and two calls in one tick get one number.
_IDS = itertools.count(1)


class Base(GovCase):
    """The kit's start path and the few reads these three nodes need."""

    def start_lane(self, **over):
        governor = self.governor(**over)
        report = self.tick(governor)
        for one in report.dispatch.get("started") or ():
            if one.get("lane") == LANE:
                return governor, one["session_id"]
        raise AssertionError("the lane did not start: %s" % (report.dispatch,))

    def _fresh(self):
        """A root of this row's own (the table's own idiom)."""
        roots = gov_kit.Roots(revision=gov_kit.REVISION)
        self.addCleanup(roots.close)
        conn = roots.migrated_store()
        self.addCleanup(conn.close)
        self.roots, self.conn = roots, conn
        wt = roots.tmp / "wt"
        wt.mkdir(parents=True, exist_ok=True)
        os.environ["BVH_PATH_WT"] = str(wt)

    @staticmethod
    def stamp(seconds=0):
        moment = datetime.now(timezone.utc) + timedelta(seconds=seconds)
        return moment.strftime("%Y-%m-%dT%H:%M:%SZ")

    def new_turn(self, governor, sid, text=NORMAL, outcome="completed",
                 error=None):
        """One more turn on the session: end what runs, start and end one."""
        fake = governor.host.fake
        one = fake.sessions[sid]
        if one.get("turn"):
            fake.finish(sid, "completed")
        fake._prompt(one, "p-%d" % next(_IDS),
                     {"content": [{"type": "text", "text": text}]})
        fake.finish(sid, outcome, error=error)

    def finish(self, governor, sid, outcome="completed"):
        governor.host.fake.finish(sid, outcome)

    def running_prompt_ids(self, governor, sid):
        """The prompt ids of the session's running turn and its queue."""
        one = governor.host.fake.sessions[sid]
        out = []
        for item in ([one["turn"]] if one.get("turn") else []):
            for part in item.get("items") or ():
                out.extend(part.get("prompt_ids") or ())
        out.extend(item.get("prompt_id") for item in one["queued"])
        return [one_id for one_id in out if one_id]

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

    def wake_rows(self, lane=LANE):
        out = []
        for row in gov_kit.events(self.conn, "wake"):
            if str(row["entity_id"]) != lane:
                continue
            try:
                body = json.loads(row["payload"] or "{}")
            except ValueError:
                continue
            if isinstance(body, dict):
                out.append(body)
        return out

    def prompt_rows(self, lane=LANE, kind=None):
        out = []
        for row in gov_kit.events(self.conn, "prompt"):
            if str(row["entity_id"]) != lane:
                continue
            try:
                body = json.loads(row["payload"] or "{}")
            except ValueError:
                continue
            if isinstance(body, dict) and (kind is None or body.get("kind") == kind):
                out.append(body)
        return out

    def judgement(self, sid, turn_id):
        """The turn's own judgement row (`turn_check`), or None."""
        row = self.conn.execute(
            "SELECT payload FROM events WHERE id=?",
            ("turn_check:%s:%s" % (sid, turn_id),)).fetchone()
        return None if row is None else json.loads(row[0] or "{}")

    def asks(self):
        return [json.loads(row["payload"] or "{}") for row in
                gov_kit.events(self.conn, "turn_ask")]

    def last_effect(self, report, lane=LANE):
        found = [row for row in (report.turns or {}).get("turns") or ()
                 if row.get("lane") == lane and row.get("effect")]
        return found[-1]["effect"] if found else None

    def woken(self, report, lane=None):
        return [str(one.get("reason_id"))
                for one in (report.dispatch or {}).get("woken") or ()
                if lane is None or one.get("lane") == lane]

    def no_start(self, report, lane=LANE):
        for one in (report.dispatch or {}).get("no_start") or ():
            if one.get("lane") == lane:
                return one
        return None

    def tick_or_crash(self, governor):
        """One tick; a tick the governor dies in is the crash, not an error here."""
        try:
            return governor.run_tick(), None
        except Exception as exc:               # noqa: BLE001 - the crash is data
            return getattr(exc, "report", None), exc

    def record_directive(self, governor, text="go on", ticket=TICKET, at=None,
                         event=False, softer=None):
        """The owner's directive on its own rows (the spool is not in play).

        `event=True` writes the ledger row the product's `record_directive`
        writes beside the row (`directive:<id>:create:1`), so a store that looks
        like a governor's own can be built from before this change; `at` stamps
        the row with a time of the caller's choosing.
        """
        stamp = at if at is not None else governor.now()
        self._made = getattr(self, "_made", 0) + 1
        number = "%d-%d" % (next(_IDS), self._made)
        ruling = "r-%s" % number
        directive = "d-%s" % number
        self.conn.execute(
            "INSERT INTO rulings(id, kind, text, text_hash, source_id, "
            "author_kind, verbatim, created_at) VALUES(?, 'directive', ?, ?, "
            "?, 'owner', 1, ?)",
            (ruling, text, hashlib.sha256(text.encode("utf-8")).hexdigest(),
             "src-%s" % number, stamp))
        self.conn.execute(
            "INSERT INTO directives(id, ruling_id, ticket_key, text, "
            "created_at, written_back_at, written_back_comment_id) "
            "VALUES(?, ?, ?, ?, ?, ?, 'ticket:comment:1')",
            (directive, ruling, ticket, text, stamp, stamp))
        self.conn.commit()
        if event:
            governor.store().append(self.conn, ifc.Event(
                event_id="directive:%s:create:1" % directive,
                kind="ruling", entity_type="directive", entity_id=directive,
                at=stamp, ticket_key=ticket,
                payload={"ruling_id": ruling,
                         "text_hash": hashlib.sha256(
                             text.encode("utf-8")).hexdigest()}),
                governor.store().current_revision(self.conn, "directive",
                                                  directive))
        return "directive:%s" % directive

    def open_child(self, governor, parent_sid, sid, state="active", lane=LANE):
        conn = governor.store().connection()
        conn.execute("INSERT INTO sessions(sid, name, lane, parent_sid, state) "
                     "VALUES(?, ?, ?, ?, ?)",
                     (sid, ">> " + lane, lane, parent_sid, state))
        conn.commit()

    def held_ids(self, lane=LANE):
        import reasons as reasons_module
        return [str(one.get("reason_id"))
                for one in reasons_module.held(self.conn, lane)]

    def stalled(self, governor, sid, child="c-stall"):
        """A lane held on a dependency stall: a child open, resumed once, held.

        The hold is a `stall:` reason, which no good turn releases (K2) and the
        dependency's close does — the one hold the owner's phantom input could
        release without anything else doing so.
        """
        self.open_child(governor, sid, child)
        self.new_turn(governor, sid)
        first = self.tick(governor)
        self.assertEqual((self.last_effect(first) or {}).get("kind"), "resume",
                         first.turns)
        self.new_turn(governor, sid)
        held = self.tick(governor)
        self.assertEqual((self.last_effect(held) or {}).get("kind"), "held",
                         held.turns)
        self.assertTrue([one for one in self.held_ids()
                         if one.startswith("stall:")], self.held_ids())
        return first

    def lease_id(self, sid):
        row = self.conn.execute("SELECT lease_id FROM sessions WHERE sid=?",
                                (sid,)).fetchone()
        self.assertTrue(row is not None and row["lease_id"],
                        "the lane's session names no lease")
        return row["lease_id"]

    def lease_process(self, governor, lease, *, created=True, role="child"):
        """A real live process recorded on a lease, with (or without) its time."""
        child = subprocess.Popen(
            [sys.executable, "-c", "import time\ntime.sleep(120)"],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.addCleanup(lambda: (child.kill(), child.wait(timeout=30)))
        stamp = ifc.process_creation_time(child.pid) if created else None
        self.assertIsNotNone(stamp or not created,
                             "the fixture's creation time is unreadable")
        governor.leases().add_process(
            lease, ifc.ProcessIdentity(child.pid, stamp), role=role)
        return child, stamp

    def wake_once(self, governor, sid, reason_id, limit=6):
        """End the running turn and tick until `reason_id` is the one woken.

        A lane is idle only between a turn's end and the wake that answers it, so
        the tick that carries a given reason is found by ticking (each tick
        records the ended turn's own reason first, so a watch reason recorded on
        an earlier tick is the one that wakes the lane on the next).
        """
        for _ in range(limit):
            if governor.host.fake.sessions[sid].get("turn"):
                self.finish(governor, sid)
            report = self.tick(governor)
            if reason_id in self.woken(report):
                return report
        self.fail("%r never woke the lane: %s" % (reason_id, self.wake_rows()))

    def publish_host(self, governor, folder):
        """The live host's own record beside a governor this test restarts."""
        fake = governor.host.fake
        folder = Path(folder)
        folder.mkdir(parents=True, exist_ok=True)
        (folder / "server.token").write_text(fake.token, encoding="utf-8")
        record = {"server_id": fake.server_id, "host": "127.0.0.1",
                  "port": fake.port, "pid": os.getpid(),
                  "host_version": "2.11.0", "started_at": 1,
                  "heartbeat_at": int(time.time() * 1000)}
        (folder / ("%s.json" % fake.server_id)).write_text(
            json.dumps(record), encoding="utf-8")
        return str(folder)


class PromptIdentity(Base):
    """BD-1: the wake's prompt id is the reason's own ledger id, one to one."""

    def test_two_watches_named_alike_are_two_host_prompts(self):
        import dispatch as dispatch_module
        governor, sid = self.start_lane()
        self.arm(governor, "CI run 1", "2000-01-01T00:00:00Z")
        first = self.wake_once(governor, sid, "watch:CI run 1")
        first_id = (self.wake_rows()[-1] or {}).get("prompt_id")
        self.assertTrue(first_id, self.wake_rows())
        self.assertEqual(len(governor.host.fake.turns_for(first_id)), 1,
                         "the first watch's deadline opened no host turn")
        self.arm(governor, "CI-run-1", "2000-01-01T00:00:00Z")
        second = self.wake_once(governor, sid, "watch:CI-run-1")
        self.assertIn("watch:CI-run-1", self.woken(second), second.dispatch)
        ids = [one.get("prompt_id") for one in self.wake_rows()]
        self.assertEqual(len(ids), len(set(ids)),
                         "two reasons share one prompt id: %s" % (ids,))
        second_id = self.wake_rows()[-1].get("prompt_id")
        self.assertNotEqual(second_id, first_id,
                            "the second reason reused the first one's prompt id")
        self.assertEqual(len(governor.host.fake.turns_for(second_id)), 1,
                         "the second watch's deadline woke no host turn: the "
                         "session is %r" % (
                             governor.host.fake.sessions[sid].get("turn"),))
        self.assertIn(second_id, self.running_prompt_ids(governor, sid),
                      "the second watch's deadline opened no host turn: the "
                      "session runs %r" % (
                          self.running_prompt_ids(governor, sid),))
        # and the reason ids were two all along: the ledger never conflated them
        mine = [one for one in self.reasons()
                if str(one.get("reason_id") or "").startswith("watch:")]
        self.assertEqual(len({one["reason_id"] for one in mine}), 2, mine)
        self.assertTrue(dispatch_module.prompt_id_for(
            "reason:%s:watch:CI run 1" % LANE)
            != dispatch_module.prompt_id_for(
                "reason:%s:watch:CI-run-1" % LANE),
            "the encoding folds two reason ids into one prompt id")


class UnreadableJudgement(Base):
    """BD-2: a judgement that could not read is not a judgement."""

    def test_a_turn_that_could_not_be_read_is_asked_again_until_it_can(self):
        import turns as turns_module
        governor, sid = self.start_lane()
        lease = self.lease_id(sid)
        readable, _stamp = self.lease_process(governor, lease)
        blind, _blind_stamp = self.lease_process(governor, lease, created=False)
        self.new_turn(governor, sid)
        first = self.tick(governor)
        effect = self.last_effect(first) or {}
        self.assertEqual(effect.get("kind"), "held", first.turns)
        self.assertEqual(effect.get("code"), ifc.ADAPTER_UNKNOWN, effect)
        self.assertEqual(self.woken(first), [], first.dispatch)
        named = (first.turns.get("woken") or {}).get("named") or []
        self.assertTrue([one for one in named
                         if one.get("code") == ifc.ADAPTER_UNKNOWN],
                        "what cannot be read is not named: %s" % (first.turns,))
        turn_id = str((first.turns.get("turns") or [{}])[-1].get("turn_id") or "")
        self.assertTrue(turn_id, first.turns)
        self.assertIsNone(
            self.judgement(sid, turn_id),
            "a turn whose facts could not be read was judged anyway: %s"
            % (self.judgement(sid, turn_id),))
        self.assertTrue(self.asks(), "the unreadable turn was not asked again")
        # the unreadable helper exits; the lane's dependency read can now answer
        blind.kill()
        blind.wait(timeout=30)
        self.assertIsNone(readable.poll(), "the readable helper exited")
        deps, why = turns_module._open_dependencies(governor, sid)
        self.assertIsNone(why, why)
        self.assertEqual(len(deps or ()), 1, deps)
        second = self.tick(governor)
        effect = self.last_effect(second) or {}
        self.assertEqual(effect.get("kind"), "resume",
                         "the readable dependency got no resume: %s"
                         % (second.turns,))
        self.assertTrue([one for one in self.woken(second)
                         if one.startswith("dependency:%s:" % sid)],
                        "the resume is not the reason the lane was woken with: "
                        "%s" % (second.dispatch,))
        self.assertIsNotNone(self.judgement(sid, turn_id),
                             "the readable turn was not judged")
        # once: a later tick adds no second judgement and no second wake
        third = self.tick(governor)
        self.assertEqual([one for one in self.woken(third)
                          if one.startswith("dependency:")], [],
                         "the resume was spent twice: %s" % (third.dispatch,))
        rows = [row for row in gov_kit.events(self.conn, "turn_check")
                if str(row["id"]) == "turn_check:%s:%s" % (sid, turn_id)]
        self.assertEqual(len(rows), 1, "the turn was judged twice")


class OwnInputStamps(Base):
    """r2: the owner's input is not compared with the last wake by a clock stamp.

    `test_o43_watch_sleep.MissingRows` fails on GitHub's machine: after the
    owner's release the lane is still "held ... resumed once and has not ended",
    and no directive goes out. The release and the wake were compared as whole
    seconds (`created_at > the last wake's at`), so input written in the wake's
    own second was no news at all. The two nodes below stamp the directive with
    the last wake's own second **on purpose**; the ledger's own record of what a
    wake answered, not the clock, is what decides.
    """

    def test_a_directive_in_the_last_wakes_own_second_is_news(self):
        governor, sid = self.start_lane()
        self.new_turn(governor, sid)
        self.tick(governor)                  # the lane's first wake, on its turn
        last = self.wake_rows()[-1]
        self.assertTrue(last.get("at"), last)
        self.record_directive(governor, at=last["at"])
        report = None
        for _ in range(4):
            if governor.host.fake.sessions[sid].get("turn"):
                self.finish(governor, sid)
            report = self.tick(governor)
            if [one for one in self.woken(report)
                    if one.startswith("directive:")]:
                break
        self.assertTrue([one for one in self.woken(report)
                         if one.startswith("directive:")],
                        "a directive in the last wake's own second did not go "
                        "out: %s" % (report.dispatch,))

    def test_a_release_in_the_last_wakes_own_second_lets_the_held_lane_go(self):
        governor, sid = self.start_lane()
        self.open_child(governor, sid, "c-stall")
        self.new_turn(governor, sid)
        first = self.tick(governor)          # the dependency is resumed once
        self.assertEqual((self.last_effect(first) or {}).get("kind"), "resume",
                         first.turns)
        self.new_turn(governor, sid)
        held = self.tick(governor)
        self.assertEqual((self.last_effect(held) or {}).get("kind"), "held",
                         held.turns)
        self.assertTrue([one for one in self.held_ids()
                         if one.startswith("stall:")], self.held_ids())
        last = self.wake_rows()[-1]
        self.record_directive(governor, at=last["at"])
        report = self.tick(governor)
        self.assertTrue([one for one in self.woken(report)
                         if one.startswith("directive:")],
                        "the owner's release did not go out: %s"
                        % (report.dispatch,))
        self.assertEqual([one for one in self.held_ids()
                          if one.startswith("stall:")], [],
                         "the owner's release left the hold: %s"
                         % (self.held_ids(),))


class OwnInputLedger(Base):
    """r2: what the owner's input is news against is the ledger's order, not a clock.

    `test_o43_watch_sleep.MissingRows` fails on GitHub's machine (both runs for
    `test_a_release_starts_the_dependency_limit_anew`, one of two for
    `test_owner_release_then_another_turn_holds_again`): after the owner's
    release the lane is still "held ... resumed once and has not ended", and no
    directive goes out. The release and the wake were compared as whole seconds
    (`created_at > the last wake's at`), so input written in the wake's own
    second was no news at all. These nodes pin what "news" must mean, red where
    the answer is wrong: the input's own ledger row against what the start and
    the wake have already carried (their seq), and its own reason row.
    """

    def test_a_directive_before_the_start_is_not_news_and_releases_no_hold(self):
        governor = self.governor()
        text = "use the fast path"
        self.record_directive(governor, text=text, event=True,
                              at="2026-12-31T00:00:00Z")
        started = self.tick(governor)
        sid = [one["session_id"] for one in started.dispatch.get("started") or ()
               if one.get("lane") == LANE][0]
        note = [one for one in self.prompt_rows(kind="start")][-1]
        order = Path(note["order_file"]).read_text(encoding="utf-8")
        self.assertIn(text, order,
                      "the start's order did not carry the directive")
        self.stalled(governor, sid)
        report = self.tick(governor)
        self.assertEqual([one for one in self.woken(report)
                          if one.startswith("directive:")], [],
                         "a directive the start's order carried woke the lane "
                         "again: %s" % (report.dispatch,))
        self.assertEqual([one for one in self.reasons()
                          if str(one.get("reason_id") or "").startswith(
                              "directive:")], [],
                         "a directive the start's order carried became news: %s"
                         % (self.reasons(),))
        self.assertTrue([one for one in self.held_ids()
                         if one.startswith("stall:")],
                        "the old directive released the lane's hold: %s"
                        % (self.held_ids(),))

    def test_two_directives_are_each_passed_on_once(self):
        governor, sid = self.start_lane()
        first_id = self.record_directive(governor, text="first")
        second_id = self.record_directive(governor, text="second")
        self.new_turn(governor, sid)
        self.tick(governor)
        self.wake_once(governor, sid, first_id)
        self.wake_once(governor, sid, second_id)
        counts = {}
        for one in self.wake_rows():
            counts[one.get("reason_id")] = counts.get(one.get("reason_id"), 0) + 1
        self.assertEqual(counts.get(first_id), 1, counts)
        self.assertEqual(counts.get(second_id), 1, counts)
        # a hold that comes later is not released by either of them
        self.stalled(governor, sid, child="c-late")
        report = self.tick(governor)
        self.assertEqual([one for one in self.woken(report)
                          if one.startswith("directive:")], [],
                         "a directive already passed on woke the lane: %s"
                         % (report.dispatch,))
        self.assertTrue([one for one in self.held_ids()
                         if one.startswith("stall:")],
                        "a directive already passed on released the later "
                        "hold: %s" % (self.held_ids(),))

    def test_a_superseded_directive_is_never_news(self):
        governor, sid = self.start_lane()
        old_id = self.record_directive(governor, text="the old words")
        new_id = self.record_directive(governor, text="the new words")
        register = governor.register()
        register.supersede_directive(old_id.split(":", 1)[1], [new_id.split(
            ":", 1)[1]])
        self.new_turn(governor, sid)
        self.tick(governor)
        self.wake_once(governor, sid, new_id)
        self.assertFalse([one for one in self.reasons()
                          if one.get("reason_id") == old_id],
                         "a superseded directive became news: %s"
                         % (self.reasons(),))

    def test_ten_old_directives_and_one_wake_are_not_ten_wakes(self):
        governor = self.governor()
        for number in range(10):
            self.record_directive(governor, text="old %d" % number, event=True,
                                  at="2026-12-31T00:00:0%dZ" % number)
        started = self.tick(governor)
        sid = [one["session_id"] for one in started.dispatch.get("started") or ()
               if one.get("lane") == LANE][0]
        self.new_turn(governor, sid)
        self.tick(governor)                  # the lane's first wake
        self.stalled(governor, sid)
        report = self.tick(governor)
        self.assertEqual([one for one in self.reasons()
                          if str(one.get("reason_id") or "").startswith(
                              "directive:")], [],
                         "ten directives older than the wake became news: %s"
                         % (self.reasons(),))
        self.assertTrue([one for one in self.held_ids()
                         if one.startswith("stall:")],
                        "the old directives released the lane's hold: %s"
                        % (self.held_ids(),))

    def test_a_directive_in_the_last_wakes_own_second_is_news(self):
        governor, sid = self.start_lane()
        self.new_turn(governor, sid)
        self.tick(governor)                  # the lane's first wake, on its turn
        last = self.wake_rows()[-1]
        self.assertTrue(last.get("at"), last)
        self.record_directive(governor, at=last["at"])
        report = None
        for _ in range(4):
            if governor.host.fake.sessions[sid].get("turn"):
                self.finish(governor, sid)
            report = self.tick(governor)
            if [one for one in self.woken(report)
                    if one.startswith("directive:")]:
                break
        self.assertTrue([one for one in self.woken(report)
                         if one.startswith("directive:")],
                        "a directive in the last wake's own second did not go "
                        "out: %s" % (report.dispatch,))

    def test_a_release_in_the_last_wakes_own_second_lets_the_held_lane_go(self):
        governor, sid = self.start_lane()
        self.stalled(governor, sid)
        last = self.wake_rows()[-1]
        self.record_directive(governor, at=last["at"])
        report = self.tick(governor)
        self.assertTrue([one for one in self.woken(report)
                         if one.startswith("directive:")],
                        "the owner's release did not go out: %s"
                        % (report.dispatch,))
        self.assertEqual([one for one in self.held_ids()
                          if one.startswith("stall:")], [],
                         "the owner's release left the hold: %s"
                         % (self.held_ids(),))


class DerivedSpend(Base):
    """BD-3: a watch armed before the lane's newest wake is spent, derived."""

    def test_a_watch_armed_before_a_wake_is_spent_though_the_spend_died(self):
        import reasons as reasons_module
        governor, sid = self.start_lane()
        deadline = time.time() + 20
        self.arm(governor, "w-near",
                 datetime.fromtimestamp(deadline, tz=timezone.utc)
                 .strftime("%Y-%m-%dT%H:%M:%SZ"))
        self.new_turn(governor, sid)
        sleeping = self.tick(governor)
        self.assertEqual((self.last_effect(sleeping) or {}).get("kind"),
                         "watches", sleeping.turns)
        reason_id = self.record_directive(governor)
        real = reasons_module.spend_watches

        def dies(*args, **kwargs):
            raise RuntimeError("the governor died before the spend")

        reasons_module.spend_watches = dies
        try:
            killed, _exc = self.tick_or_crash(governor)
        finally:
            reasons_module.spend_watches = real
        self.assertIsNotNone(killed, "the tick that died left no report")
        self.assertEqual(self.watch_state("w-near"), "armed",
                         "the kill lost the watch row (nothing is withdrawn)")
        wake = self.wake_rows()[-1]
        self.assertEqual(wake.get("reason_id"), reason_id, wake)
        prompt_id = wake.get("prompt_id")
        self.assertEqual(len(governor.host.fake.turns_for(prompt_id)), 1,
                         "the directive's wake opened no host turn")
        # a fresh governor on the same ledger, the host's sessions preserved
        fake = governor.host.fake
        governor.close()
        fake.start()
        folder = self.publish_host(governor, Path(self.roots.tmp) / "host-ext")
        restarted = self.governor(fake_host=folder)
        self.addCleanup(restarted.close)
        self.assertEqual(restarted.host.session(sid).session_id, sid,
                         "the restarted governor did not find the same session")
        fake.finish(sid, "completed")        # the directive's turn ends
        early = self.tick(restarted)         # before the watch's own deadline
        self.assertNotEqual((self.last_effect(early) or {}).get("kind"),
                            "watches",
                            "the watch armed before the wake slept the lane "
                            "again after the restart: %s" % (early.turns,))
        self.assertTrue([one for one in self.woken(early)
                         if one.startswith("turn:")],
                        "the arrived turn was not told to go on once: %s"
                        % (early.dispatch,))
        time.sleep(max(0.0, deadline + 1.0 - time.time()))
        if fake.sessions[sid].get("turn"):
            fake.finish(sid, "completed")
        late = self.tick(restarted)          # the deadline has passed by now
        self.assertEqual([one for one in self.reasons()
                          if str(one.get("reason_id") or "").startswith(
                              "watch:")], [],
                         "the spent watch's deadline was recorded after the "
                         "restart: %s" % (self.reasons(),))
        self.assertFalse([one for one in self.woken(late)
                          if one.startswith("watch:")],
                         "the spent watch woke the lane: %s" % (late.dispatch,))
        self.assertEqual(len(fake.turns_for(prompt_id)), 1,
                         "the directive's prompt opened a second host turn")

    #: The wake's own writes, in order: the prompt's record, the send, its
    #: settlement, the wake's record, the reason's consumption, the spend. The
    #: last flag says the wake's own row stands before the next scan reads the
    #: watch — the boundary at which the derived spend, not a later write, must
    #: answer.
    BOUNDARIES = (
        ("before_the_send", "dispatch", "_note_prompt", False),
        ("the_send", "host", "wake", False),
        ("after_the_send", "dispatch", "_note_sent", False),
        ("the_wake_record", "dispatch", "_note_wake", False),
        ("the_consumption", "reasons", "consume", True),
        ("the_spend", "reasons", "spend_watches", True),
    )

    @contextlib.contextmanager
    def dies_at(self, target, name):
        real = getattr(target, name)

        def dies(*args, **kwargs):
            raise RuntimeError("the governor died at %s" % name)

        setattr(target, name, dies)
        try:
            yield
        finally:
            setattr(target, name, real)

    def _target(self, governor, which):
        if which == "host":
            return governor.host
        import dispatch as dispatch_module
        import reasons as reasons_module
        return {"dispatch": dispatch_module, "reasons": reasons_module}[which]

    def test_a_kill_at_every_write_boundary_of_the_wake_settles_once(self):
        for label, which, name, woken_already in self.BOUNDARIES:
            with self.subTest(boundary=label):
                self._fresh()
                governor = None
                try:
                    governor, sid = self.start_lane()
                    self.arm(governor, "w-boundary", self.stamp(seconds=600))
                    self.new_turn(governor, sid)
                    self.tick(governor)      # the watch's sleep is on the row
                    reason_id = self.record_directive(governor)
                    with self.dies_at(self._target(governor, which), name):
                        self.tick_or_crash(governor)
                    # the turn the killed wake opened (if it landed) ends
                    if governor.host.fake.sessions[sid].get("turn"):
                        self.finish(governor, sid)
                    settled = self.tick(governor)
                    wakes = [one for one in self.wake_rows()
                             if one.get("reason_id") == reason_id]
                    self.assertEqual(len(wakes), 1,
                                     "%s: the reason was woken %d times: %s"
                                     % (label, len(wakes), wakes))
                    prompt_id = wakes[0].get("prompt_id")
                    self.assertTrue(prompt_id, wakes)
                    notes = [one for one in self.prompt_rows(kind="wake")
                             if one.get("prompt_id") == prompt_id]
                    self.assertEqual(sorted(one.get("state") for one in notes),
                                     ["about_to_send", "sent"],
                                     "%s: the prompt's record is not one note "
                                     "and one settlement: %s" % (label, notes))
                    self.assertEqual(len(governor.host.fake.turns_for(prompt_id)),
                                     1,
                                     "%s: the reason did not land exactly once: "
                                     "%s" % (label, governor.host.fake.sessions[sid]))
                    used = [one for one in self.reasons()
                            if one.get("reason_id") == reason_id
                            and one.get("state") == "used"]
                    self.assertEqual(len(used), 1,
                                     "%s: the reason was consumed %d times: %s"
                                     % (label, len(used), self.reasons()))
                    self.assertFalse([one for one in self.woken(settled)
                                      if one.startswith("watch:")],
                                     "%s: the watch's own reason woke: %s"
                                     % (label, settled.dispatch))
                    if woken_already:
                        self.assertNotEqual(
                            (self.last_effect(settled) or {}).get("kind"),
                            "watches",
                            "%s: the watch armed before the recorded wake slept "
                            "the lane again: %s" % (label, settled.turns))
                    if governor.host.fake.sessions[sid].get("turn"):
                        self.finish(governor, sid)
                    self.tick(governor)
                    self.assertEqual(len(governor.host.fake.turns_for(prompt_id)),
                                     1,
                                     "%s: a second host turn for one reason"
                                     % (label,))
                finally:
                    if governor is not None:
                        governor.close()


if __name__ == "__main__":
    unittest.main()
