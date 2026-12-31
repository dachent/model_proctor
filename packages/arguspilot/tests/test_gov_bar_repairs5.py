#!/usr/bin/env python3
"""The review's round five on the bar: S-1..S-5 and the verdict's grant.

Every node runs the shipped tick (`tick.Governor(...).run_tick()`) with the
**real** `GitHubHost` / `BitbucketHost` over `platform_double` (the platform the
mission's bar world uses), the real `OutboundGate`, the real `RemoteWriter` and
the real `AuthorityRegister`:

  * S-1: an act that was approved is carried by the grant it was spent on; a
    second grant of the scope waits for a NEW act, and only when the first has
    run out;
  * S-2: the base check has no way around -- no declared bases refuse the write,
    an empty base carries nothing;
  * S-3: what we approved is known from our own remote-writes rows, and an
    approval of an older head is withdrawn when the head moves;
  * S-4, S-5: the findings list has its own occasion (a list that returns to an
    earlier text is a new object) and only the newest of ours counts on the
    host;
  * the verdict's grant: the grant the verdict names is the one that is spent.

The two hosts are the two concrete classes of each node's mixin; the bed is
`gov_kit.GovCase`'s shipped start-up with the platform double's state behind the
real host.

Run: python -m unittest discover -s packages/arguspilot/tests -p "test_gov_bar_repairs5.py" -v
"""
import json
import sys
import types
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

_HERE = Path(__file__).resolve().parent
if str(_HERE) not in sys.path:
    sys.path.insert(0, str(_HERE))

import gov_kit  # noqa: E402
from gov_kit import GovCase  # noqa: E402

import adapter_doubles  # noqa: E402
import approval  # noqa: E402
import bar_evaluator as evaluator  # noqa: E402
import evidence  # noqa: E402
import hosts  # noqa: E402
import interfaces as ifc  # noqa: E402
import platform_double  # noqa: E402
import refusal  # noqa: E402

BASE_REF = platform_double.BASE_BRANCH
HEAD = platform_double.HEAD_SHA
MOVE = "c" * 40
TICKET = adapter_doubles.TICKET
REPO = gov_kit.TARGET["repo"]
TREE = "tree-head"
MOVED_TREE = "tree-moved"
BRANCH = "step/s7a/lane-a"
FINDINGS = approval.FINDINGS_CHECK
GITHUB_ACCOUNT = "gh-app:%s" % platform_double.APP
ACCOUNTS = {"github": GITHUB_ACCOUNT, "bitbucket": "acc-gov"}


def _stamp(seconds=0):
    moment = datetime.now(timezone.utc) + timedelta(seconds=seconds)
    return moment.strftime("%Y-%m-%dT%H:%M:%S")


def plus(stamp, seconds):
    text = stamp[:-1] if stamp.endswith("Z") else stamp
    moment = datetime.strptime(text, "%Y-%m-%dT%H:%M:%S").replace(
        tzinfo=timezone.utc) + timedelta(seconds=seconds)
    return moment.strftime("%Y-%m-%dT%H:%M:%S")


class Blind:
    """The real writer with its own rows unreadable: the read that cannot answer."""

    def __init__(self, inner):
        self.inner = inner

    def __getattr__(self, name):
        return getattr(self.inner, name)

    def intents(self, *args, **kwargs):
        raise ifc.InterfaceRefused("RemoteWriter", "intents",
                                   ifc.ADAPTER_UNKNOWN, "the store is down")


class Lost:
    """A transport that lets one findings write land, then loses the reply."""

    def __init__(self, inner, path):
        self.inner = inner
        self.path = path
        self.armed = True

    def __call__(self, method, url, headers, payload):
        answer = self.inner(method, url, headers, payload)
        if self.armed and method == "POST" and self.path in url:
            self.armed = False
            raise ifc.InterfaceRefused("CodeHost", "post_check",
                                       ifc.ADAPTER_UNKNOWN,
                                       "the reply was lost after the write")
        return answer


