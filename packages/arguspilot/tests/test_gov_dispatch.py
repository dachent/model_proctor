#!/usr/bin/env python3
"""gov/dispatch.py: what one tick starts, holds back and closes (S7a P2).

AC20 (dispatch refused on a recorded preflight refusal), table 5.1 row 573 (a
lane without its remote branch and open PR is not complete), row 610 (red main
opens a lane in one tick), row 624 (a leftover worktree fails close) and row 665
(an amended acceptance text withdraws the ask). AC10's dispatch half is here too:
non-gated work is started during a hold.

The code host, the tracker and the session host are the repository's fakes: the
tracker and the host are `core/tests/adapter_doubles.py`'s strict ones; the
session host is a small local stand-in (`FakeHost`) until P3's adapter lands in
lane S7a-A (its first commit is the protocol and the fake host), and it is named
as a stand-in here so no CI run claims it is the adapter.

Run: python -m unittest discover -s packages/arguspilot/tests -p "test_gov_dispatch.py" -v
"""
import sys
import unittest
from datetime import datetime, timezone
from pathlib import Path

_HERE = Path(__file__).resolve().parent
if str(_HERE) not in sys.path:
    sys.path.insert(0, str(_HERE))

import gov_kit  # noqa: E402
from gov_kit import GovCase  # noqa: E402

import adapter_doubles  # noqa: E402
import dispatch  # noqa: E402
import interfaces as ifc  # noqa: E402
import lease_store  # noqa: E402
import quota  # noqa: E402
import target_docs  # noqa: E402  (the shared target fixtures, below)
import tick  # noqa: E402

BASECFG = {"lane_peak_bytes": 1024 ** 3, "provider_max_in_flight": 100,
           "provider_max_input_tokens": 10 ** 9, "tokens_per_lane": 1,
           "max_reading_age_seconds": 600}


class ZClock:
    def __init__(self, start=(2026, 12, 24, 0, 0, 0)):
        self.now = datetime(*start, tzinfo=timezone.utc)

    def __call__(self):
        return self.now.strftime("%Y-%m-%dT%H:%M:%SZ")


class FakeHost:
    """A local stand-in for P3's SessionHost (lane S7a-A's first commit)."""

    def __init__(self):
        self.sessions = {}
        self.started = []
        self.woken = []

    def session_for(self, lane):
        return self.sessions.get(lane)

    def is_idle(self, session_id):
        return True

    def start(self, target, lease_id):
        self.sessions[target.lane] = "sess-" + target.key
        self.started.append((target.key, lease_id))
        return "created"

    def wake(self, session_id, lease_id):
        self.woken.append((session_id, lease_id))
        return "woken"


def a_reading(**over):
    row = {"free_bytes": quota.DISK_FLOOR + 5 * quota.WORKTREE_LEASE_BYTES,
           "ram_bytes": 3 * 1024 ** 3, "wt_bytes": 0, "cache_bytes": 0,
           "session_bytes": 0, "provider_in_flight": 0,
           "provider_input_tokens": 0, "provider_credit": None,
           "provider_source": "injected"}
    row.update(over)
    return row


class Base(GovCase):
    def setUp(self):
        super().setUp()
        self.clock = ZClock()
        self.conn = self.store()
        gov_kit.Roots.mark_incidents_migrated(self.conn)
        self.host = adapter_doubles.StrictCodeHost()
        self.tracker = adapter_doubles.StrictTracker()
        self.session_host = FakeHost()
        self.leases = lease_store.LeaseStore(self.roots.db, clock=self.clock)
        self.addCleanup(self.leases.close)

    def governor(self, targets=None, **over):
        config = self.roots.config(
            targets=list(targets if targets is not None
                         else [target_docs.TARGET]),
            cap=BASECFG, **over)
        governor = tick.Governor(config, tracker=self.tracker,
                                 code_host=self.host,
                                 adapter=self.session_host, clock=self.clock)
        self.addCleanup(governor.close)
        return governor

    def with_reading(self, governor, **over):
        governor.meter().record_reading(a_reading(**over))
        return governor

    def started_tick(self, governor):
        return dispatch.tick(governor, None, at=self.clock())


