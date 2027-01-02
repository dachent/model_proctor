#!/usr/bin/env python3
"""WIRE-D: the governor writes the bar's receipt, and the bar approves on it.

The stage is `gov/receipts.py`, called by `gov/tick.py` before the bar reads.
Every test here drives the **shipped tick** (`tick.Governor(...).run_tick()`) on
the fake session host, the durable file tracker and the recorded platform
(`tests/platform_double.py`) behind the bar's real adapters, so the receipt the
bar validates is the one the governor wrote from what the host states — no
scene builder, no value a test hands the issuer.

What is proved, point by point (each class is one commit's point):

  * `Granted` — one green head: one receipt with every #121 field, issued by
    `code_host_run` for the runs of that exact SHA, and the bar's approval at
    that head read back from the host;
  * `NotGreen` — a red run and an unfinished run: no receipt at all, and the
    bar says why;
  * `Moved` — a moved head is a new receipt; the old one never validates for
    the new tree; the same tree is one receipt, not two;
  * `OneTicket` — two lanes, two receipts, one ticket each; one branch claimed
    by two tickets issues nothing;
  * `Asked` — a spool request that carries a receipt supplies nothing, and a
    kill between the observation and the write leaves no receipt behind;
  * `NoTree` — a host that states no tree id and no checkout to prove one from:
    the stage says what it proved and writes nothing, and the bar refuses by its
    own words;
  * `GitTree` — the same host, with the governor's checkout and a real git
    repository: the head is fetched by its exact id, git's own tree is the one
    the receipt names, and the bar approves on it; a head the repository does
    not hold gets no receipt.

Run: python -m unittest discover -s packages/arguspilot/tests -p "test_gov_receipts.py" -v
"""
import json
import os
import sqlite3
import subprocess
import sys
import unittest
from pathlib import Path

_HERE = Path(__file__).resolve().parent
if str(_HERE) not in sys.path:
    sys.path.insert(0, str(_HERE))
if str(_HERE.parent / "bar") not in sys.path:
    sys.path.insert(0, str(_HERE.parent / "bar"))

import gov_kit  # noqa: E402
from gov_kit import GovCase  # noqa: E402

import adapters  # noqa: E402
import durable_tracker  # noqa: E402
import hosts  # noqa: E402
import interfaces as ifc  # noqa: E402
import ledger as ledger_module  # noqa: E402
import mint  # noqa: E402
import plan_home  # noqa: E402
import platform_double  # noqa: E402
import receipt_store  # noqa: E402
import receipts as receipts_module  # noqa: E402
import state_service  # noqa: E402
import targets as targets_module  # noqa: E402
import tick as tick_module  # noqa: E402

NOW = "2026-12-26T00:00:00Z"
TICKET = "DEMO-11"
NEXT = "DEMO-12"
LANE = "7"
BRANCH = "step/7"
DIGEST = "d" * 64
ACCOUNT = "gh-app:%s" % platform_double.APP
BASE = platform_double.BASE_BRANCH
RUN = "run-7"


def manifest_blobs(state):
    """The base branch's required-job inventory, as the mission records it."""
    state.blobs["blob-manifest"] = (
        b'{"schema": "bvh.ab.manifest/1", "workflows": ["suites"]}')
    state.blobs["blob-prepush"] = (
        b'{"schema": "bvh.prepush/1", "python": "3.10", '
        b'"workflows": {"suites": [".github/workflows/suites.yml"]}, '
        b'"jobs": []}')
    state.blobs["blob-workflow"] = (
        b"name: suites\njobs:\n  suites:\n    runs-on: fixture\n")
    # the head is a commit on top of the base, so it carries the same files: a
    # compare that listed them as changed would be a fixture's deletion, not a PR
    for tree in ("tree-base", "tree-head"):
        state.trees[tree].update(
            {"docs/ab/manifest.json": "blob-manifest",
             ".bvh/prepush.json": "blob-prepush",
             ".github/workflows/suites.yml": "blob-workflow"})
    return state


def green_platform(branch=BRANCH, base=BASE, head=None, tree=None):
    """One platform with a green head of `branch` and its open PR.

    The fixture's own second run is red (11:00 after 10:00), so a green world is
    the one run that succeeded: the red twin is `red_platform`.
    """
    state = manifest_blobs(platform_double.platform())
    state.runs.pop(platform_double.RUN_TWO, None)
    if base != BASE:
        state.branches[base] = platform_double.BASE_SHA
        state.present[base] = set(state.present[BASE])
    head = head or platform_double.HEAD_SHA
    if head != platform_double.HEAD_SHA:
        state.commits[head] = {"tree": tree or "tree-head",
                               "message": "the next head",
                               "parents": [platform_double.HEAD_SHA]}
    state.branches[branch] = head
    number = state.add_pr(branch, base, "a change", "")
    return state, number