class Bed(GovCase):
    """One governor root, one platform double, the bar over the real host."""

    DIALECT = "github"

    def setUp(self):
        super().setUp()
        self.T0 = _stamp(0)
        self.state = self.seed_platform()
        self.project_path = self.write_project()
        self.number = self.open_pr()
        self.host = self.real_host()
        self.governor_ = self.shipped_governor()
        self.record_ruling()
        self.issue_receipt()

    # -- the platform ------------------------------------------------------
    def seed_platform(self):
        """The mission's bar world: one PR at a green head, a T3 path in it.

        The required-job inventory is the mission's own seed (the manifest, the
        prepush and the workflow at the base and the head), and the head commit
        names the tier and the ticket its texts carry.
        """
        state = platform_double.platform()
        state.runs.pop(platform_double.RUN_TWO, None)
        state.branches[BRANCH] = HEAD
        state.trees[TREE]["tests/test_carry.py"] = "blob-carry"
        state.blobs["blob-carry"] = b"# a carry test\n"
        state.blobs["blob-manifest"] = (
            b'{"schema": "bvh.ab.manifest/1", "workflows": ["suites"]}')
        state.blobs["blob-prepush"] = (
            b'{"schema": "bvh.prepush/1", "python": "3.10", '
            b'"workflows": {"suites": [".github/workflows/suites.yml"]}, '
            b'"jobs": []}')
        state.blobs["blob-workflow"] = (
            b"name: suites\njobs:\n  suites:\n    runs-on: fixture\n")
        inventory = {"docs/ab/manifest.json": "blob-manifest",
                     ".bvh/prepush.json": "blob-prepush",
                     ".github/workflows/suites.yml": "blob-workflow"}
        state.trees["tree-base"].update(inventory)
        state.trees[TREE].update(inventory)
        state.commits[HEAD] = dict(
            state.commits[HEAD],
            message="a change\nTier: T3\nData: repo_code\nUndo: <=2\n\n"
                    + TICKET)
        state.trees[MOVED_TREE] = dict(state.trees[TREE])
        return state

    def move_head(self):
        """An ordinary push: the branch and the request stand on a new commit."""
        state = self.state
        state.commits[MOVE] = {"tree": MOVED_TREE,
                               "message": state.commits[HEAD]["message"],
                               "parents": [HEAD]}
        state.branches[BRANCH] = MOVE
        state.prs[self.number] = dict(state.prs[self.number], head=MOVE)
        state.runs["run-moved"] = {
            "sha": MOVE, "status": "completed", "conclusion": "success",
            "started_at": plus(self.T0, -60) + "Z",
            "jobs": [{"name": "suites", "conclusion": "success"}]}
        state.blobs["blob-moved"] = b"the change, again\n"
        return MOVE

    def revert_head(self):
        self.state.branches[BRANCH] = HEAD
        self.state.prs[self.number] = dict(self.state.prs[self.number],
                                           head=HEAD)

    def write_project(self):
        import project_config
        body = json.loads(json.dumps(gov_kit.PROJECT))
        body["selection"] = {"keys": [TICKET]}
        path = self.roots.tmp / "project-repairs.json"
        path.write_text(json.dumps(body), encoding="utf-8", newline="\n")
        project_config.load(str(path))
        return path

    def open_pr(self, base=BASE_REF):
        return self.state.add_pr(BRANCH, base, "a change " + TICKET,
                                 "a change\nTier: T3\n\n" + TICKET)

    def real_host(self):
        if self.DIALECT == "github":
            return hosts.GitHubHost(platform_double.github(self.state),
                                    platform_double.REPO,
                                    principal=platform_double.APP)
        return platform_double.bitbucket_treeful(
            self.state, principal=ACCOUNTS["bitbucket"])

    # -- the shipped start-up ---------------------------------------------
    def bar_block(self):
        account = self.account()
        return {"bases": [BASE_REF, "main"], "refs": [BASE_REF],
                "accounts": {"agent": ["agent-bot"], "owner": ["owner-acct"],
                             "governor": [account]},
                "account": account, "settle": 30,
                "project": str(self.project_path)}

    def account(self):
        return ACCOUNTS[self.DIALECT]

    def shipped_governor(self):
        import adapters as adapters_module
        import gov
        import tick as tick_module
        gov.register("seats", lambda target, *, models=None, lock=None,
                     observed=None: {
                         "ok": True, "model": (models or ["fake/one"])[0],
                         "state": "passed", "reason": "the kit's stand-in",
                         "lock": "checked" if lock is not None else "none",
                         "observed": bool(observed)})
        body = self.roots.config(bar=self.bar_block())
        built = adapters_module.build("fake", leases=None, config=body)
        family = adapters_module.Adapters("fake", built.tracker, self.host,
                                          built.session_host)
        governor = tick_module.Governor(body, adapters=family, at=self.T0 + "Z")
        self.addCleanup(governor.close)
        self._settings_present(governor._raw_tracker, body.get("project"),
                               governor._raw_code_host)
        self.seed_plans(governor, body)
        return governor

    def record_ruling(self):
        register = self.governor_.register()
        register.record_ruling(ifc.Ruling(
            ruling_id="R-scope-repairs", kind="scope",
            text="SCOPE: src.py\n", text_hash="",
            source_id="github:comment:901", author_kind="owner",
            verbatim=True))

    def issue_receipt(self):
        import ledger as ledger_module
        import receipt_store
        import receipts as receipts_module
        store = receipt_store.ReceiptStore(ledger_module.Ledger(conn=self.conn))
        return store.issue(ifc.Receipt(
            receipt_id="R-repairs-1", ticket_key=TICKET,
            acceptance_item=receipts_module.ITEM,
            assignment_id="A-repairs-1", provider_kind="code_host_run",
            provider_id="run-1", origin="code_host_run",
            input_hash="in" * 8, artifact_hash="art" * 8,
            tree_hash=TREE, observed_tree_hash=TREE,
            terminal_status="passed", verified_tree=TREE,
            issued_by="governor", issued_at=self.T0 + "Z"))

    # -- asks the nodes make ----------------------------------------------
    def grant(self, grant_id, *, expires=None, source="github:comment:1",
              number=None):
        register = self.governor_.register()
        scope = "merge:%s#%d@%s" % (REPO, number or self.number, HEAD)
        register.record_grant(ifc.Grant(
            grant_id=grant_id, scope=scope, state="pending",
            source_id=source, source_kind="owner_comment",
            expires_at=expires or plus(self.T0, 3600)))
        register.activate_grant(grant_id, at=self.T0)
        return register.grant(grant_id)

    def grant_row(self, grant_id):
        return self.governor_.register().grant(grant_id)

    def tick(self, at=None):
        self.governor_._clock.set((at or self.T0) + "Z")
        report = self.governor_.run_tick()
        self.assertEqual((report.bar or {}).get("refused"), None, report.bar)
        return report

    def entry(self, report, number=None):
        prs = (report.bar or {}).get("prs") or []
        self.assertTrue(prs, "the bar listed no PR: %r" % (report.bar,))
        found = dict((one["number"], one) for one in prs)
        return found[number or self.number]

    def attempt(self, governor, number, grant_id, *, bases=None):
        read = evidence.read(governor.code_host, number)
        named = {"grant_id": grant_id, "excepted": ["scope_outside"]}
        verdict = types.SimpleNamespace(approved=True, grant=named, codes=[],
                                        necessity="unknown", override=())
        return approval.approve_one(
            governor.code_host, read, verdict, writer=governor.writer(),
            settle=30, grant_register=governor.register(),
            repository=REPO, bases=bases)

    def approvals(self, head=HEAD):
        return [str(getattr(one[0], "id", one[0])) for one in
                self.host.approvals_at(self.number, head) or ()]

    # -- the findings store and the platform's own objects ----------------
    def closure(self):
        import closure_store
        import ledger as ledger_module
        return closure_store.ClosureStore(
            ledger_module.Ledger(conn=self.conn))

    def record_finding(self, finding_id, summary):
        self.closure().record_finding(self.conn, finding_id, TICKET,
                                      "council", summary)

    def close_finding(self, finding_id, revision=1):
        self.closure().close_finding(self.conn, finding_id, "the-lead",
                                     "the owner closed it", revision)

    def findings_texts(self):
        """Every findings list the platform states at the head, oldest first."""
        if self.DIALECT == "github":
            return [str(((one.get("output") or {}).get("summary")) or "")
                    for one in self.state.checks.get(HEAD, ())
                    if one.get("name") == FINDINGS]
        rows = [str(one.get("description") or "")
                for one in self.state.statuses.get(HEAD, ())
                if one.get("key") == FINDINGS]
        comments = [str(((one.get("content") or {}).get("raw")) or "")
                    for one in self.state.commit_comments.get(HEAD, ())]
        return comments + rows

    def findings_lists(self):
        """The lists themselves (a long list's comment and its pointer are one)."""
        if self.DIALECT == "github":
            return self.findings_texts()
        comments = [one for one in self.state.commit_comments.get(HEAD, ())]
        statuses = [one for one in self.state.statuses.get(HEAD, ())
                    if one.get("key") == FINDINGS
                    and not str(one.get("description") or "").startswith(
                        hosts.BitbucketHost.LIST_IN_COMMENT)]
        return ([str(((one.get("content") or {}).get("raw")) or "")
                 for one in comments]
                + [str(one.get("description") or "") for one in statuses])

    def findings_statuses(self):
        if self.DIALECT == "github":
            return []
        return [one for one in self.state.statuses.get(HEAD, ())
                if one.get("key") == FINDINGS]


