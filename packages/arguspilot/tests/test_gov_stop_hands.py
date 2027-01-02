#!/usr/bin/env python3
"""GOV-4 r4: the last five holes in "a stop that stays stopped".

The outside read (`read-x-15c.md`) found six old defects gone and five left. The
lead's decision, one per defect, each at its cause:

1. **The episode answers, not the row.** `gov/upkeep.py::episodes` picks an
   episode's newest row first and asks membership of **all** its rows: an episode
   that ever named a session is that session's, with its newest state.
2. **Nothing once named leaves.** A later pass watches what any earlier row of
   the episode named, together with what is found now; an episode closes only
   when every session it ever named is quiet.
3. **The end comes after the sweep.** The end of a cancel is written only after
   the turns of its sessions were swept and settled. A governor that dies
   anywhere before finds the episode open and repeats the pass; one that dies
   after finds nothing to send.
4. **A stop hold covers a start.** A standing hold that covers the stop covers a
   START: no session is created and no first prompt sent, the target is named as
   held, and after the release it starts once.
5. **The stop drops what it settles.** What a cancel drops is dropped by the
   stop itself, in every lane of the tree it named, whether or not that lane is a
   dispatch target and whether or not a target is idle: once, at the cancel's
   pass.

Every node drives the real `Governor.tick()`; the crash node runs a **real
process** that is killed right after the store's write, and a second process on
the same store.

Run: python -m unittest test_gov_stop_hands -v
"""
import json
import sys
import unittest
from pathlib import Path

_HERE = Path(__file__).resolve().parent
if str(_HERE) not in sys.path:
    sys.path.insert(0, str(_HERE))

import gov_kit  # noqa: E402
from gov_kit import GovCase  # noqa: E402,F401 - the counter reads a base by name

import interfaces as ifc  # noqa: E402
import reasons  # noqa: E402
import test_gov_stop_settles as r0  # noqa: E402,F401 - the counter reads a base by name
import test_gov_stop_settles_r1 as r1  # noqa: E402
import test_gov_stop_stands as stands  # noqa: E402

LANE = stands.LANE
SID = stands.SID
TICKET = stands.TICKET
CHILD_LANE = r1.CHILD_LANE


class Base(stands.Base):
    """r3's fixtures, plus a stop row written the way an earlier pass wrote it."""

    def wrote_a_row(self, sid, state, named, at, passes=1,
                    episode="cancel:old", scope=LANE):
        """One stop row: the names it gave, its state, and its own pass count."""
        import ledger as ledger_module
        body = {"state": state, "scope": scope,
                "why": "a row of an earlier pass", "episode": episode,
                "passes": passes, "stepped": "abort",
                "sessions_named": [one for one in named if one],
                "active": [], "survivors": [], "failures": [], "readback": {},
                "aborted": [], "abort_refusals": [], "processes_recorded": [],
                "proven": {"quiet": state == "closed"}}
        ledger = ledger_module.Ledger(conn=self.conn)
        ledger.append(self.conn, ifc.Event(
            event_id="stop:%s:%s:%d" % (scope, at, passes), kind="state",
            entity_type="stop", entity_id=str(scope), at=at,
            actor="governor", actor_role="governor", payload=body),
            ledger.current_revision(self.conn, "stop", str(scope)))
        return body


class Episode(Base):
    """Defect 1: an episode's newest row answers, whatever its rows named."""

    def test_a_later_row_that_names_no_session_does_not_hold_the_lane(self):
        """The row that closed the episode named nothing; it is still its row.

        The episode's first row named the session and the row that closed it
        named none — the shape a pass writes when the tree it found has shrunk,
        and the shape an earlier pass left on this store. Read by membership of
        the rows that named it, the lane is held by an episode that is over.
        """
        governor = self.governor()
        sid = self.lane_idle(governor)
        self.wrote_a_row(sid, "open", [sid], "2027-01-01T00:10:00Z", passes=1)
        self.wrote_a_row(sid, "closed", [], "2027-01-01T00:10:30Z", passes=2)
        reason_id = self.owner_line(governor)      # written after the two rows
        arrived = len(governor.host.fake.requests)
        seen = self.watch(governor)
        self.tick(governor)
        report = self.tick(governor)
        after = self.prompts(governor, sid, arrived)
        prompt_id = self.reason_state(reason_id).get("prompt_id")
        got = [one for one in after if str(prompt_id) in str(one.get("path"))]
        self.assertEqual(
            len(got), 1,
            "a closed episode's older row held the lane: %s (%s)"
            % ([one.get("path") for one in after],
               [one for one in ((report.dispatch or {}).get("no_start") or ())
                if one.get("lane") == LANE]))
        self.assert_never_sent_while_open(seen)