def red_platform(branch=BRANCH, base=BASE):
    """The fixture as it stands: two runs of one head, the later one red."""
    state = manifest_blobs(platform_double.platform())
    if base != BASE:
        state.branches[base] = platform_double.BASE_SHA
        state.present[base] = set(state.present[BASE])
    state.branches[branch] = platform_double.HEAD_SHA
    number = state.add_pr(branch, base, "a change", "")
    return state, number


def host_for(state, dialect="github"):
    if dialect == "github":
        return hosts.GitHubHost(platform_double.github(state),
                                platform_double.REPO,
                                principal=platform_double.APP)
    return hosts.BitbucketHost(platform_double.bitbucket(state),
                               platform_double.REPO, principal="acc-gov")


def account_for(dialect="github"):
    return ACCOUNT if dialect == "github" else "acc-gov"


class OtherHead:
    """A host whose `read_run` names another commit than the listing did."""

    def __init__(self, inner, sha):
        self._inner = inner
        self._sha = sha

    def __getattr__(self, name):
        return getattr(self._inner, name)

    def read_run(self, run_id):
        one = self._inner.read_run(run_id)
        return ifc.RunView(run_id=one.run_id, sha=self._sha,
                           status=one.status, log=one.log, jobs=one.jobs,
                           started_at=one.started_at)


class Base(GovCase):
    """One governor root, one platform, one lane started the way it ships."""

    def setUp(self):
        super().setUp()
        self.ledger = ledger_module.Ledger(conn=self.conn)
        self.start_lane()
        self.owner_scope()

    def owner_scope(self, ticket=TICKET, paths="**",
                    source="github:comment:9001"):
        """S4-O25 (J-4): the owner's ruling the head's ticket now needs.

        The bar refuses a head whose ticket the register holds no owner scope
        ruling for (J-4, step/S4-O35); this fixture's store predates that rule
        and its head is judged against the owner's own scope.
        """
        import grant_register
        register = grant_register.AuthorityRegister(self.ledger)
        register.record_ruling(ifc.Ruling(
            ruling_id="R-scope-1", kind="scope",
            text="SCOPE %s: %s" % (ticket, paths), text_hash="",
            source_id=source, author_kind="owner", verbatim=True,
            created_at="2026-12-24T10:00:00"))

    def start_lane(self, ticket=TICKET, lane=LANE, run=None, session="sid-1"):
        """Create the ticket, open and bind its run, and record its plan."""
        store = self.ledger
        run = run or ("run-" + str(lane))
        if self.conn.execute("SELECT 1 FROM tickets WHERE key=?",
                             (ticket,)).fetchone() is None:
            store.create_ticket(self.conn, ticket, "the lane's ticket", at=NOW)
        if self.conn.execute("SELECT 1 FROM runs WHERE id=?",
                             (run,)).fetchone() is None:
            store.open_run(self.conn, run, ticket, at=NOW)
        revision = store.current_revision(self.conn, "run", run)
        store.bind_run(self.conn, run, session,
                       "step/" + str(lane).strip("/"), revision, at=NOW)
        if self.conn.execute("SELECT 1 FROM plans WHERE id=?",
                             ("plan-" + ticket,)).fetchone() is None:
            store.record_plan(self.conn, "plan-" + ticket, ticket, "comment:1",
                              DIGEST, state="VERIFIED",
                              digest_source="owner_plan",
                              owner_source_id="acct-owner", at=NOW)
            plan_home.record_current(
                store, self.conn, ticket, digest=DIGEST, locator="comment:1",
                version="v1", author_source="acct-owner",
                cause="owner_plan_consumed", at=NOW)
        self.conn.commit()

    def config(self, targets, dialect="github", roster=None, base=BASE, **over):
        bar = {"account": account_for(dialect), "bases": [base],
               "refs": [base],
               "accounts": {"owner": ["owner-account-1"],
                            "agent": ["agent-bot"],
                            "governor": [account_for(dialect)]}}
        body = self.roots.config(targets=targets, roster=list(roster or ()),
                                 cap=None, project=None,
                                 policy=gov_kit.TARGET["data_policy"],
                                 bar=bar)
        body.update(over)
        return body

    def governor(self, state, number, dialect="github", lane=LANE,
                 ticket=TICKET, base=BASE, code_host=None, **over):
        """The shipped governor, its adapters bound to this platform."""
        target = dict(gov_kit.TARGET)
        target.update({"key": "t-" + lane, "lane": lane,
                       "repo": platform_double.REPO,
                       "tracker_ticket": ticket, "base_ref": base,
                       "selection": {"keys": [ticket]}})
        self.target = targets_module.read(target)
        body = self.config([target], dialect=dialect, base=base, **over)
        family = adapters.Adapters(
            "receipts-test",
            durable_tracker.JsonTracker(str(self.roots.tmp / "tracker.json")),
            code_host or host_for(state, dialect), None)
        governor = tick_module.Governor(body, adapters=family)
        self.addCleanup(governor.close)
        minted = mint.mint_for_start(governor, self.target, DIGEST,
                                     "lease-" + lane, "run-" + lane,
                                     branch="step/" + lane, at=NOW)
        self.assertTrue(minted, "the lane was not minted")
        self.assignment = minted["assignment_id"]
        return governor

    def tick(self, governor):
        return governor.run_tick()

    def rows(self, sql, args=()):
        conn = sqlite3.connect(str(self.roots.db))
        conn.row_factory = sqlite3.Row
        try:
            return [dict(row) for row in conn.execute(sql, args)]
        finally:
            conn.close()

    def receipts(self):
        return self.rows("SELECT * FROM receipts ORDER BY rowid")

    def bar_pr(self, report):
        return (report.bar.get("prs") or [{}])[0]


