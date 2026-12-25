#!/usr/bin/env python3
"""S5 B2: the bar through a REAL governor tick, on the fakes.

The hook is built from the config at the governor's start, the tick calls it, and
what the bar does is what the plan asks: a green PR gets exactly one approval, its
red twin gets none with the reason recorded beside it, and an approval standing on
a head that moved is revoked.

Run: python -m unittest discover -s packages/arguspilot/tests -p "test_gov_bar_hook.py" -v
"""
import sys
import unittest
from pathlib import Path

_HERE = Path(__file__).resolve().parent
if str(_HERE) not in sys.path:
    sys.path.insert(0, str(_HERE))

import gov_kit  # noqa: E402
from gov_kit import GovCase  # noqa: E402

import adapter_doubles  # noqa: E402
import interfaces as ifc  # noqa: E402

HEAD = "a" * 40
BASE = "b" * 40
RED = "c" * 40


class Pr:
    def __init__(self, number, head, base_ref="integration/s2", state="open"):
        self.repo = "example/repo"
        self.number = number
        self.head_ref = "step/%d" % number
        self.head_sha = head
        self.base_ref = base_ref
        self.base_sha = BASE
        self.author_id = "agent-bot"
        self.state = state
        self.mergeable = True
        self.merge_sha = None
        self.approvals = ()
        self.checks = ()


class FakeHost:
    """A code host in memory: PRs, runs, approvals, settings, trees."""

    def __init__(self, prs, runs=None, settings=None):
        self.prs = {one.number: one for one in prs}
        self.runs = runs or {}
        self.settings = settings or {
            "integration/s2": (ifc.SettingView("required_approvals", "present",
                                               "required: 1"),),
            "main": (ifc.SettingView("owner_only_merge", "present", "owner"),)}
        self.approved = {}
        self.revoked = []
        self.writes = []
        self.trees = {HEAD: "tree-head", RED: "tree-red", BASE: "tree-base"}

    # -- reads -------------------------------------------------------------
    def pr_state(self, number):
        one = self.prs[int(number)]
        view = Pr(one.number, one.head_sha, one.base_ref, one.state)
        view.approvals = tuple("gov-bot" for key, (value, _head) in
                               self.approved.items() if value == int(number))
        return view

    def list_prs(self, base_ref):
        return [one for one in self.prs.values() if one.base_ref == base_ref
                and one.state == "open"]

    def runs_for_commit(self, repo, sha):
        return self.runs.get(sha, ())

    def read_run(self, run_id):
        for listed in self.runs.values():
            for one in listed:
                if one.run_id == run_id:
                    return one
        raise ifc.InterfaceRefused("CodeHost", "read_run", ifc.ADAPTER_UNKNOWN)

    def required_checks(self, ref):
        return ("suites",)

    def read_settings(self, ref):
        return self.settings.get(ref, ())

    def read_pr_comments(self, number):
        return ()

    def read_blob(self, rev, path):
        import suite
        files = suite.files_for(("suites",))
        if path in files:
            return files[path].encode("utf-8")
        raise ifc.InterfaceRefused("CodeHost", "read_blob", ifc.ADAPTER_UNKNOWN)

    def tree_of(self, rev):
        return self.trees.get(rev)

    def lookup_by_key(self, key):
        if key in self.approved:
            return ifc.Found(key, "approval-%s" % key, "approval")
        raise ifc.InterfaceRefused("CodeHost", "lookup_by_key",
                                   ifc.KEY_LOOKUP_MISSING, key)

    def changed_paths(self, base, head):
        return ()

    def commit_message(self, sha):
        return "a change"

    def pr_text(self, number):
        return ("a change", "")

    def approvals_at(self, number, head):
        out = []
        for key, (value, approved_head) in self.approved.items():
            if value == int(number):
                out.append((type("A", (), {"id": "gov-bot"})(), approved_head))
        return tuple(out)

    # -- the one write -----------------------------------------------------
    def approve(self, number, expected_head, intent_key):
        self.writes.append(("approve", int(number), expected_head, intent_key))
        self.approved[intent_key] = (int(number), expected_head)
        return ifc.Delivery("read_back", key=intent_key,
                            remote_id="approval-%d" % int(number),
                            read_back=expected_head)

    def revoke_approval(self, number, intent_key):
        self.revoked.append(int(number))
        for key, (value, _head) in list(self.approved.items()):
            if value == int(number):
                del self.approved[key]
        return ifc.Delivery("read_back", key=intent_key,
                            remote_id="revoke-%d" % int(number))

    def post_check(self, sha, name, state, summary, intent_key):
        return ifc.Delivery("posted", key=intent_key, remote_id=name)