class Preflight(Base):
    """AC20: a recorded preflight refusal stops dispatch."""

    def test_a_recorded_refusal_stops_dispatch(self):
        """Red when dispatch proceeds past the record."""
        governor = self.with_reading(self.governor())
        dispatch.record_preflight(governor.store(), self.conn, "t-1", "refused",
                                  detail="one route leg is dead", at=self.clock())
        body = self.started_tick(governor)
        self.assertEqual(body["started"], [])
        self.assertEqual(self.session_host.started, [])
        self.assertEqual([row["target"] for row in body["refused"]], ["t-1"])
        self.assertIn("preflight refusal", body["refused"][0]["detail"])

        dispatch.record_preflight(governor.store(), self.conn, "t-1", "passed",
                                  at=self.clock())
        body = self.started_tick(governor)
        self.assertEqual([row["target"] for row in body["started"]], ["t-1"],
                         body)
        self.assertEqual(len(self.session_host.started), 1)


class Complete(Base):
    """Row 573: a local-only lane is not complete."""

    def test_a_lane_without_its_branch_and_pr_is_not_complete(self):
        """Red when a local-only lane reads complete."""
        body = dispatch.complete_lane(
            self.host, self.leases, repo="example/assignment",
            base_ref=adapter_doubles.BASE_REF, lane="s7a/lane-a",
            branch="step/lane-a", verified_sha=adapter_doubles.HEAD_SHA)
        self.assertFalse(body["complete"])
        self.assertEqual(body["code"], ifc.ADAPTER_UNKNOWN)

        self.host.create_branch("step/lane-a", adapter_doubles.HEAD_SHA,
                                "bvh:branch-1")
        body = dispatch.complete_lane(
            self.host, self.leases, repo="example/assignment",
            base_ref=adapter_doubles.BASE_REF, lane="s7a/lane-a",
            branch="step/lane-a", verified_sha=adapter_doubles.HEAD_SHA)
        self.assertFalse(body["complete"], "a branch with no PR is not complete")
        self.assertIn("pull request", body["detail"])

        number = self.host.open_pr("step/lane-a", adapter_doubles.BASE_REF,
                                   "the lane", "body", "bvh:pr-1")
        governor = self.governor()
        ask = dispatch.ask_done(
            governor.store(), self.conn, adapter_doubles.TICKET,
            code_host=self.host, leases=self.leases,
            repo="example/assignment", base_ref=adapter_doubles.BASE_REF,
            lane="s7a/lane-a", branch="step/lane-a",
            verified_sha=adapter_doubles.HEAD_SHA, acceptance="the acceptance",
            at=self.clock())
        self.assertEqual(ask["pr"], number)
        self.assertEqual(ask["state"], "open")
        self.assertEqual(dispatch.asks(self.conn)[adapter_doubles.TICKET]["state"],
                         "open")


class Land(Base):
    """Row 624: a leftover worktree fails the close."""

    def test_a_leftover_worktree_fails_close(self):
        """Red when close passes with a worktree left."""
        self.host.create_branch("step/lane-a", adapter_doubles.HEAD_SHA,
                                "bvh:branch-1")
        self.host.open_pr("step/lane-a", adapter_doubles.BASE_REF, "the lane",
                          "body", "bvh:pr-1")
        lease = self.leases.acquire(
            "worktree", "step/lane-a", "s7a/lane-a",
            [ifc.ProcessIdentity.current()], 3600)
        body = dispatch.complete_lane(
            self.host, self.leases, repo="example/assignment",
            base_ref=adapter_doubles.BASE_REF, lane="s7a/lane-a",
            branch="step/lane-a", verified_sha=adapter_doubles.HEAD_SHA)
        self.assertFalse(body["complete"])
        self.assertEqual(body["code"], ifc.LEASE_HELD)
        self.leases.release(lease.lease_id, "s7a/lane-a", "the test's own lease")
        body = dispatch.complete_lane(
            self.host, self.leases, repo="example/assignment",
            base_ref=adapter_doubles.BASE_REF, lane="s7a/lane-a",
            branch="step/lane-a", verified_sha=adapter_doubles.HEAD_SHA)
        self.assertTrue(body["complete"], body)