class Granted(Base):
    """Point 1: a green head gets one receipt, and the bar approves on it."""

    def test_one_green_head_is_one_receipt_and_the_bar_approves(self):
        state, number = green_platform()
        host = host_for(state)
        governor = self.governor(state, number)
        report = self.tick(governor)
        self.assertEqual(report.refused, {}, report.refused)
        self.assertEqual(len(report.receipts["issued"]), 1,
                         report.receipts)
        receipt_id = report.receipts["issued"][0]
        rows = self.receipts()
        self.assertEqual(len(rows), 1, rows)
        row = rows[0]
        self.assertEqual(row["id"], receipt_id)
        self.assertEqual(row["ticket_key"], TICKET)
        self.assertEqual(row["acceptance_item"], receipts_module.ITEM)
        self.assertEqual(row["assignment_id"], self.assignment)
        self.assertEqual(row["run_id"], RUN)
        self.assertEqual(row["provider_kind"], "code_host_run")
        self.assertEqual(row["provider_id"], platform_double.RUN_ONE)
        self.assertEqual(row["origin"], "code_host_run")
        self.assertEqual(row["input_hash"], platform_double.HEAD_SHA)
        self.assertEqual(row["tree_hash"], "tree-head")
        self.assertEqual(row["observed_tree_hash"], "tree-head")
        self.assertEqual(row["verified_tree"], "tree-head")
        self.assertEqual(row["terminal_status"], "passed")
        self.assertEqual(row["usage_state"], "unknown")
        self.assertIsNone(row["usage_id"])
        self.assertEqual(row["issued_by"], "governor")
        # the artifact hash is the run evidence the host states, not a label
        evidence = {"head": platform_double.HEAD_SHA, "tree": "tree-head",
                    "tree_source": "host", "required": ["suites"],
                    "runs": [{"id": platform_double.RUN_ONE,
                              "sha": platform_double.HEAD_SHA,
                              "status": "success",
                              "started_at": "2026-12-24T10:00:00Z",
                              "jobs": ["suites:success"]}]}
        self.assertEqual(row["artifact_hash"], receipt_store.exact_hash(
            json.dumps(evidence, sort_keys=True, separators=(",", ":"),
                       ensure_ascii=True)))
        # the store's own reader agrees, and only for this tree
        store = receipt_store.ReceiptStore(self.ledger)
        stored = store.validate(receipt_id, "tree-head")
        self.assertEqual(stored.receipt_id, receipt_id)
        gov_kit.refused(self, store.validate, ifc.RECEIPT_TREE_MISMATCH,
                        receipt_id, "tree-other")
        # the bar approved at the head, and the host shows the approval
        entry = self.bar_pr(report)
        self.assertTrue(entry["approved"], entry)
        self.assertEqual((entry.get("attempt") or {}).get("state"), "approved",
                         entry.get("attempt"))
        found = host.lookup_by_key(
            "bvh:bar-approve:%d:%s" % (number, platform_double.HEAD_SHA))
        self.assertEqual(getattr(found, "kind", None), "approval")
        # one receipt event, the one the store wrote
        events = gov_kit.events(self.conn, entity_type="receipt", kind="receipt")
        self.assertEqual([one["entity_id"] for one in events], [receipt_id])

    def test_the_same_head_again_is_the_same_receipt(self):
        """A second tick does not write a second row for one head."""
        state, number = green_platform()
        governor = self.governor(state, number)
        self.tick(governor)
        second = self.tick(governor)
        self.assertEqual(second.receipts["issued"], [], second.receipts)
        self.assertEqual(second.receipts["covered"],
                         ["R-%s-%s-%s" % (TICKET, receipts_module.ITEM_SLUG,
                                          platform_double.HEAD_SHA[:12])],
                         second.receipts)
        self.assertEqual(len(self.receipts()), 1, self.receipts())


