#!/usr/bin/env python3
"""AUT-1#2 through the shipped tick: one grant carries one merge, asked once.

The bar's merge exception was green on doubles and dead in the product: the
gated host carries no `.repo`, the real `RemoteWriter` names an act with its
occasion, a spent grant outlived its expiry and a restore, and the approval
write never asked. Every node here drives the shipped tick
(`tick.Governor(...).run_tick()`) on the kit's adapters -- the **real gated code
host** and the **real `RemoteWriter`** -- and the one function
(`bar_evaluator.carrying_grant`) is asked through that run:

  * F-1: a grant on the repository the governor names approves (no `.repo` on
    the gated host);
  * F-2: tick 2 stands, the act key is the writer's own, and a crash between
    the spend and the send is finished on the next tick without a second write;
  * F-3: the same spent grant past its expiry approves nothing and the
    standing approval is withdrawn;
  * F-4: a restore no acceptance settled carries nothing, and a spend the
    restore replaced ends at the acceptance too;
  * F-5: a pull request into `main` takes no exception, in any spelling;
  * F-6: the approval write refuses a grant of another repository, PR or head,
    a revoked or expired one, and one with no expiry -- and sends nothing;
  * F-7: an approval withdrawn when the head moved does not come back through
    the same spent grant, and a replacement grant activates on the same scope.

Run: python -m unittest discover -s packages/arguspilot/tests -p "test_gov_bar_merge_carry.py" -v
"""
import dataclasses
import json
import sys
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

_HERE = Path(__file__).resolve().parent
if str(_HERE) not in sys.path:
    sys.path.insert(0, str(_HERE))

import gov_kit  # noqa: E402
from gov_kit import GovCase  # noqa: E402

import adapter_doubles  # noqa: E402
import interfaces as ifc  # noqa: E402
import test_bar_b as bar_b  # noqa: E402
import test_gov_bar_real as real  # noqa: E402

HEAD = adapter_doubles.HEAD_SHA
BASE_REF = adapter_doubles.BASE_REF
TICKET = adapter_doubles.TICKET
REPO = gov_kit.TARGET["repo"]
ACCOUNT = "gov-bot"
TREE = "tree-" + HEAD[:12]
REAL_FILES = ("docs/ab/manifest.json", ".bvh/prepush.json",
              ".github/workflows/ci.yml", ".github/workflows/pinned-check.yml")
JOBS = ("suites:success", "smoke:success", "pinned:success")


_UNSET = object()


def _stamp(seconds=3600):
    moment = datetime.now(timezone.utc) + timedelta(seconds=seconds)
    return moment.strftime("%Y-%m-%dT%H:%M:%S")


def _plus(stamp, seconds):
    moment = datetime.strptime(stamp, "%Y-%m-%dT%H:%M:%S").replace(
        tzinfo=timezone.utc) + timedelta(seconds=seconds)
    return moment.strftime("%Y-%m-%dT%H:%M:%S")


def _repo_bytes(rel):
    return (gov_kit.REPO / rel).read_bytes()


class Crash:
    """The real writer, killed in its first send: the spend is on, nothing sent."""

    def __init__(self, inner):
        self.inner = inner
        self.crashed = False

    def __getattr__(self, name):
        return getattr(self.inner, name)

    def send(self, *args, **kwargs):
        if not self.crashed and kwargs.get("kind") == "approval":
            self.crashed = True
            raise ifc.InterfaceRefused("RemoteWriter", "send",
                                       ifc.ADAPTER_UNKNOWN,
                                       "the process was killed before the host")
        return self.inner.send(*args, **kwargs)


