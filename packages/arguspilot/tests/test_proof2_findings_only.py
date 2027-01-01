#!/usr/bin/env python3
"""COU-4 R12: a listed council finding never withholds the approval.

The reviewer's rows (lanes/s1/recut-rc-2.md, COU-4#1, #2, #3) found that the
pinned findings nodes exercised `approval.post_findings` and `approve_one` on
their own: making the governor's bar withhold its approval whenever it listed a
finding left them green. This node runs the real tick over the mission's bar
world with one open council finding on the ticket the head's texts name: the
findings list lands on the pull request as the governor's own check, and the
approval lands beside it — the finding is information for the owner's merge
decision, never a hold.

Run: python -m unittest test_proof2_findings_only -v
"""
import json
import sys
import unittest
from pathlib import Path

_HERE = Path(__file__).resolve().parent
_PKG = _HERE.parent
_REPO = _PKG.parents[1]
for _path in (_HERE, _PKG / "bar", _PKG, _REPO / "core"):
    if str(_path) not in sys.path:
        sys.path.insert(0, str(_path))

import closure_store  # noqa: E402
import ledger as ledger_module  # noqa: E402
import mission_runner  # noqa: E402
import platform_double  # noqa: E402
import project_config  # noqa: E402

APP = platform_double.APP
BAR = {"account": "gh-app:%s" % APP,
       "bases": [platform_double.BASE_BRANCH],
       "refs": [platform_double.BASE_BRANCH],
       "accounts": {"owner": ["owner-account-1"], "agent": ["agent-bot"],
                    "governor": ["gh-app:%s" % APP]}}
AT = "2026-12-26T00:00:00Z"
FINDING = "C-1: one open finding, no failing test"


class Listed(unittest.TestCase):
    """One green head, one open council finding, one approval."""

    def setUp(self):
        mission, root = mission_runner.load()
        self.world = mission_runner.World(mission, root, host_variant="github")
        self.addCleanup(self.world.close)
        self.world.start_host()
        state, host, number, base_ref = mission_runner._bar_world(
            self.world, "github")
        checkout = mission_runner._bar_repo(self.world, base_ref)
        self.head = mission_runner._bar_repair(state, "github", number,
                                               checkout)
        # a project's pull request names its ticket; the bar reads the head's
        # own texts to find the ticket whose findings it lists
        state.commits[self.head]["message"] = "%s: the repair" \
            % mission_runner.BAR_TICKET
        self.path = self.world.tmp / "code-host.json"
        platform_double.save(state, self.path)
        governor, target = mission_runner._bar_governor(
            self.world, host, base_ref, BAR["account"], "github")
        mission_runner._bar_lane(self.world, governor, target, AT)
        governor.close()
        ledger = ledger_module.Ledger.open(self.world.db)
        try:
            closure_store.ClosureStore(ledger).record_finding(
                ledger.connection(), "C-1", mission_runner.BAR_TICKET,
                "council", "one open finding, no failing test",
                opened_by="governor", at=AT)
        finally:
            ledger.close()
        settings = project_config.validate(
            project_config.load(self.world.mission_dir / "target.json"))
        # the bar's own ticket list: the project config the bar reads states
        # the tickets this project selected (OPS-1's CFG-1 shape)
        bar_project = self.world.tmp / "bar-project.json"
        bar_project.write_text(json.dumps({
            "schema": "bvh.project-config/v1",
            "project_id": "proj-proof2-bar",
            "tracker": {"kind": "fixture", "url": "https://tracker.invalid",
                        "statuses": {"workable": ["CODING"],
                                     "done": ["DONE"], "held": ["BLOCKED"]}},
            "code": {"host": "fixture-host", "repo": settings["code"]["repo"]},
            "selection": {"keys": [mission_runner.BAR_TICKET]},
            "plan_home": {"kind": "comment"},
            "verification": {"trusted_commands": [["make"]]},
            "settings": {"release_refs": []},
            "policy": {},
            "data_policy": {"scan": "secret-engine/v1", "fail_closed": True},
        }), encoding="utf-8")
        bar = dict(BAR, tickets_from=str(bar_project))
        self.world.config(targets=[{
            "key": "t-bar", "lane": "7", "repo": settings["code"]["repo"],
            "tracker_ticket": mission_runner.BAR_TICKET,
            "base_ref": base_ref,
            "data_policy": project_config._thaw(settings["data_policy"]),
            "selection": {"keys": [mission_runner.BAR_TICKET]}}],
            bar=bar, code_host=self.path)

    def checks(self):
        state = platform_double.load(str(self.path))
        return list(state.checks.get(self.head, []))

    def test_a_listed_finding_does_not_withhold_the_approval(self):
        tick = self.world.tick()
        self.assertEqual(tick.get("rc"), 0, tick.get("err") or tick.get("out"))
        checks = self.checks()
        names = [one.get("name") for one in checks]
        self.assertIn("governor-bar-findings", names,
                      "the finding was not listed on the request")
        listed = [one for one in checks
                  if one.get("name") == "governor-bar-findings"]
        self.assertIn(FINDING, json.dumps(listed[-1].get("output") or {}),
                      "the list does not name the finding it stands for")
        self.assertEqual(listed[-1].get("conclusion"), "neutral",
                         "the finding's list is not neutral")
        self.assertIn("governor-bar", names,
                      "the finding withheld the approval: %s"
                      % json.dumps(checks)[:1200])
        approvals = [one for one in checks
                     if one.get("name") == "governor-bar"
                     and one.get("conclusion") == "success"]
        self.assertEqual(len(approvals), 1, "one head, one approval")


if __name__ == "__main__":
    unittest.main()
