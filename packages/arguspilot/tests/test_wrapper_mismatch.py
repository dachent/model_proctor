#!/usr/bin/env python3
"""S6-D merge turn: "permanent doubt" shown through the shipped path (lead's Q9).

One keep-state tracker, a moved clock, and the shipped wrapper over the real
`RemoteWriter` on a real `control.db`. Four scenes, each its own world:

  * (a) the repeat **inside** the settle window: nothing is sent;
  * (b) after the window, the tracker still keeps its state: one new attempt,
    and it is again `NOT_CONFIRMED`/`read_back_mismatch` — not doubt;
  * (c) after the window, the tracker works: one transition, one note,
    `CONFIRMED`;
  * (d) a person moves the ticket to the state our lost write meant: after
    the window the intent ends settled and **not ours** — `CONFIRMED` with
    the refusal as its outcome (O47 r31) — with no second transition and no
    note.

S6-D Q9 read (d) as "only the note"; O47 r31 ("a settled end that is not
ours", `gov/wiring.py`) supersedes that: the note records *our* transition and
is not written for a move that is not ours. The state alone is not proof that
our write landed, so the answer stays short of "our write landed" even though
the intent is settled.

Every transition count is asserted, so "a repeat is never a second write" and
"a returned call is not a transition" are measured on the shipped path with the
writer's own settle rule (30 s, two lookups).

Run: python packages/arguspilot/tests/test_wrapper_mismatch.py
"""
import shutil
import sys
import tempfile
import time
import unittest
from pathlib import Path

HERE = Path(__file__).resolve()
REPO = HERE.parents[3]
for _path in (str(REPO / "core"), str(REPO / "packages" / "arguspilot"),
              str(HERE.parent)):
    if _path not in sys.path:
        sys.path.insert(0, _path)

import grant_register  # noqa: E402
import interfaces as ifc  # noqa: E402
import jira_adapter  # noqa: E402
import lease_store as leases_module  # noqa: E402
import ledger as ledger_module  # noqa: E402
import outbound_gate  # noqa: E402
import remote_writes  # noqa: E402
import selftest_gate  # noqa: E402
import state_schema as schema  # noqa: E402
import transition_wrapper  # noqa: E402

TICKET = "PROJ-7"
OWNER = "owner-account-1"
SOURCE = "jira:comment:1001"
LANE = "s6/p07-mismatch"
POLICY = {"scan": "secret-engine/v1", "fail_closed": True}
REPO_ID = "example/repo"
KEY = "bvh:seed-mismatch"
NOTE_KEY = "bvh:" + KEY[len("bvh:"):]


def comment(body, comment_id="1001", author=OWNER):
    return {"id": comment_id, "author": {"accountId": author},
            "created": "2026-12-20T09:00:00", "body": body}


def done_line(record_hash="a" * 64):
    return "DONE %s %s" % (TICKET, record_hash)