class NotGreen(Base):
    """Point 2: a red or unfinished run is no passing receipt, and the bar says so."""

    def test_a_red_run_writes_no_receipt(self):
        state, number = red_platform()      # the fixture: run-2 is red, latest
        governor = self.governor(state, number)
        report = self.tick(governor)
        self.assertEqual(report.receipts["issued"], [], report.receipts)
        self.assertEqual(self.receipts(), [])
        codes = [one["code"] for one in report.receipts["named"]]
        self.assertIn("run_not_success", codes, report.receipts["named"])
        entry = self.bar_pr(report)
        self.assertFalse(entry["approved"], entry)
        self.assertIn("receipt_missing", entry["codes"], entry)

    def test_an_unfinished_run_writes_no_receipt(self):
        state, number = green_platform()
        state.runs[platform_double.RUN_ONE] = dict(
            state.runs[platform_double.RUN_ONE], status="in_progress",
                               conclusion=None)
        governor = self.governor(state, number)
        report = self.tick(governor)
        self.assertEqual(report.receipts["issued"], [], report.receipts)
        self.assertEqual(self.receipts(), [])
        codes = [one["code"] for one in report.receipts["named"]]
        self.assertIn("run_not_success", codes, report.receipts["named"])
        self.assertFalse(self.bar_pr(report)["approved"])

    def test_a_run_that_names_another_commit_writes_no_receipt(self):
        state, number = green_platform()
        governor = self.governor(
            state, number,
            code_host=OtherHead(host_for(state), "e" * 40))
        report = self.tick(governor)
        self.assertEqual(report.receipts["issued"], [], report.receipts)
        self.assertEqual(self.receipts(), [])
        codes = [one["code"] for one in report.receipts["named"]]
        self.assertIn("run_other_head", codes, report.receipts["named"])


class Moved(Base):
    """Point 3: a moved head is a new receipt; the old never passes a new tree."""

    def test_a_moved_head_is_a_new_receipt_and_the_old_one_is_refused(self):
        state, number = green_platform()
        governor = self.governor(state, number)
        first = self.tick(governor)
        old = first.receipts["issued"][0]
        # the repair: a new commit, a new tree, a green run, the PR moved
        repaired = "d" * 40
        state.commits[repaired] = {"tree": "tree-repaired",
                                   "message": "the repair",
                                   "parents": [platform_double.HEAD_SHA]}
        state.trees["tree-repaired"] = {
            "README.md": "blob-repaired",
            # the repair commit carries the pipeline its base carried
            "docs/ab/manifest.json": "blob-manifest",
            ".bvh/prepush.json": "blob-prepush",
            ".github/workflows/suites.yml": "blob-workflow"}
        state.blobs["blob-repaired"] = b"the repair\n"
        state.branches[BRANCH] = repaired
        state.prs[number]["head"] = repaired
        state.runs["run-repaired"] = {
            "sha": repaired, "status": "completed", "conclusion": "success",
            "started_at": "2026-12-24T12:00:00Z",
            "jobs": [{"name": "suites", "conclusion": "success"}]}
        second = self.tick(governor)
        self.assertEqual(len(second.receipts["issued"]), 1, second.receipts)
        new = second.receipts["issued"][0]
        self.assertNotEqual(new, old)
        self.assertTrue(new.endswith(repaired[:12]), new)
        rows = {one["id"]: one for one in self.receipts()}
        self.assertEqual(rows[new]["tree_hash"], "tree-repaired")
        self.assertEqual(rows[old]["tree_hash"], "tree-head")
        store = receipt_store.ReceiptStore(self.ledger)
        gov_kit.refused(self, store.validate, ifc.RECEIPT_TREE_MISMATCH,
                        old, "tree-repaired")
        self.assertTrue(self.bar_pr(second)["approved"], self.bar_pr(second))

    def test_the_same_tree_under_a_new_head_is_the_one_receipt(self):
        """The store allows one passed row per tree: a new head of one tree is covered."""
        state, number = green_platform()
        governor = self.governor(state, number)
        first = self.tick(governor)
        old = first.receipts["issued"][0]
        again = "f" * 40
        state.commits[again] = {"tree": "tree-head", "message": "same tree",
                                "parents": [platform_double.HEAD_SHA]}
        state.branches[BRANCH] = again
        state.prs[number]["head"] = again
        state.runs["run-again"] = {
            "sha": again, "status": "completed", "conclusion": "success",
            "started_at": "2026-12-24T13:00:00Z",
            "jobs": [{"name": "suites", "conclusion": "success"}]}
        second = self.tick(governor)
        self.assertEqual(second.receipts["issued"], [], second.receipts)
        self.assertEqual(second.receipts["covered"], [old], second.receipts)
        self.assertEqual(len(self.receipts()), 1, self.receipts())
        self.assertTrue(self.bar_pr(second)["approved"], self.bar_pr(second))

    def test_no_run_of_the_new_head_writes_nothing(self):
        state, number = green_platform()
        governor = self.governor(state, number)
        self.tick(governor)
        moved = "a" * 39 + "c"
        state.commits[moved] = {"tree": "tree-moved", "message": "no run yet",
                                "parents": [platform_double.HEAD_SHA]}
        state.trees["tree-moved"] = {"README.md": "blob-moved"}
        state.branches[BRANCH] = moved
        state.prs[number]["head"] = moved
        second = self.tick(governor)
        self.assertEqual(second.receipts["issued"], [], second.receipts)
        codes = [one["code"] for one in second.receipts["named"]]
        self.assertIn("run_missing", codes, second.receipts["named"])
        self.assertFalse(self.bar_pr(second)["approved"])