class Bed(GovCase):
    """One governor root, one open PR, the bar over the kit's real adapters."""

    def setUp(self):
        super().setUp()
        self.approved = {}
        self.project_path = self.write_project()
        self.owner_scope()

    def owner_scope(self, ticket=TICKET, paths="**",
                    source="github:comment:9001"):
        """S4-O25 (J-4): the owner's ruling the head's ticket now needs.

        The bar refuses a head whose ticket the register holds no owner scope
        ruling for (J-4, step/S4-O35); this fixture's store predates that rule
        and its head is judged against the owner's own scope.
        """
        import grant_register
        import ledger as ledger_module
        register = grant_register.AuthorityRegister(
            ledger_module.Ledger(conn=self.conn))
        register.record_ruling(ifc.Ruling(
            ruling_id="R-scope-1", kind="scope",
            text="SCOPE %s: %s" % (ticket, paths), text_hash="",
            source_id=source, author_kind="owner", verbatim=True,
            created_at="2026-12-24T10:00:00"))

    def write_project(self, keys=(TICKET,)):
        import project_config
        body = json.loads(json.dumps(gov_kit.PROJECT))
        body["selection"] = {"keys": list(keys)}
        path = self.roots.tmp / "project-carry.json"
        path.write_text(json.dumps(body), encoding="utf-8", newline="\n")
        project_config.load(str(path))
        return path

    def bar_block(self, **over):
        body = {"bases": [BASE_REF], "refs": [BASE_REF, "main"],
                "accounts": {"agent": ["agent-bot"], "owner": ["owner-acct"],
                             "governor": [ACCOUNT]},
                "account": ACCOUNT, "settle": 30,
                "project": str(self.project_path)}
        body.update(over)
        return body

    def install_readers(self, host, changed):
        """The reads the bar makes beside the frozen interface, on the kit's host."""
        import approval as approval_module
        self.changed = tuple(changed)
        self.approved = {}          # a host of its own holds no approval yet
        host.approvals_seen = self.approved
        original_state = host.pr_state
        original_approve = host.approve
        original_revoke = host.revoke_approval
        original_blob = host.read_blob
        host.checks_posted = []

        def approve(number, expected_head, intent_key):
            out = original_approve(number, expected_head, intent_key)
            self.approved.setdefault(int(number), set()).add(expected_head)
            return out

        def revoke_approval(number, intent_key):
            out = original_revoke(number, intent_key)
            # the host's withdrawal is an object of its own: the writer's look-up
            # on the revoke key settles a lost reply by finding it
            host.keys[intent_key] = ifc.Found(
                intent_key, "revoke-%d" % int(number), "approval")
            bar = approval_module.parse_key(intent_key)
            if bar is not None:
                self.approved.get(int(number), set()).discard(bar.head)
            return out

        def pr_state(number):
            view = original_state(number)
            heads = self.approved.get(int(number), ())
            return dataclasses.replace(view,
                                       approvals=tuple(ACCOUNT for _ in heads))

        def approvals_at(number, head):
            # every head this request carries an approval of ours at (the bar's
            # `_ours` asks with the current head and revokes the others)
            return tuple((type("A", (), {"id": ACCOUNT})(), one)
                         for one in self.approved.get(int(number), ()))

        def read_blob(rev, path):
            rel = str(path).replace("\\", "/")
            if rel in REAL_FILES:
                return _repo_bytes(rel)
            return original_blob(rev, path)

        def compare(base_ref, head_ref):
            return ifc.Compare(base_ref, head_ref, True)

        def post_check(sha, name, state, summary, intent_key):
            # a platform check takes "neutral" as a conclusion; the kit's double
            # lists only success/failure/pending, so the platform's own word is
            # accepted here and the object is kept where the look-up finds it
            if not sha or not name or not intent_key:
                raise ifc.InterfaceRefused("CodeHost", "post_check",
                                           ifc.ARGUMENT_MISSING)
            host.checks_posted.append((sha, name, state, summary, intent_key))
            host.keys[intent_key] = ifc.Found(intent_key,
                                              "check-" + str(name), "check")
            return ifc.Delivery("read_back", key=intent_key,
                                remote_id="check-" + str(name),
                                read_back=summary)

        host.approve = approve
        host.revoke_approval = revoke_approval
        host.post_check = post_check
        host.pr_state = pr_state
        host.approvals_at = approvals_at
        host.read_blob = read_blob
        host.compare = compare
        host.changed_paths = lambda base, head, number=None: tuple(self.changed)
        host.commit_message = (
            lambda sha: "a change\nTier: T3\nData: repo_code\nUndo: <=2\n\n"
            + TICKET)
        host.pr_text = lambda number: ("a change", TICKET)
        host.check_authors = lambda sha: {}
        host.runs["run-carry"] = ifc.RunView(
            "run-carry", HEAD, "success", jobs=JOBS,
            started_at="2026-12-24T10:00:00Z")
        return host

    def open_pr(self, governor, changed=("tests/test_carry.py", "src.py"),
                number=None):
        host = governor._raw_code_host
        if "step/carry" not in host.refs:
            host.create_branch("step/carry", HEAD, "bvh:test:carry-branch")
        number = host.open_pr("step/carry", BASE_REF, "a change", TICKET,
                              "bvh:test:carry-pr-%d" % (number or 1))
        self.install_readers(host, changed)
        return host, number

    def receipt(self, tree=TREE):
        import ledger as ledger_module
        import receipt_store
        import receipts as receipts_module
        conn = self.conn
        try:
            conn.execute(
                "INSERT INTO tickets(key, title, state, opened_at, updated_at) "
                "VALUES(?,?,?,?,?)",
                ("CARRY-1", "a receipt ticket", "CODING",
                 "2026-12-24T00:00:00", "2026-12-24T00:00:00"))
            conn.commit()
        except Exception:                          # noqa: BLE001 - already there
            pass
        return receipt_store.ReceiptStore(
            ledger_module.Ledger(conn=conn)).issue(ifc.Receipt(
                receipt_id="R-carry-1", ticket_key="CARRY-1",
                acceptance_item=receipts_module.ITEM, assignment_id="A-carry-1",
                provider_kind="code_host_run", provider_id="run-carry",
                origin="code_host_run", input_hash="in" * 8,
                artifact_hash="art" * 8, tree_hash=tree,
                observed_tree_hash=tree, terminal_status="passed",
                verified_tree=tree, issued_by="governor",
                issued_at="2026-12-24T10:00:00Z"))

    def grant(self, governor, *, scope=None, grant_id="G-carry", expires=_UNSET,
              source="github:comment:1"):
        scope = scope or "merge:%s#1@%s" % (REPO, HEAD)
        register = governor.register()
        made = register.record_grant(ifc.Grant(
            grant_id=grant_id, scope=scope, state="pending", source_id=source,
            source_kind="owner_comment",
            expires_at=_stamp() if expires is _UNSET else expires))
        register.activate_grant(grant_id)
        return made

    def governor_for(self, changed=("tests/test_carry.py", "src.py"),
                     receipt=True, **over):
        governor = self.governor(bar=self.bar_block(), **over)
        host, number = self.open_pr(governor, changed=changed)
        self.host_number = number
        if receipt:
            self.receipt()
        return governor, host

    def bar_entry(self, report, number=None):
        prs = report.bar.get("prs") or []
        self.assertTrue(prs, "the bar listed no PR: %r" % (report.bar,))
        return dict((one["number"], one) for one in prs)[number or self.host_number]

    def bed_grant(self, governor, grant_id="G-carry"):
        return governor.register().grant(grant_id)


