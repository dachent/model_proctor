#!/usr/bin/env python3
"""The wake's prompt identity and its intent (lane F-33, S4-O51).

The four blockers of `S4-repairs-review-22.md` (BD-1 twice, BD-3 twice), each
through the real `Governor.tick()` on the kit's fake host — never a helper the
tick does not call:

| clause | what the node proves |
|---|---|
| BD-1a | the prompt id is `gov-` and the digest of the reason's ledger identity: a fixed length, so a 7,500-character watch name is a 68-character prompt id, and two names that clean alike are two ids |
| BD-1b | the id is written into the reason's row when the reason is enqueued and read from there; a row without one is from an older release and keeps the old formula, so a prompt that landed before the upgrade is recognised and not sent twice |
| BD-3a | the wake is written down before its prompt (an intent row with its seq) and settled after; the tick settles open intents **before** it scans ended turns, by asking the host whether the prompt id landed — landed counts from the intent's seq, not landed is sent under the same id, unreadable is held, named, and that lane's turn is not judged |
| BD-3b | a wake spends only the watches armed **before** its intent's seq, at every place that spends (the duplicate-id acknowledgement too); a watch armed later counts in full, and no comparison reads a clock |

The six write points are the reader's own table (sent, rename, wake, consume,
spend, after), each run with and without a watch armed in the same second as
the delivery. The `after` row is the completed wake (the table's control): it
holds at the base too, as the reader's table says.

Run: python -m unittest test_o51_wake_intent -v   (from packages/arguspilot/tests)
"""
import contextlib
import hashlib
import itertools
import json
import os
import re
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
#: "gov-" and one SHA-256 digest: the fixed length the id must have (BD-1).
FIXED = 4 + 64
#: Ids a fixture makes come from a counter of the process, never from the clock:
#: GitHub's Windows clock is coarse, and two calls in one tick get one number.
_IDS = itertools.count(1)


def fold(reason_id):
    """The id the release before this one gave a reason: the old formula."""
    safe = re.sub(r"[^A-Za-z0-9._-]+", "-", str(reason_id or ""))
    return "gov-%s" % (safe or "reason")