class OneTicket(Base):
    """Point 4: one receipt covers one ticket, and one branch is one lane."""

    def test_two_lanes_get_two_receipts_and_one_ticket_each(self):
        state, _ = green_platform()
        second_branch = "step/8"
        second_head = "e" * 40
        state.commits[second_head] = {"tree": "tree-eight",
                                      "message": "the second lane",
                                      "parents": [platform_double.HEAD_SHA]}
        state.trees["tree-eight"] = {"README.md": "blob-eight"}
        state.blobs["blob-eight"] = b"the second\n"
        state.branches[second_branch] = second_head
        number = state.add_pr(second_branch, BASE, "the second change", "")
        state.runs["run-eight"] = {
            "sha": second_head, "status": "completed", "conclusion": "success",
            "started_at": "2026-12-24T14:00:00Z",
            "jobs": [{"name": "suites", "conclusion": "success"}]}
        self.start_lane(ticket=TICKET, lane=LANE)
        self.start_lane(ticket=NEXT, lane="8", run="run-8", session="sid-8")
        target = dict(gov_kit.TARGET)
        target.update({"key": "t-7", "lane": LANE,
                       "repo": platform_double.REPO,
                       "tracker_ticket": TICKET, "base_ref": BASE,
                       "selection": {"keys": [TICKET]}})
        other = dict(target, key="t-8", lane="8", tracker_ticket=NEXT,
                     selection={"keys": [NEXT]})
        body = self.config([target, other])
        family = adapters.Adapters(
            "receipts-test",
            durable_tracker.JsonTracker(str(self.roots.tmp / "tracker.json")),
            host_for(state), None)
        governor = tick_module.Governor(body, adapters=family)
        self.addCleanup(governor.close)
        for lane, ticket, run in ((LANE, TICKET, RUN), ("8", NEXT, "run-8")):
            minted = mint.mint_for_start(
                governor, targets_module.read(dict(target, lane=lane,
                                                   tracker_ticket=ticket)),
                DIGEST, "lease-" + lane, run, branch="step/" + lane, at=NOW)
            self.assertTrue(minted)
        report = self.tick(governor)
        self.assertEqual(len(report.receipts["issued"]), 2, report.receipts)
        rows = {one["ticket_key"]: one for one in self.receipts()}
        self.assertEqual(sorted(rows), [TICKET, NEXT])
        self.assertEqual(rows[TICKET]["tree_hash"], "tree-head")
        self.assertEqual(rows[NEXT]["tree_hash"], "tree-eight")
        self.assertNotEqual(rows[TICKET]["id"], rows[NEXT]["id"])

    def test_one_branch_claimed_by_two_tickets_issues_nothing(self):
        state, number = green_platform()
        self.start_lane(ticket=TICKET, lane=LANE)
        # a second ticket bound to the same branch: two lanes, one PR
        self.start_lane(ticket=NEXT, lane=LANE, run="run-12", session="sid-12")
        governor = self.governor(state, number, ticket=TICKET)
        # the second ticket's own target, under the same branch
        governor.targets = list(governor.targets) + [dict(
            gov_kit.TARGET, key="t-12", lane=LANE,
            repo=platform_double.REPO, tracker_ticket=NEXT, base_ref=BASE,
            selection={"keys": [NEXT]})]
        report = self.tick(governor)
        self.assertEqual(report.receipts["issued"], [], report.receipts)
        self.assertEqual(self.receipts(), [])
        codes = [one["code"] for one in report.receipts["named"]]
        self.assertEqual(codes.count("branch_shared"), 2, report.receipts)


def kill_after_observe(roots_tmp):
    """The child of `test_a_kill_between_observe_and_write`: observe, then die."""
    roots_tmp = Path(roots_tmp)
    body = json.loads((roots_tmp / "kill-config.json").read_text(
        encoding="utf-8"))
    state, _number = green_platform()
    family = adapters.Adapters(
        "receipts-test",
        durable_tracker.JsonTracker(str(roots_tmp / "tracker.json")),
        host_for(state), None)
    governor = tick_module.Governor(body, adapters=family)
    receipts_module.stage(governor, after_observe=lambda pending: os._exit(9))
    os._exit(0)