class Named(Base):
    """Defect 2: nothing once named leaves the read-back."""

    def test_a_parent_that_ends_between_passes_does_not_hide_its_child(self):
        """The tree a later pass finds is not the tree the episode named.

        The first pass named the parent and its child; the parent ends on its
        own between the passes, so the tree found now is empty and the child is
        not reached by `parent_sid` any more. A read-back over the tree found
        now proves the stop quiet while the child's turn still runs.
        """
        governor = self.governor(targets=[])
        sid = self.lane_with_a_queue(governor)         # the parent, a turn
        child = self.child_session(governor, parent=sid)   # its own turn
        self.cancel(governor)
        self.tick(governor)                            # pass 1: the abort only
        row = self.episode("cancel:stop-1")
        self.assertEqual(row.get("state"), "open", row)
        self.assertEqual(sorted(row.get("sessions_named") or ()),
                         sorted([sid, child]), row)
        # the parent ends on its own between the passes: its turn ends and the
        # row is the mirror `end_session` writes (what the lane view reads as
        # ENDED), so the walk by `parent_sid` no longer finds the child
        governor.host.fake.finish(sid, "interrupted")
        self.conn.execute("UPDATE sessions SET state='closed' WHERE sid=?",
                          (sid,))
        self.conn.commit()
        governor.host.fake.ignore_cancel = True        # the child keeps running
        try:
            self.pass_wait()
            self.tick(governor)                        # pass 2: the child again
        finally:
            governor.host.fake.ignore_cancel = False
        row = self.episode("cancel:stop-1")
        self.assertEqual(row.get("state"), "open",
                         "the pass proved the stop quiet while the child ran: %s"
                         % (row,))
        self.assertIn(child, row.get("sessions_named") or (),
                      "the session the episode named left the read-back: %s"
                      % (row,))
        self.assertIn(child, [one.get("sid") for one in row.get("survivors")],
                      "the row does not name the child it found running: %s"
                      % (row,))
        asked = [one for one in governor.host.fake.requests
                 if one.get("route") == "cancel"
                 and child in str(one.get("path"))]
        self.assertTrue(asked,
                        "the pass never looked at the child it had named: %s"
                        % (row,))
        governor.host.fake.finish(child, "interrupted")
        self.pass_wait()
        self.tick(governor)                            # pass 3: every one quiet
        row = self.episode("cancel:stop-1")
        self.assertEqual(row.get("state"), "closed", row)
        self.assertEqual(sorted(row.get("sessions_named") or ()),
                         sorted([sid, child]),
                         "the row that closed the episode forgot what it "
                         "named: %s" % (row,))


#: The child of the crash node: it ticks the store until the moment a cancel's
#: **end** is written, makes that write, and dies with exit 37 on the next line.
#: Its argv: the tests folder, the dump of the fixture, and where its own host
#: state is left for the second process.
CRASH_CHILD = '''
import json
import os
import sys
import time

sys.path.insert(0, sys.argv[1])
import gov_kit                                    # the tree's modules, on the path
import gov
import tick
import upkeep

fixture = json.loads(open(sys.argv[2], encoding="utf-8").read())
after = sys.argv[3]
os.environ["BVH_PATH_WT"] = fixture["wt"]
original = upkeep._stop_event


def wrote_then_died(governor, scope, at, body, suffix):
    ident = original(governor, scope, at, body, suffix)
    if isinstance(body, dict) and body.get("state") == "closed":
        fake = governor.host.fake
        with open(after, "w", encoding="utf-8") as out:
            json.dump({"sessions": fake.sessions, "seq": fake._seq,
                       "pid": os.getpid()}, out)
        sys.stdout.write("DIED after the store's write %s\\n" % (ident,))
        sys.stdout.flush()
        os._exit(37)
    return ident


upkeep._stop_event = wrote_then_died
gov.register("seats", lambda target, *, models=None, lock=None, observed=None: {
    "ok": True, "model": (models or ["fake/one"])[0], "state": "passed",
    "reason": "the crash node's stand-in",
    "lock": "checked" if lock is not None else "none",
    "observed": bool(observed)})
governor = tick.Governor(fixture["config"])
governor.host.fake.sessions.update(fixture["sessions"])
governor.host.fake._seq = fixture["seq"]
gov_kit.GovCase._settings_present(governor._raw_tracker,
                                  fixture["config"]["project"],
                                  governor._raw_code_host)
deadline = time.monotonic() + 120.0
while time.monotonic() < deadline:
    governor.run_tick()
    time.sleep(2.1)
sys.stdout.write("NO DEATH\\n")
sys.stdout.flush()
os._exit(3)
'''


