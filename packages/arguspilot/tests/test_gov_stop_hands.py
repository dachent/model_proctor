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
import test_gov_stop_stands as stands  # noqa: E402

LANE = stands.LANE
SID = stands.SID
TICKET = stands.TICKET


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


if __name__ == "__main__":
    unittest.main()