class Asked(Base):
    """Point 5: a spool request supplies nothing, and a kill leaves nothing."""

    def test_a_request_that_carries_a_receipt_supplies_nothing(self):
        state, number = green_platform()
        governor = self.governor(state, number)
        request = ifc.StateRequest(
            request_id="receipt-1", sid="ops", verb="receipt",
            register_revision=0,
            payload={"receipt": {"tree_hash": "tree-head",
                                 "terminal_status": "passed",
                                 "ticket_key": TICKET,
                                 "origin": "governor"}})
        state_service.write_request(Path(governor.spool), request)
        report = self.tick(governor)
        answer = state_service.read_answer(Path(governor.spool), "ops",
                                           "receipt-1")
        self.assertFalse(answer.ok, answer)
        self.assertEqual(answer.code, ifc.REQUEST_INVALID, answer)
        # the only receipt is the governor's own, and it is its own observation
        rows = self.receipts()
        self.assertEqual(len(rows), 1, rows)
        self.assertEqual(rows[0]["origin"], "code_host_run")
        self.assertEqual(rows[0]["artifact_hash"],
                         (report.receipts["issued"] and
                          [one for one in rows
                           if one["id"] in report.receipts["issued"]][0]
                          ["artifact_hash"]), rows)

    def test_a_kill_between_observe_and_write_leaves_no_receipt(self):
        state, number = green_platform()
        governor = self.governor(state, number)
        config_path = self.roots.tmp / "kill-config.json"
        config_path.write_text(json.dumps(self.config([dict(
            gov_kit.TARGET, key="t-7", lane=LANE,
            repo=platform_double.REPO, tracker_ticket=TICKET, base_ref=BASE,
            selection={"keys": [TICKET]})])), encoding="utf-8")
        governor.close()                 # the child takes the mutex
        child = self.roots.tmp / "kill_between.py"
        child.write_text(
            "import sys\n"
            "sys.path.insert(0, %r)\n"
            "import test_gov_receipts as probe\n"
            "probe.kill_after_observe(%r)\n"
            % (str(_HERE), str(self.roots.tmp)), encoding="utf-8")
        env = {key: value for key, value in os.environ.items()
               if not key.upper().startswith("PYTHON")}
        env.update({"TEMP": str(self.roots.tmp), "TMP": str(self.roots.tmp),
                    "PYTHONPATH": ""})
        run = subprocess.run([sys.executable, "-B", str(child),
                              str(self.roots.tmp)],
                             env=env, cwd=str(self.roots.tmp),
                             capture_output=True, text=True, timeout=180)
        self.assertEqual(run.returncode, 9,
                         "child said: %s %s" % (run.stdout, run.stderr))
        self.assertEqual(self.receipts(), [])
        self.assertEqual(gov_kit.events(self.conn, entity_type="receipt"), [])
        # the next tick, in this process, writes the same receipt once
        again = self.governor(state, number)
        second = self.tick(again)
        self.assertEqual(len(second.receipts["issued"]), 1, second.receipts)
        self.assertEqual(len(self.receipts()), 1, self.receipts())
def git_run(*args, where=None):
    """One git command in a test repository; a failure is the test's own."""
    command = ["git"] + (["-C", str(where)] if where is not None else [])
    done = subprocess.run(command + [str(one) for one in args],
                          capture_output=True, text=True, timeout=120)
    if done.returncode != 0:
        raise AssertionError("git %s failed: %s %s"
                             % (args, done.stdout, done.stderr))
    return done.stdout.strip()


def git_repo(tmp, branch=BRANCH):
    """A bare origin, a checkout that does not hold the head, and the head.

    The head is committed in a second clone and pushed, so the governor's
    checkout proves it only by fetching the exact id from origin — which is the
    path the stage takes for a host that states no tree.
    """
    tmp = Path(tmp)
    origin = tmp / "origin.git"
    work = tmp / "checkout"
    author = tmp / "author"
    git_run("init", "-q", "--bare", str(origin))
    git_run("init", "-q", str(work))
    git_run("config", "user.name", "lane", where=work)
    git_run("config", "user.email", "lane@example.invalid", where=work)
    (work / "README.md").write_text("the base\n", encoding="utf-8")
    git_run("add", "-A", where=work)
    git_run("commit", "-q", "-m", "the base", where=work)
    git_run("remote", "add", "origin", str(origin), where=work)
    git_run("push", "-q", "origin", "HEAD:refs/heads/main", where=work)
    subprocess.run(["git", "clone", "-q", str(origin), str(author)],
                   capture_output=True, text=True, timeout=120, check=True)
    git_run("config", "user.name", "lane", where=author)
    git_run("config", "user.email", "lane@example.invalid", where=author)
    (author / "README.md").write_text("the change\n", encoding="utf-8")
    git_run("add", "-A", where=author)
    git_run("commit", "-q", "-m", "the change", where=author)
    git_run("push", "-q", "origin", "HEAD:refs/heads/" + branch, where=author)
    head = git_run("rev-parse", "HEAD", where=author)
    return work, head, git_run("rev-parse", "HEAD^{tree}", where=author)