class Restart(Base):
    """Defect 3: the end is written after the sweep, so a restart sends nothing."""

    def test_a_death_right_after_the_end_is_written_sends_nothing_again(self):
        """A real process dies at the closing write; a second process reads on.

        The cancel's end and the turn it ended are one question: a governor that
        dies between them leaves a store whose episode is over and whose turn
        was never swept, and the next process reads that turn as news. The death
        here is a real exit (status 37) immediately after the row is written.
        """
        import os
        import subprocess
        governor = self.governor()
        sid, _order = self.started_lane(governor)  # a real start: its own turn
        turn = self.turn_id(governor, sid)
        self.cancel(governor)
        fixture = self.roots.tmp / "the-fixture.json"
        after = self.roots.tmp / "the-organs.json"
        fixture.write_text(json.dumps(
            {"config": governor.config, "wt": str(self.wt),
             "sessions": governor.host.fake.sessions,
             "seq": governor.host.fake._seq}), encoding="utf-8")
        script = self.roots.tmp / "die_after_the_end.py"
        script.write_text(CRASH_CHILD, encoding="utf-8")
        governor.close()                       # the store belongs to the child now
        done = subprocess.run(
            gov_kit.governor_start(script, [str(_HERE), str(fixture), str(after)]),
            capture_output=True, text=True, timeout=300,
            env=gov_kit.child_env(temp=self.roots.tmp), cwd=str(gov_kit.REPO))
        self.assertEqual(done.returncode, 37,
                         "the child did not die at the closing write: %s%s"
                         % (done.stdout[-800:], done.stderr[-800:]))
        self.assertIn("DIED after the store's write", done.stdout)
        organs = json.loads(after.read_text(encoding="utf-8"))
        self.assertNotEqual(organs["pid"], os.getpid(),
                            "the death was not a process of its own")
        reason_id = "turn:%s:%s" % (sid, turn)
        self.assertEqual(self.episode("cancel:stop-1").get("state"), "closed",
                         "the fixture's end was not written before the death: %s"
                         % (self.episode("cancel:stop-1"),))
        rows = [one for one in self.reason_rows(reason_id)
                if one.get("state") == reasons.DROPPED]
        self.assertEqual(len(rows), 1,
                         "the end was written before the turn it ended was "
                         "swept and settled: %s" % (self.reason_rows(reason_id),))
        # the second process: the same store, the same host sessions
        fresh = self.governor()
        fresh.host.fake.sessions.update(organs["sessions"])
        fresh.host.fake._seq = organs["seq"]
        arrived = len(fresh.host.fake.requests)
        self.tick(fresh)
        self.tick(fresh)
        sent = self.prompts(fresh, sid, arrived)
        self.assertEqual(sent, [],
                         "the second process sent the turn its own stop ended: "
                         "%s" % ([one.get("path") for one in sent],))
        rows = [one for one in self.reason_rows(reason_id)
                if one.get("state") == reasons.DROPPED]
        self.assertEqual(len(rows), 1,
                         "the turn the stop ended was settled twice: %s"
                         % (self.reason_rows(reason_id),))
        self.assertEqual(self.episode("cancel:stop-1").get("state"), "closed",
                         self.episode("cancel:stop-1"))