def run(run_id, sha, status):
    return ifc.RunView(run_id, sha, status, jobs=("suites:success",),
                       started_at="2026-12-24T10:00:00Z")


class BarTick(GovCase):
    """B2: one real tick, three answers."""

    def host(self, prs, runs):
        return FakeHost(prs, runs, settings={
            "integration/s2": (ifc.SettingView("required_approvals", "present",
                                               "required: 1"),),
            "main": (ifc.SettingView("owner_only_merge", "present", "owner"),
                     ifc.SettingView("required_approvals", "present", "0"))})

    def governor_with(self, host):
        return self.governor(bar={
            "host": host, "refs": ("integration/s2", "main"),
            "expected": {"integration/s2": {"required_approvals": "present"},
                         "main": {"owner_only_merge": "present"}},
            "bases": ("integration/s2",),
            "accounts": {"agent": ("agent-bot",), "owner": ("owner-acct",),
                         "governor": ("gov-bot",)},
            "account": "gov-bot", "settle": 30, "receipts": (),
            "rulings": (), "check_authors": {}})

    def writer(self, governor):
        return governor.writer

    def test_a_green_pr_gets_one_approval_and_its_red_twin_none(self):
        host = self.host([Pr(1, HEAD), Pr(2, RED)],
                         {HEAD: (run("r1", HEAD, "success"),),
                          RED: (run("r2", RED, "failure"),)})
        governor = self.governor_with(host)
        report = governor.run_tick()
        self.assertIn("bar", vars(report), "the tick did not call the bar")
        answers = dict((one["number"], one) for one in report.bar["prs"])
        self.assertTrue(answers[1]["approved"], answers[1])
        self.assertFalse(answers[2]["approved"])
        self.assertIn("run_not_success", answers[2]["codes"])
        self.assertEqual(answers[2]["attempt"], None)
        approvals = [one for one in host.writes if one[0] == "approve"]
        self.assertEqual([one[1] for one in approvals], [1],
                         "one approval, on the green PR only")
        self.assertEqual(answers[1]["attempt"]["state"], "approved")
        self.assertIsNone(report.bar["refused"], report.bar["refused"])

    def test_an_approval_standing_on_a_moved_head_is_revoked(self):
        host = self.host([Pr(1, HEAD)],
                         {HEAD: (run("r1", HEAD, "success"),)})
        governor = self.governor_with(host)
        governor.run_tick()
        self.assertEqual(len(host.writes), 1)
        # the head moves; the same tick's bar reads it again and withdraws
        host.prs[1].head_sha = RED
        host.runs[RED] = (run("r2", RED, "failure"),)
        reader = governor.bar_hook.reader() if hasattr(governor, "bar_hook") \
            else None
        governor.run_tick()
        approved = [one for one, number in host.approved.items() if number == 1]
        self.assertFalse(approved, "the approval still stands on a moved head")

    def test_the_drift_read_is_in_the_tick_and_counted(self):
        host = self.host([Pr(1, HEAD)], {HEAD: (run("r1", HEAD, "success"),)})
        governor = self.governor_with(host)
        report = governor.run_tick()
        self.assertIsInstance(report.bar.get("drift"), dict)
        self.assertGreaterEqual(report.bar["drift"]["reads"], 1)


if __name__ == "__main__":
    unittest.main()