class Ticks(Bed):
    """F-1/F-2: the grant through the shipped tick and the real writer."""

    def test_f1_the_grant_approves_on_the_repository_the_governor_names(self):
        governor, host = self.governor_for()
        self.grant(governor)
        report = governor.run_tick()
        one = self.bar_entry(report)
        self.assertTrue(one["approved"], one)
        self.assertEqual(one["grant"]["grant_id"], "G-carry", one)
        self.assertEqual(one["attempt"]["state"], "approved", one["attempt"])
        self.assertIn(HEAD, self.approved.get(self.host_number, set()))

    def test_f2_tick_two_stands_and_withdraws_nothing(self):
        governor, host = self.governor_for()
        self.grant(governor)
        first = self.bar_entry(governor.run_tick())
        self.assertTrue(first["approved"], first)
        spent = self.bed_grant(governor)
        self.assertIsNotNone(spent.consumed_at)
        self.assertEqual(spent.action_id,
                         "bvh:bar-approve:%d:%s:1" % (self.host_number, HEAD))
        second = self.bar_entry(governor.run_tick())
        self.assertTrue(second["approved"], second)
        self.assertEqual(second["stale_revoked"], [], second)
        self.assertEqual(second["attempt"]["state"], "already", second)
        self.assertIn(HEAD, self.approved.get(self.host_number, set()),
                      "the standing approval was withdrawn")

    def test_f2_a_crash_between_the_spend_and_the_send_is_finished_once(self):
        governor, host = self.governor_for()
        self.grant(governor)
        original = governor.writer()
        governor._writer = Crash(original)
        first = self.bar_entry(governor.run_tick())
        self.assertFalse(first["attempt"]["wrote"], first["attempt"])
        self.assertEqual(first["attempt"]["state"], "unknown", first["attempt"])
        spent = self.bed_grant(governor)
        self.assertIsNotNone(spent.consumed_at, "the grant was spent")
        self.assertEqual(spent.action_id,
                         "bvh:bar-approve:%d:%s:1" % (self.host_number, HEAD))
        second = self.bar_entry(governor.run_tick())
        self.assertTrue(second["approved"], second)
        self.assertEqual(second["attempt"]["state"], "approved", second)
        self.assertEqual(second["stale_revoked"], [], second)
        third = self.bar_entry(governor.run_tick())
        self.assertEqual(third["attempt"]["state"], "already", third)
        self.assertIn(HEAD, self.approved.get(self.host_number, set()))


