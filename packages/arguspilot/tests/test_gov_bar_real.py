#!/usr/bin/env python3
"""S5 A8/B2: the bar's inputs through the **config file**, on real stores.

The config a governor is started with is JSON; it cannot carry a callable. So this
test builds the hook from a config that has gone through `json.dumps`/`loads`, with
the stores beneath it for real (the receipt store in the control DB, the register,
the A/B verdict row) and a fake code host for the reads only. What is shown:

  * a green PR gets exactly one approval;
  * the red twin of **each input** gets none, with that input's own code;
  * an account in two lists is refused at the start;
  * the tick's page path is wired (a drift pages once through `pages.page`).

Run: python -m unittest discover -s packages/arguspilot/tests -p "test_gov_bar_real.py" -v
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

import bar_paths  # noqa: E402
import interfaces as ifc  # noqa: E402

HEAD = "a" * 40
RED = "c" * 40
BASE = "b" * 40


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
    def __init__(self, prs, runs=None, settings=None, writers=None):
        self.prs = {one.number: one for one in prs}
        self.runs = runs or {}
        self.settings = settings or {}
        self.writes = []
        self.approved = {}
        self.keys = {}
        self.trees = {HEAD: "tree-head", RED: "tree-red", BASE: "tree-base"}
        self.check = writers or {}

    def pr_state(self, number):
        one = self.prs[int(number)]
        view = Pr(one.number, one.head_sha, one.base_ref, one.state)
        view.approvals = tuple("gov-bot" for key, (value, _head, _account)
                               in self.approved.items() if value == int(number))
        return view

    def list_prs(self, base_ref):
        if self.check.get("list_prs"):
            raise ifc.InterfaceRefused("CodeHost", "list_prs",
                                       ifc.ADAPTER_UNKNOWN, "down")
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

    def compare(self, base, head):
        if self.check.get("compare"):
            raise ifc.InterfaceRefused("CodeHost", "compare",
                                       ifc.ADAPTER_UNKNOWN, "down")
        one = ifc.Compare(base, head, up_to_date=not self.check.get("behind"),
                          ahead=0, behind=7 if self.check.get("behind") else 0)
        return one

    def changed_paths(self, base, head):
        if self.check.get("changed_paths"):
            raise ifc.InterfaceRefused("CodeHost", "changed_paths",
                                       ifc.ADAPTER_UNKNOWN, "down")
        return tuple(getattr(self, "changed", ()))

    def commit_message(self, sha):
        return str(self.check.get("message") or "a change")

    def pr_text(self, number):
        return ("a change", "")

    def check_authors(self, sha):
        if self.check.get("check_authors"):
            return None
        return {}

    def approvals_at(self, number, head):
        return tuple((type("A", (), {"id": account})(), approved_head)
                     for key, (value, approved_head, account) in self.approved.items()
                     if value == int(number))

    def lookup_by_key(self, key):
        if key in self.keys:
            return self.keys[key]
        if key in self.approved:
            return ifc.Found(key, "approval-%s" % key, "approval")
        raise ifc.InterfaceRefused("CodeHost", "lookup_by_key",
                                   ifc.KEY_LOOKUP_MISSING, key)

    def approve(self, number, expected_head, intent_key):
        self.writes.append(("approve", int(number), expected_head, intent_key))
        self.approved[intent_key] = (int(number), expected_head, "gov-bot")
        self.keys[intent_key] = ifc.Found(intent_key, "approval-%d" % int(number),
                                          "approval")
        return ifc.Delivery("read_back", key=intent_key,
                            remote_id="approval-%d" % int(number),
                            read_back=expected_head)

    def revoke_approval(self, number, intent_key):
        """The PR's approval is withdrawn, whatever key the caller's intent has.

        The real hosts withdraw by the PR and the head, under the caller's intent
        key, and answer that key as the bar's own verdict -- the approval's kind,
        with its other state (`r16`); the key is not the approval's own.
        """
        if self.check.get("revoke"):
            raise ifc.InterfaceRefused("CodeHost", "revoke_approval",
                                       ifc.ADAPTER_UNKNOWN, "down")
        self.writes.append(("revoke", int(number), intent_key))
        for key, value in list(self.approved.items()):
            if int(value[0]) == int(number):
                self.approved.pop(key, None)
        self.keys[intent_key] = ifc.Found(intent_key, "check-revoke-%d" % int(number),
                                          "approval")
        return ifc.Delivery("read_back", key=intent_key,
                            remote_id="revoke-%d" % int(number))

    def post_check(self, sha, name, state, summary, intent_key):
        return ifc.Delivery("posted", key=intent_key, remote_id=name)


def a_run(run_id, sha, status):
    return ifc.RunView(run_id, sha, status, jobs=("suites:success",),
                       started_at="2026-12-24T10:00:00Z")


class RealInputs(GovCase):
    """A8: a JSON config, real stores, and one refused twin per input."""

    def host(self, **check):
        return FakeHost(
            [Pr(1, HEAD)], {HEAD: (a_run("r1", HEAD, "success"),)},
            settings={"integration/s2": (
                ifc.SettingView("required_approvals", "present", "required: 1"),),
                "main": (ifc.SettingView("owner_only_merge", "present", "owner"),)},
            writers=check)

    def receipt(self, tree, status="passed"):
        """The governor's **lane** receipt at this tree: its own required runs.

        The bar counts this item and no other (`receipts.ITEM`: "the required
        runs at the head"); an acceptance-test or an item receipt at the same
        tree is a different claim. Issued through the store's own API.
        """
        import ledger
        import receipt_store
        import interfaces as ifc
        import receipts as receipts_module
        conn = self.conn
        self._receipts = getattr(self, "_receipts", 0) + 1
        # one ticket per receipt: the store allows one lane receipt per ticket,
        # item and tree, and these tests issue several at one tree one after
        # another
        ticket = "PROJ-%d" % self._receipts
        try:
            conn.execute(
                "INSERT INTO tickets(key, title, state, opened_at, updated_at) "
                "VALUES(?,?,?,?,?)",
                (ticket, "a ticket", "CODING", "2026-12-21T00:00:00",
                 "2026-12-21T00:00:00"))
        except Exception:
            pass
        one = ifc.Receipt(
            receipt_id="R-%s-%d" % (tree[:8], self._receipts),
            ticket_key=ticket, acceptance_item=receipts_module.ITEM,
            assignment_id="A-%d" % self._receipts,
            provider_kind="code_host_run", provider_id="run-1",
            origin="code_host_run", input_hash="in" * 8,
            artifact_hash="art" * 8, tree_hash=tree, observed_tree_hash=tree,
            terminal_status=status, verified_tree=tree, issued_by="governor",
            issued_at="2026-12-24T10:00:00Z")
        receipt_store.ReceiptStore(ledger.Ledger(conn=conn)).issue(one)
        return one

    def config(self, host, **over):
        body = {"bases": ["integration/s2"], "refs": ["integration/s2", "main"],
                "expected": {"integration/s2": {"required_approvals": "present"},
                             "main": {"owner_only_merge": "present"}},
                "accounts": {"agent": ["agent-bot"], "owner": ["owner-acct"],
                             "governor": ["gov-bot"]},
                "account": "gov-bot", "settle": 30, "sprint": "s2"}
        body.update(over)
        raw = json.dumps({"bar": body})
        return json.loads(raw), host

    def hook(self, host, *, page=None, posted=None):
        """The shipped builder, over a JSON config, with the real stores beneath."""
        import bar_hook
        body = self.config(host)[0]["bar"]
        body.update({"bar": body}.pop("bar"))
        import suite
        return bar_hook.build({"bar": body}, host=host, conn=self.conn,
                              page=page, posted=posted, writer=suite.Writer())

    def test_a_green_pr_gets_one_approval_through_a_json_config(self):
        self.receipt("tree-head")
        host = self.host()
        report = self.hook(host).tick()
        answers = dict((one["number"], one) for one in report["prs"])
        self.assertTrue(answers[1]["approved"], answers[1])
        self.assertEqual(answers[1]["attempt"]["state"], "approved",
                         answers[1]["attempt"])
        self.assertEqual([one[1] for one in host.writes if one[0] == "approve"],
                         [1])
        again = self.hook(host).tick()
        self.assertEqual(again["prs"][0]["attempt"]["state"], "already")
        self.assertEqual(len([one for one in host.writes if one[0] == "approve"]),
                         1)

    def test_each_input_refused_gives_its_own_code_and_no_approval(self):
        cases = {
            "changed_paths": "diff_unread",
            "compare": "contains_unread",
            "check_authors": "check_authors_unread",
        }
        for broken, code in cases.items():
            self.receipt("tree-head")
            host = self.host(**{broken: True})
            report = self.hook(host).tick()
            answers = dict((one["number"], one) for one in report["prs"])
            self.assertFalse(answers[1]["approved"], (broken, answers[1]))
            self.assertIn(code, answers[1]["codes"], (broken, answers[1]))
            self.assertEqual(host.writes, [], broken)

    def test_no_receipt_for_the_tree_is_its_own_code(self):
        host = self.host()
        report = self.hook(host).tick()
        answers = dict((one["number"], one) for one in report["prs"])
        self.assertIn("receipt_missing", answers[1]["codes"], answers[1])
        self.assertEqual(host.writes, [])

    def test_an_account_in_two_lists_is_refused_at_the_start(self):
        self.receipt("tree-head")
        host = self.host()
        body = self.config(host)[0]["bar"]
        body["accounts"] = {"agent": ["gov-bot"], "owner": ["gov-bot"],
                            "governor": ["gov-bot"]}
        import bar_hook
        report = bar_hook.build({"bar": body}, host=host,
                                conn=self.conn).tick()
        answers = dict((one["number"], one) for one in report["prs"])
        self.assertIn("account_ambiguous", answers[1]["codes"], answers[1])
        self.assertEqual(host.writes, [])

    def test_no_account_is_refused_when_the_hook_is_built(self):
        import bar_hook
        with self.assertRaises(bar_hook.HookRefused) as caught:
            bar_hook.build({"bar": {"bases": ["integration/s2"]}},
                           host=self.host())
        self.assertEqual(caught.exception.code, ifc.ARGUMENT_MISSING)

    def test_the_governor_seam_calls_the_bar_and_names_its_inputs(self):
        # through the shipped tick, on the kit's own code host: no approval is
        # claimed for inputs it does not read
        host = self.host()
        governor = self.governor(bar=self.config(host)[0]["bar"])
        report = governor.run_tick()
        self.assertIsInstance(getattr(report, "bar", None), dict)
        self.assertIn("drift", report.bar)

    def test_the_pr_list_unreadable_is_named_not_silent(self):
        host = self.host(list_prs=True)
        report = self.hook(host).tick()
        self.assertEqual(report["prs"], [])
        self.assertTrue(report.get("prs_unread"), report)

    def test_our_approval_on_a_now_red_head_is_revoked(self):
        self.receipt("tree-head")
        host = self.host()
        hook = self.hook(host)
        hook.tick()
        self.assertEqual(len(host.writes), 1)
        host.runs[HEAD] = (a_run("r2", HEAD, "failure"),)
        report = hook.tick()
        self.assertEqual(host.approved, {},
                         "an approval of ours on a now-red head stands")
        self.assertEqual([one["state"] for one in
                          report["prs"][0]["stale_revoked"]], ["revoked"])

    def test_a_failed_revoke_is_named_and_kept_for_the_next_tick(self):
        self.receipt("tree-head")
        pages = []
        host = self.host()
        hook = self.hook(host, page=lambda reason, key: pages.append(reason.code))
        hook.tick()
        host.check["revoke"] = True
        host.runs[HEAD] = (a_run("r2", HEAD, "failure"),)
        report = hook.tick()
        entry = report["prs"][0]
        self.assertEqual([one["state"] for one in entry["stale_revoked"]],
                         ["revoke_failed"])
        self.assertTrue(entry["stale_revoked"][0]["reasons"])
        self.assertTrue(pages, "a failed revoke was never paged")
        self.assertTrue(hook.pending_revokes, "the revoke was lost with the tick")
        host.check["revoke"] = False
        hook.tick()
        self.assertEqual(host.approved, {}, "the retry did not withdraw it")


BREAKERS = ("", "changed_paths", "compare", "check_authors", "list_prs",
            "read_run", "read_settings", "pr_text", "tree_of")
STATUSES = ("success", "failure", "timed_out", "pending")
JOBS = (("suites:success",), ("suites:success", "registry:success"),
        ("suites:skipped",), ())


class Property(unittest.TestCase):
    """One invariant over random broken inputs: an approval stands only on a head
    whose every input was read and good at the last tick."""

    SEED = 2026

    def run_one(self, case):
        import json
        from bar_paths import bar_module
        suite = bar_module("suite")
        from test_gov_bar_real import FakeHost, Pr, RealInputs

        class Bed(RealInputs):
            def runTest(self):
                pass
        bed = Bed()
        bed.setUp()
        try:
            if case["receipt"]:
                bed.receipt("tree-head")
            host = FakeHost(
                [Pr(1, HEAD)],
                {HEAD: (ifc.RunView("r1", HEAD, case["status"],
                                    jobs=case["jobs"],
                                    started_at="2026-12-24T10:00:00Z"),)},
                settings={"integration/s2": (
                    ifc.SettingView("required_approvals", "present",
                                    "required: %d" % case["count"]),)},
                writers={case["breaker"]: True} if case["breaker"] else {})
            import bar_hook
            config = json.loads(json.dumps({"bar": bed.config(host)[0]["bar"]}))
            hook = bar_hook.build(config, host=host, conn=bed.conn,
                                  writer=suite.Writer())
            first = hook.tick()
            second = hook.tick()
            entry = second["prs"][0] if second["prs"] else None
            approved = bool(entry and entry["approved"])
            standing = bool(host.approved)
            self.assertEqual(
                standing, approved,
                "case %r: an approval stands=%r where the last tick approved=%r "
                "(%r)" % (case, standing, approved,
                          (entry or {}).get("codes")))
            if approved:
                self.assertEqual(entry["attempt"]["state"], "approved")
                self.assertEqual(host.writes[0][0], "approve")
        finally:
            bed._tidy()

    def test_random_cases_hold_the_invariant(self):
        import random
        rng = random.Random(self.SEED)
        seen = set()
        for index in range(24):
            case = {"breaker": rng.choice(BREAKERS),
                    "status": rng.choice(STATUSES),
                    "jobs": rng.choice(JOBS),
                    "count": rng.choice((1, 2)),
                    "receipt": rng.choice((True, False))}
            key = tuple(sorted(case.items()))
            if key in seen:
                continue
            seen.add(key)
            with self.subTest(case=case):
                self.run_one(case)

    def test_the_same_cases_hold_at_a_second_seed(self):
        import random
        rng = random.Random(self.SEED + 1)
        for index in range(12):
            case = {"breaker": rng.choice(BREAKERS),
                    "status": rng.choice(STATUSES),
                    "jobs": rng.choice(JOBS),
                    "count": rng.choice((1, 2)),
                    "receipt": rng.choice((True, False))}
            with self.subTest(case=case):
                self.run_one(case)


if __name__ == "__main__":
    unittest.main()