class S1(object):
    """S-1: the act keeps the grant it was spent on; the second grant waits."""

    def test_s1_the_approved_act_keeps_its_grant_and_the_second_waits(self):
        self.grant("G-orig", expires=plus(self.T0, 600))
        first = self.entry(self.tick())
        self.assertTrue(first["approved"], first)
        self.assertEqual(first["attempt"]["state"], "approved", first)
        self.assertEqual(first["grant"]["grant_id"], "G-orig", first)
        self.assertEqual(self.grant_row("G-orig").action_id,
                         "bvh:bar-approve:%d:%s:1" % (self.number, HEAD))
        # the owner's later comment extends the exception on the same scope
        self.grant("G-ext", expires=plus(self.T0, 7200),
                   source="github:comment:2")
        second = self.entry(self.tick())
        self.assertTrue(second["approved"], second)
        self.assertEqual(second["attempt"]["state"], "already", second)
        self.assertEqual(second["grant"]["grant_id"], "G-orig",
                         "the live grant was preferred over the spent one")
        self.assertIsNone(self.grant_row("G-ext").consumed_at,
                          "the second grant was spent on the old act")
        self.assertEqual(self.grant_row("G-orig").action_id,
                         "bvh:bar-approve:%d:%s:1" % (self.number, HEAD))
        self.assertEqual(second["stale_revoked"], [], second)
        # the first grant has run out: its act is not carried, and it ends
        third = self.entry(self.tick(plus(self.T0, 1200)))
        self.assertFalse(third["approved"], third)
        self.assertNotIn("grant", third, third)
        self.assertEqual([one["state"] for one in third["stale_revoked"]],
                         ["revoked"], third)
        self.assertEqual(self.approvals(), [])
        # a new act -- the approval after its withdrawal -- spends the second
        fourth = self.entry(self.tick(plus(self.T0, 1200)))
        self.assertTrue(fourth["approved"], fourth)
        self.assertEqual(fourth["attempt"]["state"], "approved", fourth)
        self.assertEqual(fourth["grant"]["grant_id"], "G-ext", fourth)
        spent = self.grant_row("G-ext")
        self.assertEqual(spent.action_id,
                         "bvh:bar-approve:%d:%s:2" % (self.number, HEAD))
        fifth = self.entry(self.tick(plus(self.T0, 1200)))
        self.assertEqual(fifth["attempt"]["state"], "already", fifth)
        self.assertEqual(fifth["stale_revoked"], [], fifth)


