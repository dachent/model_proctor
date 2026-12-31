#!/usr/bin/env python3
"""S4-O49 BC-1: a target's base is normalised where the target is loaded.

The review's BC-1 on the joined head:

    An accepted remote-prefixed base makes the owner comment disappear on both
    hosts. Repeat the normal use, with target and bar base spelled
    `origin/integration/s1`. The target reader returned
    `accepted_target origin/integration/s1`. The bar still found and judged PR
    #1. In each of two ticks on each host the owner stage returned
    `acts=[], refused=[]`, the store returned `grants=[]`, and lookup returned
    `key_lookup_missing`.

The lead's rule: a base branch is normalised in ONE place, where the target is
loaded, and everybody after that sees the bare name; what cannot be normalised
is refused at load, by name.

Review 21's two remainders are here too: the conversion happens once
(`refs/heads/origin/x` lands on `origin/x`, not `x`, and the landed stage reads
that branch's head), and an empty, blank or null base is refused at the load
while a padded name is stored without the space; a missing `base_ref` keeps the
answer it had.

Each node drives the shipped `Governor.tick()` over the **real** `GitHubHost` /
`BitbucketHost` on the recorded platform, with the real bar hook and the real
writer: the target's base is spelled with a prefix, the owner's line is a PR
comment, and the tick reads it, issues the grant and spends it on the approval.
A second tick must add nothing and withdraw nothing. A base no branch name can
be read from is refused by the governor's own load.

Run: python -m unittest test_s4_o49_prefixed_base -v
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

import test_s4_o47_merge_owner_to_approval as bed  # noqa: E402
import test_gov_item_receipts as kit  # noqa: E402
import gov_kit  # noqa: E402
import project_config  # noqa: E402

import adapters  # noqa: E402
import gov  # noqa: E402
import hosts  # noqa: E402
import interfaces as ifc  # noqa: E402
import platform_double  # noqa: E402
import tick as tick_module  # noqa: E402

BASE = bed.BASE
REPO = bed.REPO
HEAD = bed.HEAD
LANE = bed.LANE
TICKET = bed.TICKET
CODE_OWNER = bed.CODE_OWNER
GOVERNOR_ACCOUNT = bed.GOVERNOR_ACCOUNT
SCOPE_TEXT = bed.SCOPE_TEXT
OWNER_COMMENT = bed.OWNER_COMMENT


def after_now(hours=10):
    return (datetime.now(timezone.utc).replace(microsecond=0)
            + timedelta(hours=hours)).strftime("%Y-%m-%dT%H:%M:%SZ")


class Prefixed(kit.Base):
    """The O47 bed's world, with the target's base spelled by the node."""

    SPELLING = "origin/" + BASE
    PR_BASE = BASE

    def project(self, dialect):
        """The O47 project: jira's owner, the dialect's code host."""
        return {
            "schema": "bvh.project-config/v1",
            "project_id": "proj-o49",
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
        path = self.roots.tmp / ("project-o49-%s.json" % dialect)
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

    def tracker(self, one):
        return kit.durable_tracker.JsonTracker(str(self.tracker_path))

    def governor_for(self, one, dialect, project_path, checkout=None):
        documents = [dict(gov_kit.TARGET, key="t-" + LANE, lane=LANE,
                          repo=REPO, tracker_ticket=TICKET,
                          base_ref=self.SPELLING,
                          selection={"keys": [TICKET]})]
        body = self.roots.config(
            targets=documents, roster=[], cap=None,
            project=self.project(dialect),
            policy=gov_kit.TARGET["data_policy"],
            bar=self.bar_block(dialect, project_path),
            anchor_issue=TICKET,
            anchor_author=GOVERNOR_ACCOUNT[dialect])
        if checkout is not None:
            body["repo_checkout"] = str(checkout)
        raw = (hosts.GitHubHost(platform_double.github(one), REPO,
                                principal=platform_double.APP)
               if dialect == "github"
               else hosts.BitbucketHost(platform_double.bitbucket(one), REPO,
                                        principal="acc-gov"))
        family = adapters.Adapters("o49-prefixed", self.tracker(one), raw, None)
        gov.register("seats", lambda target, *, models=None, lock=None,
                     observed=None: {
                         "ok": True, "model": (models or ["fake/one"])[0],
                         "state": "passed", "reason": "the o49 stand-in",
                         "lock": "checked" if lock is not None else "none",
                         "observed": bool(observed)})
        governor = tick_module.Governor(body, adapters=family)
        self.addCleanup(governor.close)
        self._settings_present(governor._raw_tracker, self.project(dialect),
                               governor._raw_code_host)
        return governor

    def make_world(self, dialect):
        one, _numbers = kit.platform(merged=(), opened=())
        base_tree = one.trees[one.commits[one.branches[BASE]]["tree"]]
        head_tree = one.trees[kit.TREE]
        for rel in ("docs/ab/manifest.json", ".bvh/prepush.json",
                    ".github/workflows/suites.yml"):
            if rel in head_tree:
                base_tree[rel] = head_tree[rel]
        head = (one.branches["step/" + LANE] if "step/" + LANE in one.branches
                else platform_double.HEAD_SHA)
        checkout = None
        if dialect == "bitbucket":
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
            one.commits[head] = {"tree": kit.TREE,
                                 "message": "the lane's change",
                                 "parents": [one.branches[BASE]]}
        one.branches["step/" + LANE] = head
        one.runs[platform_double.RUN_ONE]["sha"] = head
        # the platform states the base as the node's spelling: the same branch,
        # so the same commit, under the spelling the PR carries
        one.branches.setdefault(self.PR_BASE, one.branches[BASE])
        number = one.add_pr("step/" + LANE, self.PR_BASE, "the lane's change",
                            "")
        return one, number, head, checkout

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

    def receipt(self, tree):
        """The required-runs acceptance receipt at `tree` (MRG-3's question)."""
        import receipts as receipts_module
        import receipt_store
        row = self.conn.execute("SELECT 1 FROM tickets WHERE key=?",
                                (TICKET,)).fetchone()
        if row is None:
            self.ledger.create_ticket(self.conn, TICKET, "the lane's ticket",
                                      at="2026-12-24T00:00:00")
        return receipt_store.ReceiptStore(self.ledger).issue(ifc.Receipt(
            receipt_id="R-o49-1", ticket_key=TICKET,
            acceptance_item=receipts_module.ITEM, assignment_id="A-o49-1",
            provider_kind="code_host_run", provider_id=platform_double.RUN_ONE,
            origin="code_host_run", input_hash="in" * 8,
            artifact_hash="art" * 8, tree_hash=tree, observed_tree_hash=tree,
            terminal_status="passed", verified_tree=tree,
            issued_by="governor", issued_at="2026-12-24T10:00:00Z"))

    def grants(self, governor):
        return [dict(row) for row in governor.store().connection().execute(
            "SELECT id, scope, state, source_id, consumed_at, action_id FROM "
            "grants ORDER BY rowid")]

    def run_case(self, dialect):
        one, number, head, checkout = self.make_world(dialect)
        self.ticket(number=number)
        one.compare_files = ["tests/test_at_a.py"]
        project_path = self.write_project(dialect)
        if dialect == "github":
            tree = "tree-head"
        else:
            tree = subprocess.run(
                [gov_kit.real_git(), "rev-parse", head + "^{tree}"],
                cwd=checkout, check=True, capture_output=True, text=True,
                timeout=300).stdout.strip()
        self.receipt(tree)
        governor = self.governor_for(one, dialect, project_path,
                                     checkout=checkout)
        register = governor.register()
        register.record_ruling(ifc.Ruling(
            ruling_id="ruling-o49-scope", kind="scope", text=SCOPE_TEXT,
            text_hash="", source_id="jira:comment:700", author_kind="owner"))
        line = "GRANT MERGE #%d %s UNTIL %s" % (number, head, after_now())
        self.owner_comment(one, number, dialect, line)
        key = "bvh:bar-approve:%d:%s:1" % (number, head)
        report = governor.run_tick()
        acts = [one_ for one_ in report.owner.get("acts") or ()
                if one_.get("done") == "grant"]
        self.assertEqual(len(acts), 1, (report.owner, report.bar))
        rows = self.grants(governor)
        self.assertEqual([row["id"] for row in rows], ["grant-9001-1"], rows)
        self.assertEqual(rows[0]["scope"], "merge:%s#%d@%s" % (REPO, number,
                                                               head), rows)
        self.assertEqual(rows[0]["source_id"],
                         "%s:comment:9001" % (dialect,), rows)
        prs = report.bar.get("prs") or []
        self.assertEqual(len(prs), 1, report.bar)
        entry = prs[0]
        self.assertTrue(entry["approved"], entry)
        self.assertEqual(entry["grant"]["grant_id"], "grant-9001-1", entry)
        self.assertIsNotNone(rows[0]["consumed_at"],
                             "the approval did not spend the grant")
        self.assertEqual(rows[0]["action_id"], key, rows)
        first = governor._raw_code_host.lookup_by_key(key)
        self.assertTrue(first, "the platform shows no approval of ours")
        self.assertEqual(len(governor._raw_code_host.approvals_at(number, head)
                             or ()), 1)
        # the second tick: nothing twice, nothing withdrawn
        second = governor.run_tick()
        self.assertEqual(second.owner.get("acts") or (), (), second.owner)
        self.assertEqual([one_ for one_ in second.owner.get("refused") or ()
                          if str(one_.get("comment_id")) == "9001"], [],
                         second.owner)
        rows = self.grants(governor)
        self.assertEqual(len(rows), 1, rows)
        self.assertEqual(rows[0]["state"], "active", rows)
        self.assertEqual(rows[0]["action_id"], key, rows)
        again = [one_ for one_ in second.bar.get("prs") or ()
                 if int(one_.get("number") or 0) == number]
        self.assertEqual(len(again), 1, second.bar)
        self.assertEqual(again[0]["attempt"]["state"], "already", again[0])
        later = governor._raw_code_host.lookup_by_key(key)
        self.assertEqual(str(getattr(later, "remote_id", "")),
                         str(getattr(first, "remote_id", "")),
                         "the second tick wrote a second approval")
        self.assertEqual(len(governor._raw_code_host.approvals_at(number, head)
                             or ()), 1)


class GitHubOrigin(Prefixed):
    """GitHub, target `origin/integration/s1`, the PR's own base bare."""

    SPELLING = "origin/" + BASE
    PR_BASE = BASE

    def test_the_owner_line_is_read_and_the_approval_written_once(self):
        self.run_case("github")


class GitHubHeads(Prefixed):
    """GitHub, target `refs/heads/integration/s1`, the PR's own base bare."""

    SPELLING = "refs/heads/" + BASE
    PR_BASE = BASE

    def test_the_owner_line_is_read_and_the_approval_written_once(self):
        self.run_case("github")


class BitbucketOrigin(Prefixed):
    """Bitbucket, target `origin/integration/s1`, the PR's own base bare."""

    SPELLING = "origin/" + BASE
    PR_BASE = BASE

    def test_the_owner_line_is_read_and_the_approval_written_once(self):
        self.run_case("bitbucket")


class BitbucketHeads(Prefixed):
    """Bitbucket, target `refs/heads/integration/s1`, the PR's base bare."""

    SPELLING = "refs/heads/" + BASE
    PR_BASE = BASE

    def test_the_owner_line_is_read_and_the_approval_written_once(self):
        self.run_case("bitbucket")


class Crash(Prefixed):
    """A crash in the middle: the retry issues one grant, and one approval."""

    SPELLING = "origin/" + BASE
    PR_BASE = BASE

    def test_a_crash_in_the_middle_leaves_one_grant_and_one_approval(self):
        import grant_register
        one, number, head, checkout = self.make_world("github")
        self.ticket(number=number)
        one.compare_files = ["tests/test_at_a.py"]
        project_path = self.write_project("github")
        self.receipt("tree-head")
        governor = self.governor_for(one, "github", project_path)
        register = governor.register()
        register.record_ruling(ifc.Ruling(
            ruling_id="ruling-o49-scope", kind="scope", text=SCOPE_TEXT,
            text_hash="", source_id="jira:comment:700", author_kind="owner"))
        line = "GRANT MERGE #%d %s UNTIL %s" % (number, head, after_now())
        self.owner_comment(one, number, "github", line)
        original = grant_register.AuthorityRegister.activate_grant

        def killed(this, *arguments, **options):
            answer = original(this, *arguments, **options)
            raise KeyboardInterrupt("killed after the grant became active")

        grant_register.AuthorityRegister.activate_grant = killed
        try:
            with self.assertRaises(KeyboardInterrupt):
                governor.run_tick()
        finally:
            grant_register.AuthorityRegister.activate_grant = original
        # the crash came before the grant's own transaction committed
        self.assertEqual(self.grants(governor), [],
                         "the crash left a grant behind")
        second = governor.run_tick()
        acts = [one_ for one_ in second.owner.get("acts") or ()
                if one_.get("done") == "grant"]
        self.assertEqual(len(acts), 1, second.owner)
        rows = self.grants(governor)
        self.assertEqual([row["id"] for row in rows], ["grant-9001-1"], rows)
        self.assertEqual(rows[0]["state"], "active", rows)
        key = "bvh:bar-approve:%d:%s:1" % (number, head)
        self.assertTrue(governor._raw_code_host.lookup_by_key(key),
                        "the grant was not spent after the crash")
        self.assertEqual(len(governor._raw_code_host.approvals_at(number, head)
                             or ()), 1)
        third = governor.run_tick()
        self.assertEqual(third.owner.get("acts") or (), (), third.owner)
        self.assertEqual([row["id"] for row in self.grants(governor)],
                         ["grant-9001-1"])
        self.assertEqual(len(governor._raw_code_host.approvals_at(number, head)
                             or ()), 1,
                         "a third tick wrote a second approval")


class OneConversion(Prefixed):
    """`refs/heads/origin/x` lands on `origin/x`: one removal, not two."""

    SPELLING = "refs/heads/origin/" + BASE
    PR_BASE = BASE

    def run_landed(self, dialect):
        one, _numbers = kit.platform(merged=(), opened=())
        other = "c" * 40
        one.trees["tree-second"] = {}
        one.commits[other] = {"tree": "tree-second",
                              "message": "the second name's head",
                              "parents": []}
        one.branches["origin/" + BASE] = other
        self.ticket(number=1)
        project_path = self.write_project(dialect)
        governor = self.governor_for(one, dialect, project_path)
        report = governor.run_tick()
        trees = report.at_receipts.get("trees") or []
        self.assertEqual(len(trees), 1, report.at_receipts)
        entry = trees[0]
        self.assertEqual(entry["head"], other,
                         "the landed stage read another branch's head: %r"
                         % (entry,))
        self.assertEqual(entry["base_ref"], "origin/" + BASE, entry)

    def test_github_landed_stage_reads_the_second_names_head(self):
        self.run_landed("github")

    def test_bitbucket_landed_stage_reads_the_second_names_head(self):
        self.run_landed("bitbucket")


class Unreadable(unittest.TestCase):
    """A base no branch name can be read from is refused at load, by name."""

    def test_a_name_a_branch_cannot_be_is_refused_where_the_target_loads(self):
        roots = gov_kit.Roots()
        self.addCleanup(roots.close)
        body = roots.config(targets=[dict(gov_kit.TARGET,
                                          base_ref="refs/tags/v1")],
                            roster=[], cap=None)
        with self.assertRaises(tick_module.GovRefused) as caught:
            tick_module.Governor(body)
        self.assertEqual(caught.exception.code, ifc.REQUEST_INVALID,
                         caught.exception)
        self.assertIn("refs/tags/v1", str(caught.exception))

    def test_an_empty_blank_or_null_base_is_refused_at_load(self):
        for value in ("", " ", None):
            roots = gov_kit.Roots()
            self.addCleanup(roots.close)
            body = roots.config(targets=[dict(gov_kit.TARGET,
                                              base_ref=value)],
                                roster=[], cap=None)
            with self.assertRaises(tick_module.GovRefused) as caught:
                tick_module.Governor(body)
            self.assertEqual(caught.exception.code, ifc.REQUEST_INVALID,
                             (value, caught.exception))
            self.assertIn(repr(value), str(caught.exception), value)

    def test_a_padded_name_is_stored_without_the_space(self):
        roots = gov_kit.Roots()
        self.addCleanup(roots.close)
        body = roots.config(targets=[dict(gov_kit.TARGET, base_ref="main ")],
                            roster=[], cap=None)
        governor = tick_module.Governor(body)
        self.addCleanup(governor.close)
        self.assertEqual([one["base_ref"] for one in governor.targets],
                         ["main"])

    def test_a_missing_base_keeps_the_answer_it_has(self):
        import targets as targets_module
        roots = gov_kit.Roots()
        self.addCleanup(roots.close)
        document = dict(gov_kit.TARGET)
        document.pop("base_ref")
        body = roots.config(targets=[document], roster=[], cap=None)
        governor = tick_module.Governor(body)
        self.addCleanup(governor.close)
        with self.assertRaises(targets_module.TargetRefused) as caught:
            targets_module.read(document)
        self.assertEqual(caught.exception.code, ifc.ARGUMENT_MISSING,
                         caught.exception)


if __name__ == "__main__":
    unittest.main()