class Expiry(Bed):
    """F-3: a spent grant ends at its expiry, and the approval goes with it."""

    def test_f3_a_spent_grant_past_its_expiry_is_withdrawn(self):
        governor, host = self.governor_for()
        start = _stamp(0)
        governor._clock.set(start + "Z")
        self.grant(governor, expires=_plus(start, 600))
        first = self.bar_entry(governor.run_tick())
        self.assertTrue(first["approved"], first)
        self.assertIsNotNone(self.bed_grant(governor).consumed_at,
                             "the grant was spent")
        self.assertIn(HEAD, self.approved.get(self.host_number, set()))
        governor._clock.set(_plus(start, 1200) + "Z")
        second = self.bar_entry(governor.run_tick())
        self.assertFalse(second["approved"], second)
        self.assertNotIn("grant", second, second)
        self.assertTrue(second["stale_revoked"], second)
        self.assertEqual([one["state"] for one in second["stale_revoked"]],
                         ["revoked"], second)
        self.assertNotIn(HEAD, self.approved.get(self.host_number, set()),
                         "an approval stood after its grant expired")
        third = self.bar_entry(governor.run_tick())
        self.assertFalse(third["approved"], third)
        self.assertNotIn(HEAD, self.approved.get(self.host_number, set()),
                         "the expired grant approved again")


class Write(Bed):
    """F-6: the approval write asks the one question before it sends.

    The writer is the governor's real `RemoteWriter`, the host the governor's
    gated code host; the grant is named by the verdict. A grant of another
    repository, of a Done record, a revoked or expired one, and one typed with
    no expiry each refuse by name and write nothing.
    """

    def read_for(self, governor, number):
        import evidence
        return evidence.read(governor.code_host, number)

    def verdict(self, grant):
        return type("Verdict", (), {
            "approved": True, "grant": grant, "codes": [], "reasons": (),
            "necessity": "unknown", "override": ()})()

    def attempt(self, governor, grant_id, *, at=None, number=None):
        import approval
        read = self.read_for(governor, number or self.host_number)
        named = {"grant_id": grant_id,
                 "excepted": ["paths_unruled"]}
        return approval.approve_one(
            governor.code_host, read, self.verdict(named),
            writer=governor.writer(), settle=30, grant_register=governor.register(),
            repository=REPO, bases=[BASE_REF], at=at)

    def test_f6_a_grant_of_another_repository_and_pr_refuses(self):
        governor, host = self.governor_for()
        self.grant(governor, grant_id="G-other",
                   scope="merge:other/repo#1@%s" % HEAD,
                   source="github:comment:11")
        attempt = self.attempt(governor, "G-other")
        self.assertEqual(attempt.state, "refused", attempt)
        self.assertIn("grant_consumed", attempt.codes, attempt)
        self.assertNotIn(self.host_number, self.approved)
        self.assertIsNone(self.bed_grant(governor, "G-other").consumed_at)

    def test_f6_a_done_grant_never_approves_a_merge(self):
        governor, host = self.governor_for()
        self.grant(governor, grant_id="G-done",
                   scope="done:%s:abcdef123456:1" % TICKET,
                   source="github:comment:12")
        attempt = self.attempt(governor, "G-done")
        self.assertEqual(attempt.state, "refused", attempt)
        self.assertIn("grant_consumed", attempt.codes, attempt)
        self.assertNotIn(self.host_number, self.approved)

    def test_f6_an_expired_grant_refuses(self):
        governor, host = self.governor_for()
        expiry = _stamp(600)
        self.grant(governor, grant_id="G-expired", expires=expiry)
        attempt = self.attempt(governor, "G-expired",
                               at=_plus(expiry, 3600) + "Z")
        self.assertEqual(attempt.state, "refused", attempt)
        self.assertIn("grant_expired", attempt.codes, attempt)
        self.assertNotIn(self.host_number, self.approved)
        self.assertIsNone(self.bed_grant(governor, "G-expired").consumed_at)

    def test_f6_a_grant_with_no_expiry_refuses(self):
        governor, host = self.governor_for()
        self.grant(governor, grant_id="G-open", expires=None)
        attempt = self.attempt(governor, "G-open")
        self.assertEqual(attempt.state, "refused", attempt)
        self.assertIn("grant_expired", attempt.codes, attempt)
        self.assertNotIn(self.host_number, self.approved)
        self.assertIsNone(self.bed_grant(governor, "G-open").consumed_at)

    def test_f6_a_revoked_spent_grant_refuses(self):
        governor, host = self.governor_for()
        self.grant(governor, grant_id="G-spent")
        register = governor.register()
        key = __import__("approval").act_key(governor.writer(),
                                             self.host_number, HEAD)
        register.consume_grant("G-spent", key,
                               "grant:G-spent:consume:%s" % key)
        register.revoke_grant("G-spent", "the owner withdrew it",
                              "github:comment:13")
        attempt = self.attempt(governor, "G-spent")
        self.assertEqual(attempt.state, "refused", attempt)
        self.assertIn("grant_consumed", attempt.codes, attempt)
        self.assertNotIn(self.host_number, self.approved)


