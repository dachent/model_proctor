#!/usr/bin/env python3
"""gov/dispatch.py: completion, the ask's refusals and the roster's faults.

Rows 573 (a lane without its branch and PR is not complete), 624 (a leftover
worktree fails the close), 665's withdrawal (the wiring file has the moved-sha
case) and n2 (b)'s roster: a catalog that will not run is one typed refusal and
no roster means no start.

Run: python -m unittest discover -s packages/arguspilot/tests -p "test_gov_dispatch.py" -v
"""
import json
import sys
import unittest
from pathlib import Path

_HERE = Path(__file__).resolve().parent
if str(_HERE) not in sys.path:
    sys.path.insert(0, str(_HERE))

import gov_kit  # noqa: E402
from gov_kit import GovCase  # noqa: E402

import adapter_doubles  # noqa: E402
import dispatch  # noqa: E402
import interfaces as ifc  # noqa: E402

TICKET = adapter_doubles.TICKET
REPO = "example/assignment"


class Base(GovCase):
    def setUp(self):
        super().setUp()
        self.governor = self.governor()
        self.host = self.governor._raw_code_host
        self.leases = self.governor.leases()

    def branch_and_pr(self):
        self.host.create_branch("step/lane-a", adapter_doubles.HEAD_SHA,
                                "bvh:1")
        return self.host.open_pr("step/lane-a", adapter_doubles.BASE_REF,
                                 "the lane", "b", "bvh:2")


class Complete(Base):
    """Rows 573 and 624: the read-back decides, and a worktree blocks it."""

    def test_a_lane_without_its_branch_and_pr_is_not_complete(self):
        body = dispatch.complete_lane(
            self.host, self.leases, repo=REPO,
            base_ref=adapter_doubles.BASE_REF, lane="s7a/lane-a",
            branch="step/lane-a", verified_sha=adapter_doubles.HEAD_SHA)
        self.assertFalse(body["complete"])
        self.assertEqual(body["code"], ifc.ADAPTER_UNKNOWN)
        self.host.create_branch("step/lane-a", adapter_doubles.HEAD_SHA,
                                "bvh:1")
        body = dispatch.complete_lane(
            self.host, self.leases, repo=REPO,
            base_ref=adapter_doubles.BASE_REF, lane="s7a/lane-a",
            branch="step/lane-a", verified_sha=adapter_doubles.HEAD_SHA)
        self.assertFalse(body["complete"], "a branch with no PR is not complete")
        self.host.open_pr("step/lane-a", adapter_doubles.BASE_REF, "the lane",
                          "b", "bvh:2")
        number = 1
        body = dispatch.complete_lane(
            self.host, self.leases, repo=REPO,
            base_ref=adapter_doubles.BASE_REF, lane="s7a/lane-a",
            branch="step/lane-a", verified_sha=adapter_doubles.HEAD_SHA)
        self.assertTrue(body["complete"], body)
        self.assertEqual(body["pr"], number)

    def test_a_leftover_worktree_fails_close(self):
        self.branch_and_pr()
        lease = self.leases.acquire("worktree", "step/lane-a", "s7a/lane-a",
                                    (ifc.ProcessIdentity.current(),), 3600)
        body = dispatch.complete_lane(
            self.host, self.leases, repo=REPO,
            base_ref=adapter_doubles.BASE_REF, lane="s7a/lane-a",
            branch="step/lane-a", verified_sha=adapter_doubles.HEAD_SHA)
        self.assertFalse(body["complete"])
        self.assertEqual(body["code"], ifc.LEASE_HELD)
        self.leases.release(lease.lease_id, "s7a/lane-a", "the test's lease")
        self.assertTrue(dispatch.complete_lane(
            self.host, self.leases, repo=REPO,
            base_ref=adapter_doubles.BASE_REF, lane="s7a/lane-a",
            branch="step/lane-a", verified_sha=adapter_doubles.HEAD_SHA
        )["complete"])

    def test_an_ask_is_refused_when_the_lane_is_not_complete(self):
        gov_kit.refused(
            self, dispatch.ask_done, ifc.ADAPTER_UNKNOWN, self.governor.store(),
            self.conn, TICKET, code_host=self.host, leases=self.leases,
            repo=REPO, base_ref=adapter_doubles.BASE_REF, lane="s7a/lane-a",
            branch="step/lane-a", verified_sha=adapter_doubles.HEAD_SHA,
            acceptance=self.governor.tracker.read_ticket(TICKET).body)

    def test_a_moved_branch_withdraws_the_ask(self):
        self.branch_and_pr()
        dispatch.ask_done(self.governor.store(), self.conn, TICKET,
                          code_host=self.host, leases=self.leases, repo=REPO,
                          base_ref=adapter_doubles.BASE_REF, lane="s7a/lane-a",
                          branch="step/lane-a",
                          verified_sha=adapter_doubles.HEAD_SHA,
                          acceptance=self.governor.tracker.read_ticket(
                              TICKET).body)
        report = self.tick(self.governor)
        self.assertEqual(dispatch.asks(self.conn)[TICKET]["state"], "open",
                         "an unchanged branch keeps its ask")
        self.host.refs["step/lane-a"] = adapter_doubles.BASE_SHA
        report = self.tick(self.governor)
        withdrawn = [one for one in report.dispatch["asks_withdrawn"]
                     if one.get("state") == "withdrawn"]
        self.assertEqual(len(withdrawn), 1, report.dispatch["asks_withdrawn"])


class Roster(unittest.TestCase):
    """n2 (b): a catalog that will not answer is one typed refusal."""

    def test_a_catalog_that_cannot_run_is_one_refusal(self):
        with self.assertRaises(dispatch.DispatchRefused) as caught:
            dispatch.roster(catalog=str(Path(__file__).resolve().parent /
                                        "no-such-catalog.py"), timeout=20)
        self.assertEqual(caught.exception.code, ifc.ADAPTER_REFUSED)

    def test_a_catalog_that_names_no_model_is_no_roster(self):
        import tempfile
        from pathlib import Path as P
        with tempfile.TemporaryDirectory(prefix="gov-catalog-") as folder:
            path = P(folder) / "empty.py"
            path.write_text("import json\nprint(json.dumps({'models': []}))\n",
                            encoding="utf-8")
            with self.assertRaises(dispatch.DispatchRefused) as caught:
                dispatch.roster(catalog=str(path), timeout=60)
            self.assertEqual(caught.exception.code, ifc.ARGUMENT_MISSING)

    def test_the_shipped_catalog_answers_with_models(self):
        """The real catalog, run once: a machine with no config refuses by name."""
        try:
            models = dispatch.roster(timeout=120)
        except dispatch.DispatchRefused as exc:
            self.assertIn(exc.code, (ifc.ADAPTER_REFUSED, ifc.ADAPTER_UNKNOWN,
                                     ifc.ARGUMENT_MISSING), exc.detail)
            return
        self.assertTrue(models)
        self.assertTrue(all(isinstance(one, str) for one in models))


if __name__ == "__main__":
    unittest.main()
