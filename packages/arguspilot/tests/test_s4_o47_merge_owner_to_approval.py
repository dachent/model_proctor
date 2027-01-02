#!/usr/bin/env python3
"""S4-O47 AK-1: the owner's GRANT MERGE comment, spent by the real bar on the
real GitHubHost and BitbucketHost, through real ticks.

The review's AK-1 on `step/S4-O35` found the merge exception unreachable
end-to-end in three ways: (a) the bar never spent `merge:` grants, (b) real
`GitHubHost` had no `.identity()` so every GitHub PR channel was
`owner_account_unknown`, and (c) `pr_items` read only `done_ask` events, hiding an
open PR before lane close and after a fix commit moved its head.

The lead's rule: the ticket of a branch is the lane's ticket, GitHubHost answers
`identity()`, and the open pull requests are the host's open list and the lanes.

Each node drives the shipped `Governor.tick()` over the **real**
`hosts.GitHubHost` / `hosts.BitbucketHost` on the recorded platform, with the
real bar hook and the real writer: the owner's line lives as a PR comment on the
platform, and the tick reads it, issues the grant and spends it on the approval.
Nothing here records a grant by hand.

Run: python -m unittest test_s4_o47_merge_owner_to_approval -v
"""
import json
import subprocess
import sys
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

_HERE = Path(__file__).resolve().parent
if str(_HERE) not in sys.path:
    sys.path.insert(0, str(_HERE))

import test_gov_item_receipts as kit  # noqa: E402
from test_gov_item_receipts import Base as KitBase  # noqa: E402

import adapters  # noqa: E402
import gov  # noqa: E402
import gov_kit  # noqa: E402
import hosts  # noqa: E402
import interfaces as ifc  # noqa: E402
import platform_double  # noqa: E402
import tick as tick_module  # noqa: E402

TICKET = kit.TICKET
LANE = kit.LANE
BASE = kit.BASE
REPO = kit.REPO
HEAD = kit.HEAD
OWNER_COMMENT = 9001
SCOPE_TEXT = "SCOPE %s: docs/**" % TICKET
GOVERNOR_ACCOUNT = {"github": "gh-app:%s" % platform_double.APP,
                    "bitbucket": "acc-gov"}
CODE_OWNER = {"github": "gh:42", "bitbucket": "acc-owner"}


def after_now(hours=1):
    return (datetime.now(timezone.utc).replace(microsecond=0)
            + timedelta(hours=hours)).strftime("%Y-%m-%dT%H:%M:%SZ")


class Bed(KitBase):
    """One platform, one lane's open PR, one real host, the shipped tick."""

    def project(self, dialect):
        return {
            "schema": "bvh.project-config/v1",
            "project_id": "proj-o47",
            "tracker": {"kind": "jira", "url": "https://tracker.invalid",
                        "project": "DEMO", "owner": "000000000000000000000001",
                        "statuses": {"workable": ["In Progress", "CODING"],
                                     "done": ["DONE"], "held": ["BLOCKED"]}},
            "code": {"host": dialect, "repo": REPO,
                     "owner": CODE_OWNER[dialect]},
            "selection": {"keys": [TICKET]},
            "plan_home": {"kind": "comment"},
            "verification": {"trusted_commands": [["make"]]},
            "settings": {"release_refs": []},
            "policy": {},
            "data_policy": {"scan": "secret-engine/v1", "fail_closed": True},
        }

    def write_project(self, dialect):
        import project_config
        path = self.roots.tmp / ("project-o47-%s.json" % dialect)
        path.write_text(json.dumps(self.project(dialect)), encoding="utf-8",
                        newline="\n")
        project_config.load(str(path))
        return path

    def bar_block(self, dialect, project_path):
        return {"bases": [BASE], "refs": [BASE, "main"],
                "accounts": {"agent": ["agent-bot"],
                             "owner": [CODE_OWNER[dialect]],
                             "governor": [GOVERNOR_ACCOUNT[dialect]]},
                "account": GOVERNOR_ACCOUNT[dialect], "settle": 30,
                "project": str(project_path)}

    def governor_for(self, one, dialect, project_path, checkout=None):
        documents = [dict(gov_kit.TARGET, key="t-" + LANE, lane=LANE,
                          repo=REPO, tracker_ticket=TICKET, base_ref=BASE,
                          selection={"keys": [TICKET]})]
        body = self.roots.config(
            targets=documents, roster=[], cap=None,
            project=self.project(dialect),
            policy=gov_kit.TARGET["data_policy"],
            bar=self.bar_block(dialect, project_path),
            anchor_issue=TICKET, anchor_author=GOVERNOR_ACCOUNT[dialect])
        if checkout is not None:
            body["repo_checkout"] = str(checkout)
        raw = (hosts.GitHubHost(platform_double.github(one), REPO,
                                principal=platform_double.APP)
               if dialect == "github"
               else hosts.BitbucketHost(platform_double.bitbucket(one), REPO,
                                        principal="acc-gov"))
        family = adapters.Adapters("o47-merge", self.tracker(one), raw, None)
        gov.register("seats", lambda target, *, models=None, lock=None,
                     observed=None: {
                         "ok": True, "model": (models or ["fake/one"])[0],
                         "state": "passed", "reason": "the o47 stand-in",
                         "lock": "checked" if lock is not None else "none",
                         "observed": bool(observed)})
        governor = tick_module.Governor(body, adapters=family)
        self.addCleanup(governor.close)
        self._settings_present(governor._raw_tracker, self.project(dialect),
                               governor._raw_code_host)
        return governor

    def tracker(self, one):
        return kit.durable_tracker.JsonTracker(str(self.tracker_path))