class Start(Base):
    """Defect 4: a standing hold that covers the stop covers a START."""

    def test_no_session_is_created_and_no_first_prompt_sent_under_the_hold(self):
        """A start is a send: the hold withholds it, and the release is one start.

        The owner's register holds the action `stop` before the governor's first
        tick of a configured target. The start path asks the hold on `dispatch`
        and the stop path asks the hold on `stop`; the start itself asked
        neither, so a session was created and its order sent while the owner had
        said nothing runs.
        """
        import dispatch as dispatch_module
        governor = self.governor()                 # a target with no session
        register, hold = self.hold_on_stop(governor)
        arrived = len(governor.host.fake.requests)
        report = self.tick(governor)
        self.assertEqual(governor.host.fake.sessions, {},
                         "a session was created under the standing hold: %s"
                         % (sorted(governor.host.fake.sessions),))
        sent = [one for one in governor.host.fake.requests[arrived:]
                if one.get("route") == "prompt"]
        self.assertEqual(sent, [],
                         "a prompt was sent under the standing hold: %s"
                         % ([one.get("path") for one in sent],))
        named = [one for one in ((report.dispatch or {}).get("no_start") or ())
                 if one.get("state") == "held" and one.get("lane") == LANE]
        self.assertEqual(len(named), 1,
                         "the target the hold covers is not named as held: %s"
                         % (report.dispatch,))
        self.release(register, hold)                # the owner lets it go
        self.tick(governor)
        self.assertEqual(len(governor.host.fake.sessions), 1,
                         "the released hold did not start the lane once: %s"
                         % (sorted(governor.host.fake.sessions),))
        sid = next(iter(governor.host.fake.sessions))
        sent = [one for one in governor.host.fake.requests[arrived:]
                if one.get("route") == "prompt"]
        self.assertEqual(len(sent), 1,
                         "the released hold sent the first prompt %d times: %s"
                         % (len(sent), [one.get("path") for one in sent]))
        self.assertIn(dispatch_module.first_prompt_id(sid),
                      str(sent[0].get("path")),
                      "the prompt of the one start is not the lane's first: %s"
                      % (sent[0].get("path"),))
        self.tick(governor)
        sent = [one for one in governor.host.fake.requests[arrived:]
                if one.get("route") == "prompt"]
        self.assertEqual(len(sent), 1,
                         "the lane started more than once: %s"
                         % ([one.get("path") for one in sent],))


class Drop(Base):
    """Defect 5: the stop drops what it settles, in every lane it named."""

    def test_a_cancel_of_a_lane_that_is_no_target_drops_its_older_work(self):
        """The child's own cancel settles the child's work before it — at once.

        The child is no dispatch target and the parent's lane is busy, so no
        dispatch ever reaches it: what its cancel settles has to be settled by
        the stop, at the cancel's pass, or it waits for a wake that never comes.
        """
        governor = self.governor()                 # the parent's lane is a target
        sid = self.lane_with_a_queue(governor)     # the parent's turn runs
        child = self.child_session(governor, parent=sid)
        cut = governor.host.fake.finish(child, "completed")
        self.tick(governor)                        # the child's go-on is recorded
        reason_id = "turn:%s:%s" % (child, cut["turn_id"])
        self.assertEqual(self.reason_state(reason_id).get("state"),
                         reasons.PENDING,
                         "the fixture's child work is not waiting: %s"
                         % (self.reason_state(reason_id),))
        arrived = len(governor.host.fake.requests)
        self.cancel(governor, lane=CHILD_LANE, request_id="child-alone")
        self.tick(governor)
        row = self.episode("cancel:child-alone", scope=CHILD_LANE)
        self.assertIn(child, row.get("sessions_named") or (),
                      "the cancel did not name the child: %s" % (row,))
        self.assertEqual(self.reason_state(reason_id).get("state"),
                         reasons.DROPPED,
                         "the child's work before its own cancel survived it: %s"
                         % (self.reason_state(reason_id),))
        self.assertEqual(self.prompts(governor, child, arrived), [],
                         "the stopped child was prompted: %s"
                         % ([one.get("path") for one in
                             self.prompts(governor, child, arrived)],))


#: One member of a real three-process family: it starts the next one, names
#: itself, and leaves when its own file says so. Its argv: a folder, its number.
FAMILY = '''
import os
import subprocess
import sys
import time

folder, number = sys.argv[1], int(sys.argv[2])
if number < 2:
    subprocess.Popen([sys.executable, __file__, folder, str(number + 1)])
with open(os.path.join(folder, "new%d" % number), "w") as out:
    out.write(str(os.getpid()))
os.replace(os.path.join(folder, "new%d" % number),
           os.path.join(folder, "pid%d" % number))
word = os.path.join(folder, "done" if number == 2 else "parents_go")
deadline = time.monotonic() + 120.0
while time.monotonic() < deadline and not os.path.exists(word):
    time.sleep(0.05)
'''