class Base(GovCase):
    """The kit's start path and the few reads these nodes need."""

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
                 error=None, prompt_id=None):
        """One more turn on the session: end what runs, start and end one."""
        fake = governor.host.fake
        one = fake.sessions[sid]
        if one.get("turn"):
            fake.finish(sid, "completed")
        fake._prompt(one, prompt_id or "p-%d" % next(_IDS),
                     {"content": [{"type": "text", "text": text}]})
        fake.finish(sid, outcome, error=error)

    def finish(self, governor, sid, outcome="completed"):
        governor.host.fake.finish(sid, outcome)

    def arm(self, governor, watch_id, deadline, at=None, sid=None):
        import reasons as reasons_module
        return reasons_module.arm_watch(governor.store(), self.conn, LANE,
                                        watch_id, deadline, at=at, sid=sid)

    def watch_state(self, watch_id, lane=LANE):
        state = None
        for row in gov_kit.events(self.conn, "watch"):
            if str(row["entity_id"]) != lane:
                continue
            body = json.loads(row["payload"] or "{}")
            if body.get("watch_id") == watch_id:
                state = body.get("state")
        return state

    def _rows(self, entity, lane=LANE):
        out = []
        for row in gov_kit.events(self.conn, entity):
            if str(row["entity_id"]) != lane:
                continue
            try:
                body = json.loads(row["payload"] or "{}")
            except ValueError:
                continue
            if isinstance(body, dict):
                out.append(body)
        return out

    def reasons(self, lane=LANE):
        return self._rows("wake_reason", lane)

    def wake_rows(self, lane=LANE):
        return self._rows("wake", lane)

    def prompt_rows(self, lane=LANE, kind=None):
        return [one for one in self._rows("prompt", lane)
                if kind is None or one.get("kind") == kind]

    def judgement(self, sid, turn_id):
        """The turn's own judgement row (`turn_check`), or None."""
        row = self.conn.execute(
            "SELECT payload FROM events WHERE id=?",
            ("turn_check:%s:%s" % (sid, turn_id),)).fetchone()
        return None if row is None else json.loads(row[0] or "{}")

    def last_effect(self, report, lane=LANE):
        found = [row for row in (report.turns or {}).get("turns") or ()
                 if row.get("lane") == lane and row.get("effect")]
        return found[-1]["effect"] if found else None

    def woken(self, report, lane=None):
        return [str(one.get("reason_id"))
                for one in (report.dispatch or {}).get("woken") or ()
                if lane is None or one.get("lane") == lane]

    def tick_or_crash(self, governor):
        """One tick; a tick the governor dies in is the crash, not an error here."""
        try:
            return governor.run_tick(), None
        except Exception as exc:               # noqa: BLE001 - the crash is data
            return getattr(exc, "report", None), exc

    def record_directive(self, governor, text="go on", ticket=TICKET, at=None,
                         written_back=True):
        """The owner's directive on its own rows, with the event it writes.

        The shipped `record_directive` writes the ruling, the directive row and
        the directive's **own ledger event** (`directive:<id>:create:1`); the
        event is what gives the input its order, so a fixture that leaves it out
        is not the shape the governor reads. `written_back=False` leaves the row
        for the shipped write-back stage (`mark_directive_written_back` writes
        `directive:<id>:written-back:1` after it).
        """
        stamp = at if at is not None else governor.now()
        number = next(_IDS)
        ruling = "r-%d" % number
        digest = hashlib.sha256(text.encode("utf-8")).hexdigest()
        directive = "d-%d" % number
        self.conn.execute(
            "INSERT INTO rulings(id, kind, text, text_hash, source_id, "
            "author_kind, verbatim, created_at) VALUES(?, 'directive', ?, ?, "
            "?, 'owner', 1, ?)",
            (ruling, text, digest, "src-%d" % number, stamp))
        self.conn.execute(
            "INSERT INTO directives(id, ruling_id, ticket_key, text, "
            "created_at, written_back_at, written_back_comment_id) "
            "VALUES(?, ?, ?, ?, ?, ?, ?)",
            (directive, ruling, ticket, text, stamp,
             stamp if written_back else None,
             "ticket:comment:1" if written_back else None))
        self.conn.commit()
        import ledger as ledger_module
        store = ledger_module.Ledger(conn=self.conn)
        store.append(self.conn, ifc.Event(
            event_id="directive:%s:create:1" % directive, kind="ruling",
            entity_type="directive", entity_id=directive, at=stamp,
            ticket_key=ticket, payload={"ruling_id": ruling,
                                        "text_hash": digest}), 0)
        return "directive:%s" % directive

    def lease_id(self, sid):
        row = self.conn.execute("SELECT lease_id FROM sessions WHERE sid=?",
                                (sid,)).fetchone()
        self.assertTrue(row is not None and row["lease_id"],
                        "the lane's session names no lease")
        return row["lease_id"]

    def held_ids(self, lane=LANE):
        import reasons as reasons_module
        return [str(one.get("reason_id"))
                for one in reasons_module.held(self.conn, lane)]

    def sleeping_lane(self):
        """A lane asleep on a watch, an ended turn judged, and a directive due."""
        self._fresh()
        governor, sid = self.start_lane()
        self.arm(governor, "old", self.stamp(seconds=600), sid=sid)
        self.new_turn(governor, sid)
        sleeping = self.tick(governor)
        self.assertEqual((self.last_effect(sleeping) or {}).get("kind"),
                         "watches", sleeping.turns)
        reason_id = self.record_directive(governor)
        return governor, sid, reason_id

    def finish_running(self, governor, sid):
        fake = governor.host.fake
        if fake.sessions[sid].get("turn"):
            fake.finish(sid, "completed")

    def woken_within(self, governor, sid, reason_id, limit=5):
        """Tick (ending each running turn) until `reason_id` is the one woken."""
        seen = []
        for _ in range(limit):
            self.finish_running(governor, sid)
            report = self.tick(governor)
            seen.extend(self.woken(report))
            if reason_id in seen:
                return seen
        return seen

    def old_wake_row(self, sid, reason_id, at=None):
        """A wake record from before the intent: no `collect_seq`, no `intent_seq`."""
        stamp = at if at is not None else self.stamp()
        self.conn.execute(
            "INSERT INTO events(id, seq, at, kind, entity_type, entity_id, "
            "actor, actor_role, payload) VALUES(?, "
            "(SELECT COALESCE(MAX(seq), 0) + 1 FROM events), ?, 'decision', "
            "'wake', ?, 'governor', 'governor', ?)",
            ("wake:%s:%s" % (LANE, reason_id), stamp, LANE,
             json.dumps({"reason_id": reason_id, "kind": "turn_ended",
                         "prompt_id": "gov-old-release", "session_id": sid,
                         "at": stamp})))
        self.conn.commit()

    def lease_process(self, governor, lease, *, role="child"):
        """A real live process recorded on a lease, with its creation time."""
        child = subprocess.Popen(
            [sys.executable, "-c", "import time\ntime.sleep(120)"],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.addCleanup(lambda: (child.kill(), child.wait(timeout=30)))
        stamp = ifc.process_creation_time(child.pid)
        self.assertIsNotNone(stamp, "the fixture's creation time is unreadable")
        governor.leases().add_process(
            lease, ifc.ProcessIdentity(child.pid, stamp), role=role)
        return child

    def restarted(self, governor, sid):
        """A fresh governor on the same ledger, the host's sessions preserved."""
        fake = governor.host.fake
        governor.close()
        fake.start()
        folder = Path(self.roots.tmp) / "host-ext"
        folder.mkdir(parents=True, exist_ok=True)
        (folder / "server.token").write_text(fake.token, encoding="utf-8")
        record = {"server_id": fake.server_id, "host": "127.0.0.1",
                  "port": fake.port, "pid": os.getpid(),
                  "host_version": "2.11.0", "started_at": 1,
                  "heartbeat_at": int(time.time() * 1000)}
        (folder / ("%s.json" % fake.server_id)).write_text(
            json.dumps(record), encoding="utf-8")
        restarted = self.governor(fake_host=str(folder))
        self.addCleanup(restarted.close)
        self.assertEqual(restarted.host.session(sid).session_id, sid,
                         "the restarted governor did not find the same session")
        return restarted, fake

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

    def _target(self, which):
        import caps
        import dispatch as dispatch_module
        import reasons as reasons_module
        return {"dispatch": dispatch_module, "reasons": reasons_module,
                "caps": caps}[which]

    def prompt_id_of(self, reason_id):
        for body in self.wake_rows():
            if body.get("reason_id") == reason_id:
                return body.get("prompt_id")
        return None


class PromptIdentity(Base):
    """BD-1: a fixed-length id from the reason's ledger identity."""

    def test_a_long_watch_name_is_a_short_prompt_id(self):
        """A valid 7,500-character watch name: the id must not grow with it."""
        governor, sid = self.start_lane()
        name = "雪" * 7500
        self.arm(governor, name, self.stamp(seconds=2), sid=sid)
        self.new_turn(governor, sid)
        sleeping = self.tick(governor)
        self.assertEqual((self.last_effect(sleeping) or {}).get("kind"),
                         "watches", sleeping.turns)
        time.sleep(3)
        due = self.tick(governor)
        reason_id = "watch:%s" % name
        # the prompt's own note is written before the send, so the id is here
        # whatever the transport did with it
        notes = self.prompt_rows(kind="wake")
        self.assertTrue(notes, "the deadline recorded no wake prompt at all")
        prompt_id = notes[-1].get("prompt_id")
        self.assertEqual(len(prompt_id), FIXED,
                         "the prompt id is %d characters, not the fixed %d: "
                         "%r" % (len(prompt_id), FIXED, str(prompt_id)[:80]))
        self.assertIn(reason_id, self.woken(due), due.dispatch)
        self.assertEqual(len(governor.host.fake.turns_for(prompt_id)), 1,
                         "the long-named watch's deadline woke no host turn")

    def test_two_watch_names_that_clean_alike_are_two_ids(self):
        """`CI run 1` and `CI-run-1` are one id only if the id is a digest."""
        governor, sid = self.start_lane()
        self.arm(governor, "CI run 1", self.stamp(seconds=2), sid=sid)
        self.new_turn(governor, sid)
        self.tick(governor)
        time.sleep(3)
        first = self.tick(governor)
        first_id = (self.prompt_rows(kind="wake") or [{}])[-1].get("prompt_id")
        self.assertIn("watch:CI run 1", self.woken(first), first.dispatch)
        self.arm(governor, "CI-run-1", self.stamp(seconds=2), sid=sid)
        self.new_turn(governor, sid)
        self.tick(governor)
        time.sleep(3)
        second = self.tick(governor)
        second_id = (self.prompt_rows(kind="wake") or [{}])[-1].get("prompt_id")
        self.assertIn("watch:CI-run-1", self.woken(second), second.dispatch)
        self.assertTrue(first_id and second_id, self.prompt_rows(kind="wake"))
        self.assertNotEqual(first_id, second_id,
                            "two watches that clean alike share one prompt id")
        self.assertEqual((len(first_id), len(second_id)), (FIXED, FIXED),
                         "the prompt ids are not the fixed %d characters: %r, "
                         "%r" % (FIXED, first_id, second_id))

    def test_an_old_row_keeps_the_id_its_prompt_landed_under(self):
        """The upgrade: a row enqueued before the release that stored an id."""
        governor, sid = self.start_lane()
        # the old release's row: a pending reason with no prompt id of its own
        reason_id = "directive:d-old-1"
        stamp = governor.now()
        old = fold(reason_id)
        self.conn.execute(
            "INSERT INTO events(id, seq, at, kind, entity_type, entity_id, "
            "actor, actor_role, payload) VALUES(?, "
            "(SELECT COALESCE(MAX(seq), 0) + 1 FROM events), ?, 'note', "
            "'wake_reason', ?, 'governor', 'governor', ?)",
            ("reason:%s:%s" % (LANE, reason_id), stamp, LANE,
             json.dumps({"reason_id": reason_id, "kind": "new_input",
                         "text": "the owner's old directive",
                         "state": "pending", "at": stamp, "detail": ""})))
        self.conn.commit()
        # and the host turn that prompt opened under the old id, before the
        # upgrade: it landed, and the governor died before its own record
        self.new_turn(governor, sid, prompt_id=old)
        report = self.tick(governor)
        self.assertIn(reason_id, self.woken(report), report.dispatch)
        fake = governor.host.fake
        self.assertIsNone(fake.sessions[sid].get("turn"),
                          "the old row's wake opened a second host turn: %s"
                          % (fake.sessions[sid],))
        self.assertEqual(len(fake.turns_for(old)), 1,
                         "the prompt that landed before the upgrade was not "
                         "the id the recovery used: %s"
                         % ([one.get("prompt_id") for one in self.wake_rows()],))
        self.assertEqual(self.prompt_id_of(reason_id), old,
                         "the old row was recomputed under the installed "
                         "release: %s" % (self.wake_rows(),))
        used = [one for one in self.reasons()
                if one.get("reason_id") == reason_id and one.get("state") == "used"]
        self.assertEqual(len(used), 1, self.reasons())


class Intent(Base):
    """BD-3: the intent before the prompt, settled before the scan."""

    #: The reader's table: the last durable action before the death, by label.
    #: `after` is the completed wake (the table's control), so it is not killed.
    KILLS = (("sent", "dispatch", "_note_sent"),
             ("rename", "caps", "rename_slot"),
             ("wake", "dispatch", "_note_wake"),
             ("consume", "reasons", "consume"),
             ("spend", "reasons", "spend_watches"))

    def _sleeping_lane(self):
        """A lane asleep on a watch, an ended turn judged, and a directive due."""
        return self.sleeping_lane()

    def _one_boundary(self, label, which, name, rearm):
        governor, sid, reason_id = self._sleeping_lane()
        if name is None:                        # the control: the wake completes
            delivered, _exc = self.tick_or_crash(governor)
        else:
            with self.dies_at(self._target(which), name):
                delivered, _exc = self.tick_or_crash(governor)
        self.assertIsNotNone(delivered, "%s: the tick left no report" % label)
        stamp = getattr(delivered, "at", None) or governor.now()
        if rearm:
            # a watch armed in the same second as the delivery, after the
            # intent: it must count in full (the ledger's order decides)
            self.arm(governor, "later", self.stamp(seconds=2), at=stamp, sid=sid)
        fake = governor.host.fake
        if fake.sessions[sid].get("turn"):
            fake.finish(sid, "completed")
        prompt_id = self.prompt_id_of(reason_id)
        if prompt_id is None:
            # the killed tick never wrote the wake row: the prompt's own note,
            # written before the send, carries the id it went out under
            notes = self.prompt_rows(kind="wake")
            self.assertTrue(notes, "%s: the wake left no prompt note" % label)
            prompt_id = notes[-1].get("prompt_id")
        self.assertTrue(prompt_id, "%s: the wake names no prompt id" % label)
        restarted, fake = self.restarted(governor, sid)
        settled = self.tick(restarted)
        wakes = [one for one in self.wake_rows()
                 if one.get("reason_id") == reason_id]
        self.assertEqual(len(wakes), 1,
                         "%s: the reason was woken %d times: %s"
                         % (label, len(wakes), wakes))
        self.assertEqual(wakes[0].get("prompt_id"), prompt_id, wakes)
        self.assertEqual(len(fake.turns_for(prompt_id)), 1,
                         "%s: the reason did not land exactly once: %s"
                         % (label, fake.sessions[sid]))
        if rearm:
            # arming a watch replaces this session's older ones: the watch
            # armed after the intent is the one that must count in full
            self.assertIn(self.watch_state("old"), ("fired", "replaced"),
                          "%s: the watch before the intent is still armed"
                          % label)
        else:
            self.assertEqual(self.watch_state("old"), "fired",
                             "%s: the watch armed before the intent still "
                             "counts" % label)
        used = [one for one in self.reasons()
                if one.get("reason_id") == reason_id
                and one.get("state") == "used"]
        self.assertEqual(len(used), 1,
                         "%s: the reason was consumed %d times" % (label, len(used)))
        effect = (self.last_effect(settled) or {}).get("kind")
        if rearm:
            self.assertEqual(effect, "watches",
                             "%s: the watch armed after the intent did not "
                             "sleep the ended turn: %s" % (label, settled.turns))
            self.assertEqual(self.watch_state("later"), "armed",
                             "%s: the watch armed after the intent was spent "
                             "early: %s" % (label, self._rows("watch")))
            time.sleep(3)
            due = self.tick(restarted)
            self.assertIn("watch:later", self.woken(due), due.dispatch)
            if fake.sessions[sid].get("turn"):
                fake.finish(sid, "completed")
            quiet = self.tick(restarted)
            self.assertFalse([one for one in self.woken(quiet)
                              if one.startswith("watch:")], quiet.dispatch)
        else:
            self.assertNotEqual(effect, "watches",
                                "%s: the old watch slept the ended turn again: "
                                "%s" % (label, settled.turns))
            # one reason wakes per tick: the arrived turn's "go on" may be the
            # next tick's, behind the reason this kill left pending
            woken_ids = list(self.woken(settled))
            for _ in range(3):
                if [one for one in woken_ids if one.startswith("turn:")]:
                    break
                if fake.sessions[sid].get("turn"):
                    fake.finish(sid, "completed")
                woken_ids.extend(self.woken(self.tick(restarted)))
            self.assertTrue([one for one in woken_ids
                             if one.startswith("turn:")],
                            "%s: the arrived turn was never told to go on "
                            "once: %s" % (label, woken_ids))
        if rearm:
            self.assertIn(self.watch_state("old"), ("fired", "replaced"),
                          "%s: the old watch was rearmed" % label)
        else:
            self.assertEqual(self.watch_state("old"), "fired",
                             "%s: the old watch was withdrawn or rearmed" % label)

    def test_a_kill_at_every_write_point_of_a_wake_settles_once(self):
        for label, which, name in self.KILLS:
            for rearm in (False, True):
                with self.subTest(boundary=label, rearm=rearm):
                    self._one_boundary(label, which, name, rearm)
        for rearm in (False, True):
            with self.subTest(boundary="after", rearm=rearm):
                self._one_boundary("after", "dispatch", None, rearm)

    def test_an_open_helper_after_a_crash_gets_its_one_resume(self):
        """BD-3a: the landed wake is settled before the scan, so no sleep."""
        self._fresh()
        governor, sid = self.start_lane()
        lease = self.lease_id(sid)
        helper = self.lease_process(governor, lease)
        self.arm(governor, "old", self.stamp(seconds=600), sid=sid)
        self.new_turn(governor, sid)
        sleeping = self.tick(governor)
        self.assertEqual((self.last_effect(sleeping) or {}).get("kind"),
                         "watches", sleeping.turns)
        reason_id = self.record_directive(governor)
        with self.dies_at(self._target("dispatch"), "_note_sent"):
            killed, _exc = self.tick_or_crash(governor)
        self.assertIsNotNone(killed, "the killed tick left no report")
        fake = governor.host.fake
        if fake.sessions[sid].get("turn"):
            fake.finish(sid, "completed")
        restarted, fake = self.restarted(governor, sid)
        self.assertIsNone(helper.poll() if helper else None,
                          "the fixture's helper exited")
        recovered = self.tick(restarted)
        effect = self.last_effect(recovered) or {}
        self.assertEqual(self.watch_state("old"), "fired",
                         "the wake's spend did not reach the old watch")
        self.assertEqual(effect.get("kind"), "resume",
                         "the ended turn slept on the old watch instead of "
                         "resuming its open dependency: %s" % (recovered.turns,))
        resumed = {str(one.get("reason_id")) for one in self.reasons()
                   if str(one.get("reason_id") or "").startswith("dependency:")}
        self.assertEqual(len(resumed), 1,
                         "the dependency did not get exactly one resume: %s"
                         % (self.reasons(),))
        self.assertIn(list(resumed)[0], self.woken(recovered),
                      recovered.dispatch)
        if fake.sessions[sid].get("turn"):
            fake.finish(sid, "completed")
        again = self.tick(restarted)
        still = {str(one.get("reason_id")) for one in self.reasons()
                 if str(one.get("reason_id") or "").startswith("dependency:")}
        self.assertEqual(still, resumed,
                         "the dependency was resumed twice: %s" % (again.turns,))
        self.assertFalse([one for one in self.woken(again)
                          if one.startswith("dependency:")], again.dispatch)

    def test_a_wake_that_never_landed_is_sent_once_under_the_same_id(self):
        """Not landed: the same id, sent by the ordinary wake of that tick."""
        self._fresh()
        governor, sid = self.start_lane()
        self.arm(governor, "old", self.stamp(seconds=600), sid=sid)
        self.new_turn(governor, sid)
        self.tick(governor)
        reason_id = self.record_directive(governor)
        with self.dies_at(self._target("dispatch"), "_note_prompt"):
            killed, _exc = self.tick_or_crash(governor)
        self.assertIsNotNone(killed, "the killed tick left no report")
        fake = governor.host.fake
        self.assertIsNone(fake.sessions[sid].get("turn"),
                          "a prompt went out before its intent was settled")
        restarted, fake = self.restarted(governor, sid)
        sent = self.tick(restarted)
        self.assertIn(reason_id, self.woken(sent), sent.dispatch)
        prompt_id = self.prompt_id_of(reason_id)
        self.assertTrue(prompt_id, self.wake_rows())
        self.assertEqual(len(prompt_id), FIXED, prompt_id)
        self.assertEqual(len(fake.turns_for(prompt_id)), 1,
                         "the wake did not land exactly once: %s"
                         % (fake.sessions[sid],))
        wakes = [one for one in self.wake_rows()
                 if one.get("reason_id") == reason_id]
        self.assertEqual(len(wakes), 1, wakes)
        self.assertEqual(self.watch_state("old"), "fired", self._rows("watch"))


class Carried(Base):
    """r2: a wake covers what collect() **read**, never what landed after it.

    The command line is a second writer: the owner's directive or the published
    plan can land between the dispatch's collect and the wake's own row. The
    wake's row carries the ledger's seq as it stood when collect read the input
    (`collect_seq`, and `order_seq` for a start's order), so input written after
    that read is news for the next tick, never swallowed as "already carried".
    """

    def test_a_directive_written_between_collect_and_the_intent_is_news(self):
        governor, sid, first_id = self.sleeping_lane()
        late = {}
        import dispatch as dispatch_module
        real = dispatch_module._open_intent

        def between(*args, **kwargs):
            if not late:
                late["id"] = self.record_directive(governor, "late one")
            return real(*args, **kwargs)

        dispatch_module._open_intent = between
        try:
            first = self.tick(governor)      # wakes `first`; `late` lands in between
        finally:
            dispatch_module._open_intent = real
        woken = self.woken(first)
        self.assertIn(first_id, woken, first.dispatch)
        self.assertTrue(late.get("id"), "the late directive was not written")
        self.assertNotIn(late["id"], woken,
                         "the wake carried a directive written after collect: "
                         "%s" % (first.dispatch,))
        seen = self.woken_within(governor, sid, late["id"], limit=5)
        self.assertIn(late["id"], seen,
                      "the directive written between collect and the wake was "
                      "never passed on: %s" % (seen,))

    def test_two_directives_in_one_tick_are_each_passed_on_once(self):
        governor, sid, first_id = self.sleeping_lane()
        second_id = self.record_directive(governor, "the other one")
        seen = []
        for _ in range(5):
            self.finish_running(governor, sid)
            report = self.tick(governor)
            seen.extend(self.woken(report))
            if first_id in seen and second_id in seen:
                break
        self.assertEqual(seen.count(first_id), 1,
                         "the first directive was passed on %d times: %s"
                         % (seen.count(first_id), seen))
        self.assertEqual(seen.count(second_id), 1,
                         "the second directive was passed on %d times: %s"
                         % (seen.count(second_id), seen))
        # a hold that comes later than both: neither directive may lift it. The
        # hold names the newest turn, so K2's own release (a later turn that
        # ended well) is not what is being measured here.
        import reasons as reasons_module
        self.finish_running(governor, sid)
        latest = ((governor.host.fake.sessions[sid].get("turns") or [{}])[-1]
                  .get("turn_id"))
        reasons_module.hold(governor.store(), self.conn, LANE, "provider:later",
                            "the provider failed for good",
                            extra={"turn_id": latest})
        self.assertIn("provider:later", self.held_ids())
        after = self.tick(governor)
        self.assertIn("provider:later", self.held_ids(),
                      "an advisory older than the hold lifted it: %s"
                      % (reasons_module.held(self.conn, LANE),))
        self.assertFalse([one for one in self.woken(after)
                          if one.startswith("directive:")], after.dispatch)

    def test_an_old_wake_record_still_covers_what_predates_it(self):
        """A wake row from before the field: it covers up to its own seq."""
        governor, sid = self.start_lane()
        ids = [self.record_directive(governor, "old %d" % index)
               for index in range(10)]
        self.old_wake_row(sid, "watch:old-release")
        import reasons as reasons_module
        reasons_module.hold(governor.store(), self.conn, LANE, "provider:old",
                            "the provider failed for good")
        report = self.tick(governor)
        self.assertFalse([one for one in self.woken(report)
                          if one.startswith("directive:")], report.dispatch)
        self.assertFalse([one for one in self.reasons()
                          if str(one.get("reason_id") or "").startswith(
                              "directive:")],
                         "an old wake record no longer covers the input before "
                         "it: %s" % (ids,))
        self.assertIn("provider:old", self.held_ids(),
                      "an old wake record no longer covers the input before it, "
                      "and the hold it predates was lifted")

    def test_a_directive_between_the_order_and_the_start_record_is_news(self):
        late = {}
        import dispatch as dispatch_module
        real = dispatch_module._note_prompt

        def between(governor, lane, sid, prompt_id, kind, at=None, **kwargs):
            if kind == "start" and not late:
                late["id"] = self.record_directive(governor, "between")
            return real(governor, lane, sid, prompt_id, kind, at, **kwargs)

        dispatch_module._note_prompt = between
        try:
            governor, sid = self.start_lane()
        finally:
            dispatch_module._note_prompt = real
        self.assertTrue(late.get("id"),
                        "the start's prompt was not recorded where the node "
                        "could land the directive")
        seen = self.woken_within(governor, sid, late["id"], limit=6)
        self.assertIn(late["id"], seen,
                      "the directive written after the order was put together "
                      "was swallowed by the start's own record: %s" % (seen,))


class Unsettled(Base):
    """r3 row 2: an intent that cannot be settled gates the whole lane.

    Not the reason id: while one of the lane's wakes is written down and cannot
    be settled, nothing is dispatched to that lane — no other reason either —
    and no watch is spent.
    """

    def test_an_unreadable_intent_dispatches_nothing_and_spends_no_watch(self):
        governor, sid, reason_id = self.sleeping_lane()
        with self.dies_at(self._target("dispatch"), "_note_sent"):
            killed, _exc = self.tick_or_crash(governor)
        self.assertIsNotNone(killed, "the killed tick left no report")
        fake = governor.host.fake
        if fake.sessions[sid].get("turn"):
            fake.finish(sid, "completed")
        second = self.record_directive(governor, "the second one")
        restarted, fake = self.restarted(governor, sid)
        # the host cannot say whether the wake landed
        restarted.host.landed = lambda *args, **kwargs: None
        self.addCleanup(lambda: setattr(restarted.host, "landed", None))
        report = self.tick(restarted)
        settled = (report.turns or {}).get("wake_intents") or {}
        self.assertEqual(settled.get("open"), [LANE], report.turns)
        self.assertEqual(self.woken(report), [],
                         "a second reason woke the lane while its wake is "
                         "unsettled: %s" % (report.dispatch,))
        self.assertEqual(self.watch_state("old"), "armed",
                         "the unsettled lane spent its watch: %s"
                         % (self._rows("watch"),))
        self.assertFalse([one for one in self.reasons()
                          if one.get("reason_id") in (reason_id, second)
                          and one.get("state") == "used"],
                         "a reason was consumed while its lane's wake is "
                         "unsettled: %s" % (self.reasons(),))


class LostSession(Base):
    """r3 row 3: the ledger outranks the host's loss of the session."""

    def finish_all(self, fake):
        for one in list(fake.sessions):
            if fake.sessions[one].get("turn"):
                fake.finish(one, "completed")

    def test_an_acknowledged_wake_is_landed_after_the_session_is_lost(self):
        governor, sid, reason_id = self.sleeping_lane()
        with self.dies_at(self._target("reasons"), "consume"):
            killed, _exc = self.tick_or_crash(governor)
        self.assertIsNotNone(killed, "the killed tick left no report")
        prompt_id = self.prompt_id_of(reason_id)
        self.assertTrue(prompt_id, "the wake row was not written before the "
                                   "consume: %s" % (self.wake_rows(),))
        fake = governor.host.fake
        self.assertEqual(len(fake.turns_for(prompt_id)), 1,
                         "the acknowledged wake opened no turn: %s"
                         % (fake.sessions[sid],))
        if fake.sessions[sid].get("turn"):
            fake.finish(sid, "completed")
        restarted, fake = self.restarted(governor, sid)
        # the host loses the original session: a replacement is started after
        fake.delete(sid)
        for _ in range(5):
            self.tick(restarted)
            self.finish_all(fake)
        self.assertEqual(fake.turns_for(prompt_id), [],
                         "an acknowledged wake was delivered again to the "
                         "replacement session: %s"
                         % ([(one.get("session_id"), one.get("reason_id"))
                             for one in self.wake_rows()],))
        used = [one for one in self.reasons()
                if one.get("reason_id") == reason_id
                and one.get("state") == "used"]
        self.assertEqual(len(used), 1,
                         "the settled reason is not used once: %s"
                         % (self.reasons(),))
        self.assertEqual(len(fake.sessions), 1,
                         "no replacement session was started: %s"
                         % (list(fake.sessions),))


class OwedInput(Base):
    """r3 row 4: an input releases only the holds older than it."""

    def test_an_older_directive_does_not_release_a_hold_that_came_after_it(self):
        governor, sid, first_id = self.sleeping_lane()
        late = {}
        import dispatch as dispatch_module
        real = dispatch_module._open_intent

        def between(*args, **kwargs):
            if not late:
                late["id"] = self.record_directive(governor, "older one")
            return real(*args, **kwargs)

        dispatch_module._open_intent = between
        try:
            first = self.tick(governor)       # wakes `first`; the late one lands
        finally:
            dispatch_module._open_intent = real
        self.assertIn(first_id, self.woken(first), first.dispatch)
        self.assertTrue(late.get("id"), "the older directive was not written")
        fake = governor.host.fake
        if fake.sessions[sid].get("turn"):
            fake.finish(sid, "failed",
                        error={"status_code": 401, "code": "unauthorized",
                               "message": "401"})
        held = self.tick(governor)
        self.assertTrue(self.held_ids(),
                        "the hold the permanent failure made does not stand: %s"
                        % (self.held_ids(),))
        self.assertNotIn(late["id"], self.woken(held),
                         "the older directive lifted the hold its own failure "
                         "made: %s" % (held.dispatch,))
        self.assertTrue(self.held_ids(),
                        "the older directive lifted the hold: %s"
                        % (self.held_ids(),))
        # a newer input releases the hold, and the owed directive is still owed:
        # it goes out then, once, and never lost
        newer = self.record_directive(governor, "newer one")
        seen = []
        for _ in range(5):
            self.finish_running(governor, sid)
            seen.extend(self.woken(self.tick(governor)))
            if late["id"] in seen and newer in seen:
                break
        self.assertIn(late["id"], seen,
                      "the older directive was lost instead of owed: %s"
                      % (seen,))
        self.assertIn(newer, seen, "the newer directive never went out: %s" % (seen,))
        self.assertEqual(seen.count(late["id"]), 1, seen)
        self.assertEqual(seen.count(newer), 1, seen)


class Authored(Base):
    """r4: an input's age is when it came to be, not a later row about it.

    `_input_seq` must read the directive's **create** event (the governor's
    write-back is a later row on the same entity) and the plan's **publish**
    event (its draft is earlier and may predate the start). Both uses — the
    release of a hold and the coverage a start or a wake carries — read it.
    """

    def written_back_at(self, directive_id):
        row = self.conn.execute(
            "SELECT written_back_at FROM directives WHERE id=?",
            (directive_id.split(":", 1)[1],)).fetchone()
        return row["written_back_at"] if row is not None else None

    def write_back_next_tick(self, governor, directive_id, comment="c-3"):
        """Mark the directive written back between the scan and the dispatch.

        The shipped write-back stage runs before the dispatch (`tick._tick`),
        between the turn scan and `reasons.collect`; a kit project names no
        owner account, so the stage itself writes nothing. This marks the row in
        the same position — `dispatch._settle_writes`, just before the wake —
        with the register's own writer, so the row's second event lands after the
        hold and before the collect that decides the release.
        """
        import dispatch as dispatch_module
        real = dispatch_module._settle_writes
        done = []

        def stamped(governor_, report):
            if not done:
                done.append(1)
                governor_.register().mark_directive_written_back(
                    directive_id.split(":", 1)[1], comment)
            return real(governor_, report)

        dispatch_module._settle_writes = stamped
        self.addCleanup(lambda: setattr(dispatch_module, "_settle_writes", real))
        return real

    def test_a_write_back_after_the_hold_does_not_make_the_directive_younger(self):
        self._fresh()
        governor, sid = self.start_lane()
        lease = self.lease_id(sid)
        helper = self.lease_process(governor, lease)
        self.new_turn(governor, sid)
        first = self.tick(governor)              # the dependency's one resume
        self.assertEqual((self.last_effect(first) or {}).get("kind"), "resume",
                         first.turns)
        owed = self.record_directive(governor, "the owner's word",
                                     written_back=False)
        fake = governor.host.fake
        self.finish_running(governor, sid)       # the resumed turn ends; the child runs
        real = self.write_back_next_tick(governor, owed)
        held = self.tick(governor)               # the hold, then the write-back
        self.assertTrue(self.held_ids(),
                        "the stall hold does not stand: %s"
                        % (self.held_ids(),))
        self.assertIsNotNone(self.written_back_at(owed),
                             "the write-back did not run in the hold's tick: %s"
                             % (self.written_back_at(owed),))
        self.assertEqual(self.woken(held), [],
                         "the earlier directive lifted the hold its write-back "
                         "followed: %s" % (held.dispatch,))
        self.assertFalse([one for one in self.reasons()
                          if one.get("reason_id") == owed], self.reasons())
        # and the same again for a **renewed** hold (review 24's second
        # timeline): a newer directive releases the hold; the next turn renews
        # it; the directive written back in that tick neither lifts it nor is lost
        newer = self.record_directive(governor, "a newer word")
        released = self.tick(governor)           # the newer input lifts the hold
        self.assertEqual(self.held_ids(), [],
                         "the newer directive did not release the hold: %s"
                         % (self.held_ids(),))
        self.assertIn(owed, self.woken(released),
                      "the owed directive did not go out on the release: %s"
                      % (released.dispatch,))
        third = self.record_directive(governor, "a third word",
                                      written_back=False)
        self.finish_running(governor, sid)       # that turn ends; the child runs
        self.write_back_next_tick(governor, third, comment="c-4")
        renewed = self.tick(governor)            # the renewed hold, then its write-back
        self.assertTrue(self.held_ids(),
                        "the renewed hold does not stand: %s"
                        % (self.held_ids(),))
        self.assertIsNotNone(self.written_back_at(third),
                             "the third directive's write-back did not run: %s"
                             % (self.written_back_at(third),))
        self.assertEqual(self.woken(renewed), [],
                         "the third directive lifted the renewed hold: %s"
                         % (renewed.dispatch,))
        # still owed, not lost: the child ends, the renewed hold falls, and the
        # owed directive goes out (the newer one ahead of it, once)
        self.record_directive(governor, "a fourth word")
        helper.kill()
        helper.wait(timeout=30)
        seen = self.woken_within(governor, sid, third, limit=5)
        self.assertIn(third, seen,
                      "the third directive was lost instead of owed: %s"
                      % (seen,))

    def test_a_plan_drafted_before_the_start_and_published_after_is_news(self):
        self._fresh()
        governor = self.governor()               # the kit's ticket and plan
        import ledger as ledger_module
        import plan_home
        store = ledger_module.Ledger(conn=self.conn)
        text = "## A later plan\nStatus: APPROVED\n1. Publish me later.\n"
        digest = plan_home.digest_of(text)
        store.record_plan(self.conn, "plan-late", TICKET, "comment:draft",
                          digest, state="DRAFT", digest_source="owner_plan",
                          owner_source_id="acct-owner",
                          at=self.stamp())
        started = self.tick(governor)            # the start's order is put together
        sid = None
        for one in started.dispatch.get("started") or ():
            if one.get("lane") == LANE:
                sid = one["session_id"]
        self.assertTrue(sid, "the lane did not start: %s" % (started.dispatch,))
        store.advance_plan(self.conn, "plan-late", "PUBLISHED", 1,
                           locator="comment:late", at=self.stamp())
        seen = self.woken_within(governor, sid, "plan:plan-late", limit=6)
        self.assertIn("plan:plan-late", seen,
                      "a plan published after the start is not news: %s"
                      % (seen,))


if __name__ == "__main__":
    unittest.main()
