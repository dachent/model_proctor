#!/usr/bin/env python3
"""PLN-3 "CI failure (repair)": the run refuses the red head, and the repair passes.

The reviewer's rows (lanes/s1/recut-rc-2.md, PLN-3#2 and #3) said the pinned
recovery fixture's red head carried no receipt, so a refusal for the missing
receipt held it whatever the run check said, and the CI run and job checks were
never the reason. This node issues the governor's own receipt at the head's tree
first, then runs the shipped bar hook over a red run: the refusal is the run's
own (`run_not_success`, `job_not_success`), never `receipt_missing`; the repaired
head — the same tree, a green run — is approved.

Run: python -m unittest test_proof2_bar_run_status -v
"""
import json
import sys
import unittest
from pathlib import Path

_HERE = Path(__file__).resolve().parent
_PKG = _HERE.parent
for _path in (_HERE, _PKG / "bar", _PKG / "gov"):
    if str(_path) not in sys.path:
        sys.path.insert(0, str(_path))

import bar_hook  # noqa: E402
import interfaces as ifc  # noqa: E402
import suite  # noqa: E402
import test_gov_bar_real as real  # noqa: E402

HEAD = "a" * 40
REPAIRED = "d" * 40
BASE = "b" * 40
TREE = "tree-head"
SETTINGS = {"integration/s2": (
    ifc.SettingView("required_approvals", "present", "required: 1"),)}


def bed():
    """The bar's real stores, made in a function so no test is collected here."""
    class Bed(real.RealInputs):
        def runTest(self):
            pass
    made = Bed()
    made.setUp()
    return made


def a_run(run_id, sha, status, jobs):
    return ifc.RunView(run_id, sha, status, jobs=tuple(jobs),
                       started_at="2026-12-24T10:00:00Z")


class RedHead(unittest.TestCase):
    def setUp(self):
        self.bed = bed()
        self.bed.setUp()
        self.addCleanup(self.bed._tidy)

    def host(self, run):
        host = real.FakeHost([real.Pr(1, HEAD)], {HEAD: (run,)},
                             settings=SETTINGS)
        host.trees[HEAD] = TREE
        host.trees[REPAIRED] = TREE
        host.changed = ()
        return host

    def tick(self, host):
        body = self.bed.config(host)[0]["bar"]
        body["db"] = str(self.bed.roots.db)
        hook = bar_hook.build({"bar": json.loads(json.dumps(body))},
                              host=host, conn=self.bed.conn,
                              writer=suite.Writer(), ledger=self.bed.conn)
        return dict((one["number"], one)
                    for one in hook.tick()["prs"])[1]

    def test_the_red_head_is_refused_for_its_run_and_the_repair_is_approved(self):
        # the governor's own receipt stands at the head's tree: what refuses the
        # red head must be the run, not a missing receipt
        self.bed.receipt(TREE)
        host = self.host(a_run("r-red", HEAD, "failure",
                               ("suites:failure", "registry:success")))
        red = self.tick(host)
        self.assertFalse(red["approved"], red)
        self.assertIn("run_not_success", red["codes"], red)
        self.assertIn("job_not_success", red["codes"], red)
        self.assertNotIn("receipt_missing", red["codes"],
                         "the refusal is not the red run's own: %r"
                         % (red["codes"],))
        self.assertEqual([one for one in host.writes if one[0] == "approve"],
                         [], "a red head was approved")

        # the repair: a new head with the same tree and a green run
        host.prs[1].head_sha = REPAIRED
        host.runs = {REPAIRED: (a_run("r-green", REPAIRED, "success",
                                      ("suites:success", "registry:success")),)}
        repaired = self.tick(host)
        self.assertTrue(repaired["approved"], repaired)
        self.assertEqual((repaired.get("attempt") or {}).get("state"),
                         "approved", repaired.get("attempt"))


if __name__ == "__main__":
    unittest.main()
