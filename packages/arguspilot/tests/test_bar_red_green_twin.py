#!/usr/bin/env python3
"""MRG-1#2: a red PR and its green twin, both carrying the owner's approval.

The bar must refuse the red one and **name** the red check, and the green twin
must pass, in the same scene, through the shipped bar (`bar.decision.decide`) on
both host forms -- `hosts.GitHubHost` and `hosts.BitbucketHost` over the platform
double. The rule states **two** approvals, so the owner's own vote and the
governor's are both needed: a third, green PR **without** the owner's approval is
refused, and the refusal names the missing approval.

Run: python -m unittest discover -s packages/arguspilot/tests
     -p "test_bar_red_green_twin.py" -v
"""
import sys
import unittest
from pathlib import Path

from _support import PKG, REPO_ROOT

sys.path.insert(0, str(REPO_ROOT / "core"))
sys.path.insert(0, str(PKG))
sys.path.insert(0, str(PKG / "bar"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import decision  # noqa: E402
import hosts  # noqa: E402
import platform_double as double  # noqa: E402

BASE = double.BASE_BRANCH
#: The repository's own pipeline files, so the required jobs are this repo's
#: (the pre-push manifest names suites, smoke and pinned).
PIPELINE = ("docs/ab/manifest.json", ".bvh/prepush.json",
            ".github/workflows/ci.yml", ".github/workflows/pinned-check.yml")
RED_SHA = "f" * 40
OWNER = "owner"
#: The rule the scene states: the owner's vote and the governor's own.
REQUIRED = 2


class Scene:
    """One platform: a green head, a red twin, and the owner's approval on both.

    The branch rule asks for two approvals, so the green twin carries the owner's
    review (GitHub) / approval (Bitbucket) **and** the governor's own vote (the
    `governor-bar` check run on GitHub; on Bitbucket the bar's rule adds it); a
    third PR is green and carries no owner approval at all.
    """

    def __init__(self, dialect):
        self.dialect = dialect
        state = double.platform()
        state.approvals_required = REQUIRED
        # the branch rule that states the count (a rule that states none is
        # never assumed; this one states two)
        state.present[BASE] = set(state.present.get(BASE) or ()) \
            | {"required_approvals"}
        for rel in PIPELINE:
            blob = "blob-" + rel.replace("/", "-").replace(".", "_")
            state.blobs[blob] = (REPO_ROOT / rel).read_bytes()
            state.trees["tree-base"][rel] = blob
        green = state.branches["main"]
        state.commits[RED_SHA] = {"tree": "tree-head",
                                  "message": "a red change",
                                  "parents": [double.BASE_SHA],
                                  "date": "2026-12-24T10:00:00Z"}
        state.branches["topic-red"] = RED_SHA
        state.runs = {
            "run-green": {"sha": green, "status": "completed",
                          "conclusion": "success",
                          "started_at": "2026-12-24T10:00:00Z",
                          "jobs": [{"name": name, "conclusion": "success"}
                                   for name in ("suites", "smoke", "pinned")]},
            "run-red": {"sha": RED_SHA, "status": "completed",
                        "conclusion": "failure",
                        "started_at": "2026-12-24T10:00:00Z",
                        "jobs": [{"name": "suites", "conclusion": "failure"},
                                 {"name": "smoke", "conclusion": "success"},
                                 {"name": "pinned", "conclusion": "success"}]},
        }
        # the governor's own vote at the green head: the check run the bar itself
        # posts, green, of our App
        state.checks[green] = [{
            "id": 900, "name": "governor-bar", "head_sha": green,
            "status": "completed", "conclusion": "success",
            "started_at": "2026-12-24T10:00:00Z",
            "app": {"slug": double.APP, "id": double.APP_ID}}]
        who = ({"login": OWNER} if dialect == "github"
               else {"account_id": OWNER, "nickname": "owner-nick"})
        self.green = state.add_pr("main", BASE, "a green change", "")
        self.red = state.add_pr("topic-red", BASE, "a red change", "")
        for number, head in ((self.green, green), (self.red, RED_SHA)):
            state.reviews[number] = [{"user": dict(who),
                                      "state": "APPROVED",
                                      "submitted_at": "2026-12-24T10:00:00Z",
                                      "commit_id": head}]
        # the third: green, and no owner's approval
        self.unowned = state.add_pr("main", BASE, "a green change, no owner", "")
        state.reviews[self.unowned] = []
        transport = (double.github(state) if dialect == "github"
                     else double.bitbucket(state))
        self.host = (hosts.GitHubHost(transport, double.REPO,
                                      principal=double.APP)
                     if dialect == "github"
                     else hosts.BitbucketHost(transport, double.REPO))
        self.state = state

    def stores(self):
        state = self.state
        return decision.Stores(
            diff=("docs/ONBOARDING.md",), tested_tree=lambda pr: "tree-head",
            receipts=lambda pr: (), rulings=lambda: (),
            accounts={"owner": [OWNER], "agent": ["agent-bot"],
                      "governor": ["gh-app:%s" % double.APP]},
            texts=lambda pr: (("PR title", state.prs[pr.number]["title"]),))

def reasons(made):
    return [(getattr(one, "code", one), getattr(one, "subject", ""))
            for one in (made.verdict.reasons if made.verdict else ())]


class RedGreenTwin(unittest.TestCase):
    def test_the_red_twin_is_refused_naming_its_check_and_the_green_passes(self):
        for dialect in ("github", "bitbucket"):
            with self.subTest(dialect=dialect):
                scene = Scene(dialect)
                green = decision.decide(scene.host, scene.green, scene.stores())
                red = decision.decide(scene.host, scene.red, scene.stores())
                # both carry the owner's approval: the refusal is not this
                approvers = {(one.author_id, one.head_sha)
                             for one in (green.read.approvals or ())
                             + (red.read.approvals or ())}
                self.assertTrue(approvers, approvers)
                self.assertEqual({head for _who, head in approvers},
                                 {scene.state.prs[scene.green]["head"],
                                  scene.state.prs[scene.red]["head"]})
                # the green twin passes with no reason at all
                self.assertTrue(green.approved, green.codes)
                self.assertEqual(green.codes, [], green.codes)
                # the red one is refused, and the refusal names the check
                self.assertFalse(red.approved, red.codes)
                found = reasons(red)
                self.assertIn(("job_not_success", "suites"), found, found)
                self.assertIn("run_not_success",
                              [code for code, _s in found], found)
                # and nothing about the approval is the reason it failed
                self.assertNotIn("accounts_unread", red.codes, red.codes)
                self.assertNotIn("approval_missing", red.codes, red.codes)

    def test_a_green_head_without_the_owners_approval_is_refused(self):
        for dialect in ("github", "bitbucket"):
            with self.subTest(dialect=dialect):
                scene = Scene(dialect)
                unowned = decision.decide(scene.host, scene.unowned,
                                          scene.stores())
                self.assertFalse(unowned.approved, unowned.codes)
                self.assertIn("approval_missing", unowned.codes, unowned.codes)


if __name__ == "__main__":
    unittest.main()