class OwnerLineToApproval(Bed):
    """AK-1(a)/(b)/(c): one owner comment, one grant, one approval, on both hosts."""

    def owner_comment(self, one, number, dialect, text, phone=OWNER_COMMENT,
                      at=None):
        stamp = at or after_now(1)
        if dialect == "github":
            one.comments[number].append(
                {"id": phone, "body": text, "created_at": stamp,
                 "updated_at": stamp,
                 "user": {"id": 42, "login": "owner-acct"}})
        else:
            one.comments[number].append(
                {"id": phone, "content": {"raw": text},
                 "created_on": stamp, "updated_on": stamp,
                 "user": {"account_id": "acc-owner", "nickname": "owner"}})

    def make_world(self, dialect):
        """The platform, its base branch's facts, and (Bitbucket) a real head commit."""
        one, _numbers = kit.platform(merged=(), opened=())
        # the required-jobs manifest and its workflow stand at the BASE branch,
        # which is where the bar reads them
        base_tree = one.trees[one.commits[one.branches[BASE]]["tree"]]
        head_tree = one.trees[kit.TREE]
        for rel in ("docs/ab/manifest.json", ".bvh/prepush.json",
                    ".github/workflows/suites.yml"):
            if rel in head_tree:
                base_tree[rel] = head_tree[rel]
        head = one.branches["step/" + LANE] if "step/" + LANE in one.branches             else platform_double.HEAD_SHA
        checkout = None
        if dialect == "bitbucket":
            # Bitbucket states no tree id: the head is a real commit, and the
            # tree is git's own object for it (receipts.tree_of's fallback)
            checkout, _sha = self.roots.checkout()
            git = gov_kit.real_git()
            env = gov_kit._git_env(git)
            subprocess.run([git, "commit", "--quiet", "--allow-empty", "-m",
                            "the lane's head"], cwd=checkout, check=True,
                           capture_output=True, env=env, timeout=300)
            head = subprocess.run(
                [git, "rev-parse", "HEAD"], cwd=checkout, check=True,
                capture_output=True, text=True, env=env,
                timeout=300).stdout.strip()
            one.commits[head] = {"tree": kit.TREE, "message": "the lane's change",
                                 "parents": [one.branches[BASE]]}
        one.branches["step/" + LANE] = head
        # the green run is the head's own: the kit's run moves to the real
        # commit a Bitbucket fixture makes, as the platform states one per sha
        one.runs[platform_double.RUN_ONE]["sha"] = head
        number = one.add_pr("step/" + LANE, BASE, "the lane's change", "")
        return one, number, head, checkout

    def receipt(self, tree):
        """The required-runs acceptance receipt at `tree` (MRG-3's question)."""
        import receipt_store
        import receipts as receipts_module
        row = self.conn.execute("SELECT 1 FROM tickets WHERE key=?",
                                (TICKET,)).fetchone()
        if row is None:
            self.ledger.create_ticket(self.conn, TICKET, "the lane's ticket",
                                      at="2026-12-24T00:00:00")
        return receipt_store.ReceiptStore(self.ledger).issue(ifc.Receipt(
            receipt_id="R-o47-1", ticket_key=TICKET,
            acceptance_item=receipts_module.ITEM, assignment_id="A-o47-1",
            provider_kind="code_host_run", provider_id=platform_double.RUN_ONE,
            origin="code_host_run", input_hash="in" * 8,
            artifact_hash="art" * 8, tree_hash=tree, observed_tree_hash=tree,
            terminal_status="passed", verified_tree=tree,
            issued_by="governor", issued_at="2026-12-24T10:00:00Z"))

    def run_dialect(self, dialect):
        one, number, head, checkout = self.make_world(dialect)
        self.ticket(number=number)
        # the diff reaches a T3 path the owner's scope does not name: the two
        # refusals a merge grant exists to except (paths_unruled, scope_outside)
        one.compare_files = ["tests/test_at_a.py"]
        project_path = self.write_project(dialect)
        tree = "tree-head" if dialect == "github" else subprocess.run(
            [gov_kit.real_git(), "rev-parse", head + "^{tree}"],
            cwd=checkout, check=True, capture_output=True, text=True,
            timeout=300).stdout.strip()
        self.receipt(tree)
        governor = self.governor_for(one, dialect, project_path,
                                     checkout=checkout)
        register = governor.register()
        register.record_ruling(ifc.Ruling(
            ruling_id="ruling-o47-scope", kind="scope", text=SCOPE_TEXT,
            text_hash="", source_id="jira:comment:700", author_kind="owner"))
        line = "GRANT MERGE #%d %s UNTIL %s" % (number, head, after_now(10))
        self.owner_comment(one, number, dialect, line)
        report = governor.run_tick()
        # the owner's line was read as one act: the grant, active
        acts = [one_ for one_ in report.owner.get("acts") or ()
                if one_.get("done") == "grant"]
        self.assertEqual(len(acts), 1, (report.owner, report.bar))
        grant_id = "grant-%d-1" % (OWNER_COMMENT,)
        grants = [dict(row) for row in governor.store().connection().execute(
            "SELECT id, scope, state, source_id, consumed_at, action_id FROM "
            "grants ORDER BY rowid")]
        self.assertEqual([row["id"] for row in grants], [grant_id], grants)
        self.assertEqual(grants[0]["scope"],
                         "merge:%s#%d@%s" % (REPO, number, head), grants)
        self.assertEqual(grants[0]["source_id"],
                         "%s:comment:%d" % (dialect, OWNER_COMMENT), grants)
        # the bar spent it: the PR is approved, by this grant, and the approval
        # is on the platform
        prs = report.bar.get("prs") or []
        self.assertEqual(len(prs), 1, report.bar)
        entry = prs[0]
        self.assertTrue(entry["approved"], entry)
        self.assertEqual(entry["grant"]["grant_id"], grant_id, entry)
        self.assertEqual(entry["attempt"]["state"], "approved", entry)
        self.assertIsNotNone(grants[0]["consumed_at"],
                             "the approval did not spend the grant")
        key = "bvh:bar-approve:%d:%s:1" % (number, head)
        self.assertEqual(grants[0]["action_id"], key, grants)
        found = governor._raw_code_host.lookup_by_key(key)
        self.assertTrue(found, "the platform shows no approval of ours: %r"
                        % (found,))

    def test_github_owner_merge_grant_becomes_an_approval(self):
        self.run_dialect("github")

    def test_bitbucket_owner_merge_grant_becomes_an_approval(self):
        self.run_dialect("bitbucket")


if __name__ == "__main__":
    unittest.main()