class NoTree(Base):
    """Point 6: a host that states no tree, with nothing to prove one from."""

    def test_without_a_checkout_the_stage_writes_nothing(self):
        base = "integration/x"
        state, number = green_platform(branch=BRANCH, base=base)
        governor = self.governor(state, number, dialect="bitbucket", base=base)
        report = self.tick(governor)
        self.assertEqual(report.receipts["issued"], [], report.receipts)
        self.assertEqual(self.receipts(), [])
        named = [one for one in report.receipts["named"]
                 if one["code"] == "tree_unread"]
        self.assertTrue(named, report.receipts["named"])
        self.assertIn("states no tree id", named[0]["detail"], named[0])
        self.assertIn("repo_checkout", named[0]["detail"], named[0])
        self.assertIn(platform_double.RUN_ONE, named[0]["detail"], named[0])
        entry = self.bar_pr(report)
        self.assertFalse(entry["approved"], entry)
        self.assertIn("receipts_unread", entry["codes"], entry)


class GitTree(Base):
    """Point 7: the tree is proved from git where the host states none."""

    def bitbucket_world(self, tmp):
        """The Bitbucket double, its rule stating a count, and a real head."""
        base = "integration/x"
        state, number = green_platform(branch=BRANCH, base=base)
        state.present[base] = set(state.present[BASE]) | {
            "required_approvals"}
        work, head, tree = git_repo(tmp)
        state.branches[BRANCH] = head
        state.prs[number]["head"] = head
        state.commits[head] = {"tree": tree, "message": "the change",
                               "parents": [platform_double.BASE_SHA]}
        state.runs["run-git"] = {
            "sha": head, "status": "completed", "conclusion": "success",
            "started_at": "2026-12-24T10:00:00Z",
            "jobs": [{"name": "suites", "conclusion": "success"}]}
        return state, number, base, work, head, tree

    def test_bitbucket_proves_the_tree_from_git_and_the_bar_approves(self):
        state, number, base, work, head, tree = self.bitbucket_world(
            self.roots.tmp / "git")
        host = host_for(state, "bitbucket")
        governor = self.governor(state, number, dialect="bitbucket", base=base,
                                 repo_checkout=str(work))
        report = self.tick(governor)
        self.assertEqual(report.refused, {}, report.refused)
        self.assertEqual(len(report.receipts["issued"]), 1, report.receipts)
        lane = report.receipts["lanes"][0]
        self.assertEqual(lane["tree"], tree, lane)
        rows = self.receipts()
        self.assertEqual(len(rows), 1, rows)
        row = rows[0]
        self.assertEqual(row["tree_hash"], tree)
        self.assertEqual(row["observed_tree_hash"], tree)
        self.assertEqual(row["verified_tree"], tree)
        self.assertEqual(row["terminal_status"], "passed")
        # the evidence names the source it was proved from
        evidence = {"head": head, "tree": tree, "tree_source": "git object",
                    "required": ["suites"],
                    "runs": [{"id": "run-git", "sha": head,
                              "status": "success",
                              "started_at": "2026-12-24T10:00:00Z",
                              "jobs": ["suites:success"]}]}
        self.assertEqual(row["artifact_hash"], receipt_store.exact_hash(
            json.dumps(evidence, sort_keys=True, separators=(",", ":"),
                       ensure_ascii=True)))
        store = receipt_store.ReceiptStore(self.ledger)
        stored = store.validate(row["id"], tree)
        self.assertEqual(stored.tree_hash, tree)
        # the same tree, read by the bar's own function, is the one the bar took
        self.assertEqual(receipts_module.tree_of(host, head, str(work)).tree,
                         tree)
        # and the bar approved at the head on that receipt, read back
        entry = self.bar_pr(report)
        self.assertTrue(entry["approved"], entry)
        self.assertEqual((entry.get("attempt") or {}).get("state"), "approved",
                         entry.get("attempt"))
        found = host.lookup_by_key("bvh:bar-approve:%d:%s" % (number, head))
        self.assertEqual(getattr(found, "kind", None), "approval")

    def test_a_head_the_repository_does_not_hold_gets_no_receipt(self):
        state, number, base, work, _head, _tree = self.bitbucket_world(
            self.roots.tmp / "git")
        unknown = "f" * 40
        state.branches[BRANCH] = unknown
        state.prs[number]["head"] = unknown
        state.commits[unknown] = {"tree": "tree-unknown", "message": "nowhere",
                                  "parents": [platform_double.BASE_SHA]}
        state.runs["run-git"] = {
            "sha": unknown, "status": "completed", "conclusion": "success",
            "started_at": "2026-12-24T10:00:00Z",
            "jobs": [{"name": "suites", "conclusion": "success"}]}
        governor = self.governor(state, number, dialect="bitbucket", base=base,
                                 repo_checkout=str(work))
        report = self.tick(governor)
        self.assertEqual(report.receipts["issued"], [], report.receipts)
        self.assertEqual(self.receipts(), [])
        named = [one for one in report.receipts["named"]
                 if one["code"] == "tree_unread"]
        self.assertTrue(named, report.receipts["named"])
        self.assertIn("fetch", named[0]["detail"], named[0])
        self.assertFalse(self.bar_pr(report)["approved"])