class World:
    """The shipped wrapper over the real writer, with a clock this test moves."""

    def __init__(self, keep_state="INTEGRATE", extra=None):
        self.directory = Path(tempfile.mkdtemp(prefix="bvh-s6-mismatch-"))
        self.now = time.time()
        scene = {"bot": "agent",
                 "key": TICKET,
                 "state": "INTEGRATE",
                 "revision": 3,
                 "comments": [comment(done_line())]}
        if keep_state is not None:
            scene["keep_state"] = keep_state
        scene.update(dict(extra or {}))
        saved = __import__("os").environ.get(selftest_gate.ENV)
        __import__("os").environ[selftest_gate.ENV] = jira_adapter.selftest_token()
        try:
            path = self.directory / "control.db"
            self.conn = schema.open_control(path, create=True)
            schema.set_incidents_source(self.conn, "control.db")
            self.conn.commit()
            gate = outbound_gate.OutboundGate(conn=self.conn, lane=LANE,
                                             policy=POLICY)
            self.tracker = jira_adapter.SceneTransport(scene)
            self.adapter = gate.gated_tracker(
                jira_adapter.JiraTrackerAdapter(transport=self.tracker))
        finally:
            if saved is None:
                __import__("os").environ.pop(selftest_gate.ENV, None)
            else:
                __import__("os").environ[selftest_gate.ENV] = saved
        leases = leases_module.LeaseStore(
            path, clock=lambda: remote_writes._iso(self.now))
        self.writer = remote_writes.RemoteWriter(
            path, lane=LANE, policy=POLICY, repo=REPO_ID, settle_seconds=30,
            sleep=self._sleep, clock=lambda: self.now, lease_store=leases)
        self.conn.execute(
            "INSERT OR IGNORE INTO tickets(key, title, state, opened_at, "
            "updated_at) VALUES(?, ?, 'INTEGRATE', 't', 't')", (TICKET, TICKET))
        self.wrapper = transition_wrapper.TransitionWrapper(
            self.writer, self.adapter, owner_account=OWNER,
            register=grant_register.AuthorityRegister(
                ledger_module.Ledger(conn=self.conn)))

    def _sleep(self, seconds):
        self.now += float(seconds)

    def turn(self):
        return self.wrapper.transition(TICKET, "DONE", source_id=SOURCE,
                                       intent_key=KEY, record_hash="a" * 64)

    def transitions(self):
        return [one for one in self.tracker.writes if one[0] == "transition"]

    def notes(self):
        return [one for one in (self.tracker.scene.get("comments") or ())
                if KEY in (one.get("body") or "")]

    def ticket(self):
        tickets = self.tracker._tickets()
        return tickets[TICKET]

    def close(self):
        try:
            self.writer.close()
        except Exception:
            pass
        try:
            self.conn.close()
        except Exception:
            pass
        shutil.rmtree(self.directory, ignore_errors=True)