class S2(object):
    """S-2: no declared bases refuse the write; an empty base carries nothing."""

    def test_s2_the_write_refuses_without_declared_bases(self):
        main = self.open_pr(base="main")
        self.grant("G-main", number=main)
        report = self.tick()
        entry = self.entry(report, main)
        self.assertFalse(entry["approved"], entry)
        self.assertNotIn("grant", entry, entry)
        self.assertIsNone(self.grant_row("G-main").consumed_at,
                          "a pull request into main spent its grant")
        self.assertEqual(self.approvals(), [])
        named = self.attempt(self.governor_, main, "G-main")
        self.assertEqual(named.state, "refused", named)
        self.assertIn("bases_unread", named.codes, named)
        self.assertFalse(named.wrote, named)
        self.assertIsNone(self.grant_row("G-main").consumed_at)
        self.assertEqual(self.approvals(), [])
        # the same write with its project's bases still sends nothing here: main
        declared = self.attempt(self.governor_, main, "G-main",
                                bases=[BASE_REF])
        self.assertEqual(declared.state, "refused", declared)
        self.assertIsNone(self.grant_row("G-main").consumed_at)

    def test_s2_an_empty_base_carries_nothing(self):
        self.grant("G-empty", number=self.number)
        read = types.SimpleNamespace(pr=types.SimpleNamespace(
            number=self.number, head_sha=HEAD, base_ref=""))
        reasons = [refusal.make("paths_unruled", "tests/test_carry.py",
                                "a T3 path no owner's ruling names")]
        answer = evaluator.grant_exception(
            read, {"grant_register": self.governor_.register(),
                   "repository": REPO}, reasons)
        self.assertIsNone(answer, "an empty base carried %r" % (answer,))