class Withdrawn(Bed):
    """F-7: a withdrawn approval does not come back on its spent grant."""

    def hook_of(self, governor):
        """The hook the tick registered: its reliance is the shipped object's."""
        import gov
        return gov.HOOKS["bar"].__self__

    def test_f7_a_withdrawn_approval_does_not_come_back_after_a_revert(self):
        governor, host = self.governor_for()
        self.grant(governor)
        first = self.bar_entry(governor.run_tick())
        self.assertTrue(first["approved"], first)
        hook = self.hook_of(governor)
        self.assertIn((self.host_number, HEAD), hook.merge_grants)
        moved = HEAD[:-1] + ("b" if HEAD[-1] != "b" else "c")
        host.prs[self.host_number] = dataclasses.replace(
            host.prs[self.host_number], head_sha=moved)
        host.trees[moved] = "tree-moved"
        second = self.bar_entry(governor.run_tick())
        self.assertFalse(second["approved"], second)
        self.assertEqual([one["state"] for one in second["stale_revoked"]],
                         ["revoked"], second)
        # the tick's own hook is rebuilt each tick; the state it saved is what
        # the next tick reads
        self.assertNotIn((self.host_number, HEAD),
                         self.hook_of(governor).merge_grants,
                         "the spent reliance survived its withdrawal")
        host.prs[self.host_number] = dataclasses.replace(
            host.prs[self.host_number], head_sha=HEAD)
        third = self.bar_entry(governor.run_tick())
        self.assertFalse(third["approved"], third)
        self.assertNotIn(HEAD, self.approved.get(self.host_number, set()),
                         "a withdrawn approval came back")

    def test_f7_a_standing_approval_spends_the_grant_that_covers_it(self):
        governor, host = self.governor_for(changed=("docs/ONBOARDING.md",))
        clean = self.bar_entry(governor.run_tick())
        self.assertTrue(clean["approved"], clean)
        self.changed = ("tests/test_carry.py",)
        self.grant(governor)
        second = self.bar_entry(governor.run_tick())
        self.assertTrue(second["approved"], second)
        self.assertEqual(second["attempt"]["state"], "already", second)
        spent = self.bed_grant(governor)
        self.assertIsNotNone(spent.consumed_at, second)
        self.assertEqual(spent.action_id,
                         "bvh:bar-approve:%d:%s:1" % (self.host_number, HEAD))

    def test_f7_a_replacement_grant_activates_over_a_spent_one(self):
        governor, host = self.governor_for()
        self.grant(governor, grant_id="G-first", source="github:comment:21")
        register = governor.register()
        key = __import__("approval").act_key(governor.writer(),
                                             self.host_number, HEAD)
        register.consume_grant("G-first", key,
                               "grant:G-first:consume:%s" % key)
        scope = "merge:%s#%d@%s" % (REPO, self.host_number, HEAD)
        register.record_grant(ifc.Grant(
            grant_id="G-second", scope=scope, state="pending",
            source_id="github:comment:22", source_kind="owner_comment",
            expires_at=_stamp()))
        register.activate_grant("G-second")
        replacement = register.grant("G-second")
        self.assertEqual(replacement.state, "active", replacement)
        taken = register.grant("G-first")
        self.assertEqual(taken.action_id, key,
                         "a replacement rewrote the act that spent it")

    def test_f7_a_live_grant_of_the_scope_is_replaced_by_the_new_one(self):
        governor, host = self.governor_for()
        self.grant(governor, grant_id="G-live", source="github:comment:23")
        register = governor.register()
        scope = "merge:%s#%d@%s" % (REPO, self.host_number, HEAD)
        register.record_grant(ifc.Grant(
            grant_id="G-next", scope=scope, state="pending",
            source_id="github:comment:24", source_kind="owner_comment",
            expires_at=_stamp()))
        register.activate_grant("G-next")
        replaced = register.grant("G-live")
        self.assertIsNotNone(replaced.consumed_at, replaced)
        self.assertEqual(replaced.action_id, "replaced:G-next")