class RedMain(Base):
    """Row 610: red main opens a lane in one tick."""

    def test_red_main_opens_a_lane_in_one_tick(self):
        """Red when the lane appears on the second tick."""
        self.host.runs[adapter_doubles.RUN_ID] = ifc.RunView(
            adapter_doubles.RUN_ID, adapter_doubles.BASE_SHA, "failure",
            jobs=("suites",))
        governor = self.with_reading(self.governor())
        body = self.started_tick(governor)
        self.assertEqual(body["red_main"]["state"], "opened", body["red_main"])
        self.assertTrue(body["red_main"]["opened"])
        key = body["red_main"]["ticket"]
        row = self.conn.execute("SELECT * FROM tickets WHERE key=?",
                                (key,)).fetchone()
        self.assertIsNotNone(row, "the lane is opened in the same tick")

        again = self.started_tick(governor)
        self.assertEqual(again["red_main"]["state"], "opened")
        self.assertFalse(again["red_main"]["opened"],
                         "one lane per red head, never a second")
        count = self.conn.execute("SELECT COUNT(*) FROM tickets").fetchone()[0]
        self.assertEqual(count, 1)

    def test_green_main_opens_nothing_and_no_run_is_not_green(self):
        governor = self.with_reading(self.governor())
        body = self.started_tick(governor)
        self.assertEqual(body["red_main"]["state"], "green")
        self.host.runs = {}
        body = self.started_tick(governor)
        self.assertEqual(body["red_main"]["state"], "unknown")
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM tickets")
                         .fetchone()[0], 0)


class Stale(Base):
    """Row 665: an amended acceptance text withdraws the ask."""

    def test_an_amended_acceptance_withdraws_the_ask(self):
        """Red when the ask stands on an amended text."""
        self.host.create_branch("step/lane-a", adapter_doubles.HEAD_SHA,
                                "bvh:branch-1")
        self.host.open_pr("step/lane-a", adapter_doubles.BASE_REF, "the lane",
                          "body", "bvh:pr-1")
        governor = self.with_reading(self.governor())
        dispatch.ask_done(
            governor.store(), self.conn, adapter_doubles.TICKET,
            code_host=self.host, leases=self.leases,
            repo="example/assignment", base_ref=adapter_doubles.BASE_REF,
            lane="s7a/lane-a", branch="step/lane-a",
            verified_sha=adapter_doubles.HEAD_SHA,
            acceptance=self.tracker.read_ticket(adapter_doubles.TICKET).body,
            at=self.clock())
        self.assertEqual(dispatch.asks(self.conn)[adapter_doubles.TICKET]["state"],
                         "open")

        unchanged = self.started_tick(governor)
        self.assertEqual(unchanged["asks_withdrawn"], [])

        view = self.tracker.read_ticket(adapter_doubles.TICKET)
        self.tracker.tickets[adapter_doubles.TICKET] = ifc.TicketView(
            view.key, view.state, view.revision + 1, title=view.title,
            body="the amended acceptance")
        body = self.started_tick(governor)
        self.assertEqual(len(body["asks_withdrawn"]), 1, body)
        self.assertEqual(body["asks_withdrawn"][0]["changed"],
                         ["acceptance_text"])
        self.assertEqual(dispatch.asks(self.conn)[adapter_doubles.TICKET]["state"],
                         "withdrawn")


class Hold(Base):
    """AC10's dispatch half: gated work waits, lead work starts."""

    def test_non_gated_lead_work_is_dispatched_during_a_hold(self):
        """Red when gated work runs, or lead work waits."""
        import grant_register
        import ledger as ledger_module
        register = grant_register.AuthorityRegister(
            ledger_module.Ledger(conn=self.conn))
        register.place_hold("s7a/lane-a", "wait for the owner",
                            "github:comment:7",
                            (ifc.HoldPredicate("time", due_at="2099-01-01T00:00:00"),))
        governor = self.with_reading(
            self.governor(targets=[target_docs.TARGET,
                                   target_docs.other("t-2", "s7a/lane-b")]))
        body = self.started_tick(governor)
        self.assertEqual([row["target"] for row in body["started"]], ["t-2"],
                         body)
        gated = [row for row in body["ready"] if row["target"] == "t-1"][0]
        self.assertIsNotNone(gated["gated_by"])
        self.assertEqual(len(self.session_host.started), 1)
        self.assertEqual(self.session_host.started[0][0], "t-2")


class Wiring(unittest.TestCase):
    """The tick reaches this module without P1 naming it twice."""

    def test_the_tick_finds_this_dispatch(self):
        found = tick._default_dispatch()
        self.assertIsNotNone(found)
        self.assertEqual(found.__qualname__, dispatch.tick.__qualname__)
        self.assertTrue(found.__module__.endswith("dispatch"),
                        found.__module__)


if __name__ == "__main__":
    unittest.main()