class S3(object):
    """S-3: what we approved is our own rows; an older head is withdrawn."""

    def test_s3_the_older_heads_approval_is_withdrawn_and_the_revert_holds(self):
        self.grant("G-move", expires=plus(self.T0, 7200))
        first = self.entry(self.tick())
        self.assertTrue(first["approved"], first)
        self.assertEqual(self.approvals(HEAD), [self.account()])
        self.move_head()
        second = self.entry(self.tick())
        self.assertFalse(second["approved"], second)
        self.assertEqual([one["state"] for one in second["stale_revoked"]],
                         ["revoked"], second)
        self.assertEqual(self.approvals(HEAD), [],
                         "the approval of the older head still stands")
        self.assertEqual(self.grant_row("G-move").action_id,
                         "bvh:bar-approve:%d:%s:1" % (self.number, HEAD))
        # the revert: the old act is spent, and its approval was withdrawn
        self.revert_head()
        third = self.entry(self.tick())
        self.assertFalse(third["approved"], third)
        self.assertEqual(third["stale_revoked"], [], third)
        self.assertEqual(self.approvals(HEAD), [],
                         "the withdrawn approval came back on the old grant")
        # and the bar wrote no second approval of this head
        written = [one for one in self.governor_.writer().intents("CONFIRMED")
                   if str(getattr(one, "key", "")).startswith(
                       "bvh:bar-approve:%d:%s" % (self.number, HEAD))
                   or str(getattr(one, "key", "")).startswith(
                       "bvh:bar-approve-revoke:%d:%s" % (self.number, HEAD))]
        self.assertEqual(len(written), 2,
                         "one approval and one withdrawal, nothing else")

    def test_s3_an_unreadable_intent_store_is_held_and_named(self):
        self.grant("G-blind", expires=plus(self.T0, 7200))
        first = self.entry(self.tick())
        self.assertTrue(first["approved"], first)
        self.move_head()
        self.governor_._writer = Blind(self.governor_.writer())
        second = self.entry(self.tick())
        self.assertFalse(second["approved"], second)
        named = second.get("stale_unread") or {}
        self.assertEqual(named.get("state"), "unread", second)
        self.assertEqual(named.get("code"), ifc.ADAPTER_UNKNOWN, second)
        self.assertEqual(second["stale_revoked"], [], second)
        self.assertEqual(self.approvals(HEAD), [self.account()],
                         "an unreadable store withdrew the approval")


class Note(object):
    """The verdict names one grant: that grant is the one that is spent."""

    def grants_for_the_note(self):
        self.grant("G-revoked", source="github:comment:31")
        register = self.governor_.register()
        register.revoke_grant("G-revoked", "the owner took it back",
                              "github:comment:32")
        self.grant("G-live-other", source="github:comment:33")

    def test_the_grant_named_by_the_verdict_is_the_one_spent(self):
        self.grants_for_the_note()
        refused = self.attempt(self.governor_, self.number, "G-revoked",
                               bases=[BASE_REF])
        self.assertEqual(refused.state, "refused", refused)
        self.assertFalse(refused.wrote, refused)
        self.assertIsNone(self.grant_row("G-live-other").consumed_at,
                          "another grant was spent for the named one")
        self.assertEqual(self.approvals(), [])
        sent = self.attempt(self.governor_, self.number, "G-live-other",
                            bases=[BASE_REF])
        self.assertEqual(sent.state, "approved", sent)
        self.assertIsNotNone(self.grant_row("G-live-other").consumed_at)
        self.assertEqual(self.approvals(HEAD), [self.account()])