class Findings(Bed):
    """COU-4 through the same real run: the ticket's finding is listed, once."""

    def test_the_tickets_open_council_finding_is_listed_through_the_tick(self):
        governor, host = self.governor_for()
        import closure_store
        import ledger as ledger_module
        store = closure_store.ClosureStore(ledger_module.Ledger(conn=self.conn))
        store.record_finding(self.conn, "F-COUNCIL-CARRY", TICKET, "council",
                             "a finding with no test")
        one = self.bar_entry(governor.run_tick())
        self.assertEqual(one["findings"]["state"], "posted", one["findings"])
        self.assertEqual(one["findings"]["listed"], 1, one["findings"])
        checks = [row for row in host.checks_posted
                  if row[1] == "governor-bar-findings"]
        self.assertEqual(len(checks), 1, checks)
        self.assertIn("F-COUNCIL-CARRY", checks[0][3])
        second = self.bar_entry(governor.run_tick())
        self.assertEqual(second["findings"]["state"], "already",
                         second["findings"])
        self.assertEqual(len([row for row in host.checks_posted
                              if row[1] == "governor-bar-findings"]), 1,
                         "the same list was posted twice")


class Restore(Bed):
    """F-4: a restore ends a spent grant; no acceptance, no carry."""

    def tick_after_restore(self, **over):
        extra = {"anchor_issue": TICKET, "anchor_author": ACCOUNT}
        extra.update(over)
        governor, host = self.governor_for(receipt=False, **extra)
        governor._raw_tracker.author = ACCOUNT
        return governor, host

    def test_f4_a_spent_grant_ends_at_an_unaccepted_restore_and_after_it(self):
        governor, host = self.governor_for(anchor_issue=TICKET,
                                           anchor_author=ACCOUNT)
        governor._raw_tracker.author = ACCOUNT
        self.grant(governor, expires=_stamp(30 * 24 * 3600))
        first = self.bar_entry(governor.run_tick())
        self.assertTrue(first["approved"], first)
        self.assertIsNotNone(self.bed_grant(governor).consumed_at)
        dest = self.roots.tmp / "backups" / "carry.db"
        import backup
        backup.take(governor.store(), dest)
        governor.close()
        self.conn.close()
        backup.restore(dest, self.roots.db, replace=True,
                       drill_id="drill-carry")
        self.conn = self.roots.store(create=False)
        # (a) the store holds a restore no acceptance settled: nothing carries
        restored, restored_host = self.tick_after_restore()
        second = self.bar_entry(restored.run_tick())
        self.assertFalse(second["approved"], second)
        self.assertNotIn("grant", second, second)
        self.assertNotIn(HEAD, self.approved.get(self.host_number, set()),
                         "an unaccepted restore wrote an approval")
        # the anchor post sees the restored chain against an empty tracker
        import anchor as anchor_module
        posted = anchor_module.post(restored.store(), restored.tracker, TICKET,
                                    at=_stamp(30 * 24 * 3600),
                                    author=ACCOUNT, leases=restored.leases())
        self.assertEqual(posted.state, "withheld", posted)
        restored.close()
        import ops
        ops.accept_restore(self.roots.state, actor="the-owner",
                           reason="the restored history is known",
                           db_path=self.roots.db, now=_stamp(3600))
        # (b) accepted, the spend the restore replaced still carries nothing
        third, third_host = self.tick_after_restore()
        spent = self.bed_grant(third)
        self.assertEqual(spent.state, "active", spent)
        self.assertIsNotNone(spent.consumed_at, spent)
        self.assertGreater(spent.expires_at, _stamp(0),
                           "the grant was ended by its expiry, not the restore")
        carried = self.bar_entry(third.run_tick())
        self.assertFalse(carried["approved"], carried)
        self.assertNotIn("grant", carried, carried)
        self.assertNotIn(HEAD, self.approved.get(self.host_number, set()),
                         "a spend the restore replaced wrote an approval")