class Family(Base):
    """A helper's child outlives its parents: no later pass forgets it."""

    def until(self, check, what):
        import time
        deadline = time.monotonic() + 20.0
        while not check() and time.monotonic() < deadline:
            time.sleep(0.05)
        self.assertTrue(check(), what)

    def test_a_child_whose_parents_left_between_the_passes_is_named(self):
        import subprocess
        from unittest import mock
        import stop
        governor = self.governor()
        sid = self.lane_with_a_queue(governor, queued=False)
        folder = self.roots.tmp / "family"
        folder.mkdir()
        script = folder / "member.py"
        script.write_text(FAMILY, encoding="utf-8")
        root = subprocess.Popen([sys.executable, str(script), str(folder), "0"])
        self.addCleanup(root.wait, 20)
        self.addCleanup((folder / "done").touch)
        self.addCleanup((folder / "parents_go").touch)
        names = [folder / ("pid%d" % one) for one in range(3)]
        self.until(lambda: all(one.exists() for one in names), "no family")
        family = []
        for one in names:
            pid = int(one.read_text())
            family.append(ifc.ProcessIdentity(pid,
                                              ifc.process_creation_time(pid)))
        lease = self.conn.execute("SELECT lease_id FROM sessions WHERE sid=?",
                                  (sid,)).fetchone()[0]
        self.conn.execute(
            "INSERT INTO lease_processes(lease_id, pid, created_at, role) "
            "VALUES (?, ?, ?, 'helper')",
            (lease, family[0].pid, family[0].created_at))
        self.conn.commit()
        found = stop.follow_roots

        def found_then_left(*args):
            watched = found(*args)
            (folder / "parents_go").touch()    # both leave on their own
            self.until(lambda: not stop.alive(family[0])
                       and not stop.alive(family[1]), "the parents stayed")
            return watched
        self.cancel(governor)
        with mock.patch.object(stop, "follow_roots", found_then_left), \
                mock.patch.object(stop, "end", lambda *_a, **_k: True):
            self.tick(governor)                # the kill came too late for them
        row = self.episode("cancel:stop-1")
        self.assertEqual(row.get("state"), "open", row)
        self.assertTrue(stop.alive(family[2]), "the fixture's child is gone")
        for _one in range(2):
            self.pass_wait()
            self.tick(governor)
        row = self.episode("cancel:stop-1")
        self.assertEqual(row.get("state"), "given_up",
                         "the stop ended quiet beside a living child: %s"
                         % (row,))
        self.assertIn(family[2].pid,
                      [one.get("pid") for one in row.get("survivors") or ()])
        self.assertTrue(stop.alive(family[2]),
                        "a process no launcher recorded was ended")


class Unstarted(Base):
    """A cancel of a lane without a session ends the order that waited."""

    def test_the_cancelled_order_is_not_sent_by_a_start(self):
        governor = self.governor()
        self.owner_line(governor)
        self.cancel(governor)
        for _one in range(3):
            report = self.tick(governor)
            self.pass_wait()
        self.assertEqual(governor.host.fake.sessions, {},
                         "the cancelled order was sent by a start")
        named = [one for one in ((report.dispatch or {}).get("no_start") or ())
                 if one.get("state") == "held" and one.get("lane") == LANE]
        self.assertEqual(len(named), 1, report.dispatch)
        # the owner's newer word starts it
        self.owner_line(governor, ruling="r-2", directive="d-2")
        self.tick(governor)
        self.tick(governor)
        self.assertEqual(len(governor.host.fake.sessions), 1, report.dispatch)


class LateHold(Base):
    """The hold is read at the start, not from the tick's first snapshot."""

    def test_a_hold_placed_while_the_board_is_read_withholds_the_start(self):
        from unittest import mock
        import dispatch
        governor = self.governor()
        board = dispatch._board
        placed = []

        def read(*args):
            answer = board(*args)
            if not placed:
                placed.append(self.hold_on_stop(governor))
            return answer
        with mock.patch.object(dispatch, "_board", read):
            self.tick(governor)
        self.assertEqual(len(placed), 1)
        self.assertEqual(governor.host.fake.sessions, {},
                         "a session was started under the standing hold")


class UnreadSweep(Base):
    """A cancel does not end beside a turn the sweep could not read."""

    def test_an_unread_turn_keeps_the_cancel_open(self):
        from unittest import mock
        import turns
        governor = self.governor()
        sid, _order = self.started_lane(governor)
        turn = self.turn_id(governor, sid)
        self.cancel(governor)

        def unread(*_args, **_kwargs):
            raise TimeoutError("the sweep's own read")
        with mock.patch.object(turns, "_one_turn", unread):
            self.tick(governor)
            self.pass_wait()
            self.tick(governor)
        self.assertEqual(self.episode("cancel:stop-1").get("state"), "open")
        arrived = len(governor.host.fake.requests)
        for _one in range(3):
            self.pass_wait()
            self.tick(governor)
        self.assertEqual(self.episode("cancel:stop-1").get("state"), "closed")
        self.assertEqual(self.reason_state("turn:%s:%s" % (sid, turn))
                         .get("state"), reasons.DROPPED)
        self.assertEqual(self.prompts(governor, sid, arrived), [])


if __name__ == "__main__":
    unittest.main()