class S4(object):
    """S-4/S-5: the list's own occasion, and only the newest of ours counts."""

    def test_s4_a_long_list_survives_becoming_empty_once(self):
        self.record_finding("F-LONG", "A" * 260)
        first = self.entry(self.tick())
        self.assertEqual(first["findings"]["state"], "posted", first)
        self.assertEqual(first["findings"]["listed"], 1, first)
        self.assertEqual(len(self.findings_lists()), 1, self.findings_lists())
        self.close_finding("F-LONG")
        second = self.entry(self.tick())
        self.assertEqual(second["findings"]["state"], "posted", second)
        self.assertEqual(second["findings"]["listed"], 0, second)
        self.assertEqual(len(self.findings_lists()), 2, self.findings_lists())
        third = self.entry(self.tick())
        self.assertEqual(third["findings"]["state"], "already", third)
        self.assertEqual(len(self.findings_lists()), 2,
                         "the empty list was posted twice")

    def test_s5_a_list_back_to_an_earlier_set_posts_and_the_newest_counts(self):
        self.record_finding("F-S5-1", "first issue")
        first = self.entry(self.tick())
        self.assertEqual(first["findings"]["state"], "posted", first)
        self.record_finding("F-S5-2", "second issue")
        second = self.entry(self.tick())
        self.assertEqual(second["findings"]["state"], "posted", second)
        self.assertEqual(second["findings"]["listed"], 2, second)
        self.assertEqual(len(self.findings_lists()), 2, self.findings_lists())
        self.close_finding("F-S5-2")
        third = self.entry(self.tick())
        self.assertEqual(third["findings"]["state"], "posted", third)
        self.assertEqual(third["findings"]["listed"], 1, third)
        self.assertEqual(len(self.findings_lists()), 3, self.findings_lists())
        latest = self.findings_texts()[-1]
        self.assertIn("F-S5-1", latest)
        self.assertNotIn("F-S5-2", latest,
                         "the newest list still shows the closed finding")
        fourth = self.entry(self.tick())
        self.assertEqual(fourth["findings"]["state"], "already", fourth)
        self.assertEqual(len(self.findings_lists()), 3,
                         "the list back to an earlier set was posted twice")


class LostReply(object):
    """A findings write whose reply was lost is settled once, without a second."""

    def test_a_lost_reply_is_settled_once(self):
        if self.DIALECT != "github":
            self.skipTest("the two-part Bitbucket object is settled by its own "
                          "comment; the single check run is this node")
        lost = Lost(platform_double.github(self.state), "/check-runs")
        self.host.transport = lost
        self.record_finding("F-LOST", "a finding whose reply was lost")
        first = self.entry(self.tick())
        self.assertIn(first["findings"]["state"],
                      ("posted", "unknown"), first)
        self.assertEqual(len(self.findings_texts()), 1,
                         "the write that lost its reply did not land once")
        second = self.entry(self.tick())
        self.assertIn(second["findings"]["state"], ("posted", "already"),
                      second)
        self.assertEqual(len(self.findings_texts()), 1,
                         "the settled write was sent a second time")
        third = self.entry(self.tick())
        self.assertEqual(third["findings"]["state"], "already", third)
        self.assertEqual(len(self.findings_texts()), 1)


class S1G(S1, Bed):
    DIALECT = "github"


class S1B(S1, Bed):
    DIALECT = "bitbucket"


class S2G(S2, Bed):
    DIALECT = "github"


class S2B(S2, Bed):
    DIALECT = "bitbucket"


class S3G(S3, Bed):
    DIALECT = "github"


class S3B(S3, Bed):
    DIALECT = "bitbucket"


class NoteG(Note, Bed):
    DIALECT = "github"


class NoteB(Note, Bed):
    DIALECT = "bitbucket"


class S4G(S4, LostReply, Bed):
    DIALECT = "github"


class S4B(S4, Bed):
    DIALECT = "bitbucket"


if __name__ == "__main__":
    unittest.main()