class Main(Bed):
    """F-5: a pull request into `main` takes no exception, in any spelling.

    `decision.decide` is the bar's shipped decision entry (`bar/suite.py`); its
    caller hands the register and its declared bases. The base judged is the
    pull request's own, through `refs.declared`: `main`, `refs/heads/main` and
    `origin/main` resolve to it, `MAIN` is no spelling the project declares.
    """

    def main_host(self, base, number=1):
        host = bar_b.PipelineHost(
            [real.Pr(number, HEAD, base_ref=base)],
            {HEAD: (bar_b.a_green_run(head=HEAD),)},
            settings={"integration/s2": bar_b.SPRINT_SETTINGS,
                      "main": bar_b.MAIN_SETTINGS})
        host.trees[HEAD] = "tree-head"
        host.changed = ("tests/test_carry.py",)
        host.check["message"] = "a change\nTier: T3\n\n" + TICKET
        return host

    def stores(self):
        import decision
        return decision.Stores(
            diff=lambda base, head: ("tests/test_carry.py",),
            tested_tree=lambda pr: None,
            receipts=lambda pr: (),
            rulings=lambda: (),
            accounts=lambda: {"agent": ("agent-bot",),
                              "owner": ("owner-acct",),
                              "governor": (ACCOUNT,)},
            texts=lambda pr: (("commit", "a change\nTier: T3\n\n" + TICKET),),
            check_authors=lambda pr: {})

    def grant(self, number, grant_id):
        import grant_register
        import ledger as ledger_module
        register = grant_register.AuthorityRegister(
            ledger_module.Ledger(conn=self.conn))
        scope = "merge:%s#%d@%s" % (REPO, number, HEAD)
        register.record_grant(ifc.Grant(
            grant_id=grant_id, scope=scope, state="pending",
            source_id="github:comment:%d" % number, source_kind="owner_comment",
            expires_at=_stamp()))
        register.activate_grant(grant_id)
        return register

    def test_f5_main_takes_no_exception_in_any_spelling(self):
        import decision
        control = self.grant(1, "G-control")
        verdict = decision.decide(self.main_host("integration/s2"), 1,
                                  self.stores(),
                                  cfg={"grant_register": control,
                                       "repository": REPO,
                                       "bases": ["integration/s2"]})
        self.assertTrue(verdict.approved, (verdict.codes, verdict.unread))
        self.assertEqual(verdict.verdict.grant["grant_id"], "G-control")
        for index, spelling in enumerate(
                ("main", "refs/heads/main", "origin/main", "MAIN"), 2):
            register = self.grant(index, "G-%d" % index)
            answer = decision.decide(
                self.main_host(spelling, number=index), index, self.stores(),
                cfg={"grant_register": register, "repository": REPO,
                     "bases": ["integration/s2"]})
            self.assertNotIn("adapter_unknown", answer.codes, spelling)
            self.assertIn("paths_unruled", answer.codes, spelling)
            self.assertFalse(answer.approved, (spelling, answer.codes))
            self.assertIsNone(answer.verdict.grant, spelling)


if __name__ == "__main__":
    unittest.main()