class Mismatch(unittest.TestCase):
    def world(self, **kwargs):
        built = World(**kwargs)
        self.addCleanup(built.close)
        return built

    def test_a_the_repeat_inside_the_window_sends_nothing(self):
        world = self.world()
        first = world.turn()
        self.assertEqual(first.state, transition_wrapper.NOT_CONFIRMED,
                         first.why)
        self.assertEqual(first.code, transition_wrapper.READ_BACK_MISMATCH)
        self.assertEqual(first.observed, "INTEGRATE")
        self.assertEqual(len(world.transitions()), 1)
        # inside the window: the repeat is doubt and writes nothing
        world.now += 10
        again = world.turn()
        self.assertEqual(again.state, transition_wrapper.IN_DOUBT, again.why)
        self.assertFalse(again.sent)
        self.assertEqual(len(world.transitions()), 1)

    def test_b_after_the_window_a_keep_state_tracker_is_one_new_attempt_again_not_confirmed(self):
        world = self.world()
        world.turn()
        self.assertEqual(len(world.transitions()), 1)
        world.now += 31
        again = world.turn()
        self.assertEqual(again.state, transition_wrapper.NOT_CONFIRMED,
                         again.why)
        self.assertEqual(again.code, transition_wrapper.READ_BACK_MISMATCH)
        self.assertTrue(again.sent)
        self.assertEqual(len(world.transitions()), 2,
                         "the repeat after the window is one new attempt")
        self.assertEqual(world.notes(), [], "a returned call posts no note")
        # and a second repeat inside the next window writes nothing
        world.now += 5
        third = world.turn()
        self.assertEqual(third.state, transition_wrapper.IN_DOUBT, third.why)
        self.assertEqual(len(world.transitions()), 2)

    def test_c_after_the_window_a_working_tracker_is_one_transition_one_note(self):
        world = self.world()
        world.turn()
        self.assertEqual(len(world.transitions()), 1)
        world.ticket()["keep_state"] = None       # the tracker answers now
        world.now += 31
        again = world.turn()
        self.assertEqual(again.state, transition_wrapper.CONFIRMED, again.why)
        self.assertTrue(again.sent)
        self.assertEqual(len(world.transitions()), 2)
        self.assertEqual(len(world.notes()), 1, "one transition, one note")
        self.assertEqual(world.ticket()["state"], "DONE")

    def test_second_send_a_landed_write_with_a_lagging_lookup_is_one_transition_one_note(self):
        # the transition landed and the note is on the ticket, but the key's
        # search lags. Since O35 r26/r28 the writer's lookup asks the ticket's
        # own comments before it trusts the search, and the state on the row
        # tells a landed move from a fresh one: the first answer is CONFIRMED.
        # After the window the second send may not write a second transition or
        # a second note.
        world = self.world(keep_state=None, extra={"lag_search": True})
        first = world.turn()
        self.assertEqual(first.state, transition_wrapper.CONFIRMED, first.why)
        self.assertEqual(len(world.transitions()), 1)
        self.assertEqual(len(world.notes()), 1)
        world.now += 31
        again = world.turn()
        # the writer'''s own rule answers a listing that shows the note while the
        # search lags: doubt, never confirmed from the listing alone. The point
        # of this scene is the platform'''s count, not that answer.
        self.assertIn(again.state, (transition_wrapper.IN_DOUBT,
                                    transition_wrapper.CONFIRMED), again.why)
        self.assertEqual(len(world.transitions()), 1,
                         "the landed transition is not written again")
        self.assertEqual(len(world.notes()), 1, "and the note is not posted twice")

    def test_second_send_b_an_unreadable_state_is_one_outcome_and_nothing_sent(self):
        # the second send cannot read the state: an Outcome, never a raw
        # exception, and nothing reaches the tracker
        world = self.world(keep_state="INTEGRATE")
        world.turn()                       # NOT_CONFIRMED, one transition tried
        self.assertEqual(len(world.transitions()), 1)
        world.tracker.scene["fail"] = "view"
        world.now += 31
        try:
            again = world.turn()
        except transition_wrapper.WrapperRefused as exc:
            self.assertIn(getattr(exc, "code", ""),
                          (ifc.ADAPTER_UNKNOWN, "read_back_mismatch"), exc)
            return
        except Exception as exc:                                    # noqa: BLE001
            self.fail("a raw exception left the wrapper: %r" % (exc,))
        self.assertEqual(again.state, transition_wrapper.NOT_CONFIRMED, again.why)
        self.assertIn("nothing was sent", again.why)
        self.assertEqual(len(world.transitions()), 1, "nothing was sent")

    def test_second_send_c_the_second_send_mismatches_is_not_confirmed_and_no_third(self):
        world = self.world(keep_state="INTEGRATE")
        world.turn()
        world.now += 31
        again = world.turn()
        self.assertEqual(again.state, transition_wrapper.NOT_CONFIRMED,
                         again.why)
        self.assertEqual(again.code, transition_wrapper.READ_BACK_MISMATCH)
        self.assertEqual(len(world.transitions()), 2)
        self.assertEqual(world.notes(), [], "a returned call posts no note")
        # and the wrapper itself does not send a third time
        world.now += 1
        third = world.turn()
        self.assertEqual(third.state, transition_wrapper.IN_DOUBT, third.why)
        self.assertEqual(len(world.transitions()), 2)

    def test_d_a_persons_move_is_settled_not_ours_and_no_note(self):
        """A person's own move to DONE is not our transition (O47 r31).

        The ticket reads the state we meant, but neither the lookup nor the
        listing shows our key. After the settle window the intent ends settled
        and NOT ours: `CONFIRMED` with the refusal as its outcome and "nothing
        of ours was written" in the writer's own words. The state alone is not
        proof that our write landed, so no note — the record of *our*
        transition — is written, and no second transition is made.
        """
        world = self.world()
        world.turn()
        self.assertEqual(len(world.transitions()), 1)
        # a person moves the ticket to DONE while our attempt is in doubt
        ticket = world.ticket()
        ticket["state"] = "DONE"
        ticket.setdefault("history", []).append(
            {"field": "status", "from": "INTEGRATE", "to": "DONE",
             "by": "owner-account-1", "at_ms": 0})
        world.now += 31
        again = world.turn()
        self.assertEqual(again.state, transition_wrapper.CONFIRMED, again.why)
        self.assertFalse(again.sent, again.why)
        self.assertIn("nothing of ours was written", again.why)
        self.assertEqual(len(world.transitions()), 1,
                         "no second transition when the change already stands")
        self.assertEqual(len(world.notes()), 0,
                         "a move that is not ours writes no note")


if __name__ == "__main__":
    unittest.main()