class AtGreen(Base):
    """Point 8: the land condition asks the one landed record, not a second tree.

    The AT receipts are written at the **landed tree** the base's record keeps
    (`gov/at_receipts.py`), and `hold_eval.facts` answers `at_green` from that
    same record. `gov/land_facts.py` used to read the hold's PR head tree from
    the host instead, so on a host without tree ids an `at_green` hold could
    never end. It now asks the record; this class drives it on the Bitbucket
    double with a real checkout, and the twin where no receipt stands at the
    landed tree.
    """

    AT = "AT-receipt-1"
    BASE = "integration/x"

    def world(self):
        state, number = green_platform(branch=BRANCH, base=self.BASE)
        work, head, tree = git_repo(self.roots.tmp / "git")
        base = git_run("rev-parse", "HEAD", where=work)
        base_tree = git_run("rev-parse", "HEAD^{tree}", where=work)
        state.branches[BRANCH] = head
        state.prs[number]["head"] = head
        state.commits[head] = {"tree": tree, "message": "the change",
                               "parents": [base]}
        governor = self.governor(state, number, dialect="bitbucket",
                                 base=self.BASE, repo_checkout=str(work))
        return governor, host_for(state, "bitbucket"), work, base, base_tree

    def landed(self, governor, tree, head="a" * 40):
        import at_receipts
        ledger = governor.store()
        return at_receipts.record_landed(
            ledger, ledger.connection(), platform_double.REPO, self.BASE,
            head=head, tree=tree, digest="d-base", verdict="passed",
            complete=True, run="run-base", at=NOW)

    def receipt(self, governor, tree):
        import at_receipts
        store = receipt_store.ReceiptStore(governor.store())
        return at_receipts.write_one(
            store, governor.store().connection(), at_id=self.AT, ticket=TICKET,
            tree=tree, head="a" * 40, status="passed", run_id="run-base",
            artifact="a" * 64, at=NOW)

    def hold(self, governor):
        return governor.register().place_hold(
            TICKET, "wait for the acceptance item", "github:comment:1",
            (ifc.HoldPredicate("at_green", at_id=self.AT),))

    def test_the_landed_record_is_the_fact_on_a_no_tree_host(self):
        import land_facts
        governor, host, work, base, base_tree = self.world()
        # the host cannot state a tree; git's object proves it
        gov_kit.refused(self, host.tree_of, ifc.NOT_IMPLEMENTED, base)
        answer = receipts_module.tree_of(host, base, str(work))
        self.assertEqual((answer.tree, answer.source), (base_tree, "git object"))
        self.landed(governor, answer.tree, head=base)
        self.hold(governor)
        self.assertEqual(self.receipt(governor, answer.tree)[0], "issued")
        facts, unreadable = land_facts.read(governor, TICKET)
        self.assertTrue(facts.get("at_green", {}).get(self.AT),
                        (facts, unreadable))
        self.assertEqual([one for one in unreadable
                          if one.get("fact") == "at_green"], [])
        # the same record the tick's own hold reading uses
        import hold_eval
        held, _ = hold_eval.facts(governor, hold_eval.active(governor.register()))
        self.assertEqual(held.get("at_green"), {self.AT: True})

    def test_no_receipt_at_the_landed_tree_is_false_and_named(self):
        import land_facts
        governor, host, work, base, base_tree = self.world()
        answer = receipts_module.tree_of(host, base, str(work))
        self.landed(governor, answer.tree, head=base)
        self.hold(governor)
        facts, unreadable = land_facts.read(governor, TICKET)
        self.assertIs(facts["at_green"][self.AT], False)
        entries = [one for one in unreadable if one.get("fact") == "at_green"]
        self.assertEqual(len(entries), 1, unreadable)
        self.assertFalse(entries[0]["unreadable"], entries[0])
        self.assertEqual(entries[0]["tree"], base_tree, entries[0])

    def test_no_landed_record_is_unreadable_and_names_why(self):
        import land_facts
        governor, host, work, base, base_tree = self.world()
        self.hold(governor)
        facts, unreadable = land_facts.read(governor, TICKET)
        self.assertNotIn("at_green", facts)
        entries = [one for one in unreadable if one.get("fact") == "at_green"]
        self.assertEqual(len(entries), 1, unreadable)
        self.assertTrue(entries[0]["unreadable"], entries[0])
        self.assertEqual(entries[0]["code"], ifc.ADAPTER_UNKNOWN, entries[0])
