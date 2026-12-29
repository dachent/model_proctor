#!/usr/bin/env python3
"""P3 (S5): the approval — look first, write once, re-read, revoke on a move.

The write goes through `core/remote_writes.RemoteWriter` (one lease, one
attempt, one lookup, one row): there is no second writer, and the tests show the
three moments the plan names — a push between the read and the approval, one
between the approval and the re-read, and a reply lost after the host was
entered. The bar's reason and the host's answer are asserted apart.

Run: python -m unittest discover -s packages/arguspilot/tests -v
"""
import importlib.util
import json
import shutil
import sys
import tempfile
import time
import unittest
from pathlib import Path

from _support import PKG, REPO_ROOT

sys.path.insert(0, str(REPO_ROOT / "core"))
sys.path.insert(0, str(PKG))
sys.path.insert(0, str(PKG / "bar"))

import interfaces as ifc  # noqa: E402
import outbound_gate  # noqa: E402
import remote_writes  # noqa: E402
import state_schema as schema  # noqa: E402
import lease_store as leases_module  # noqa: E402
import approval  # noqa: E402
import refusal  # noqa: E402
import bar_evaluator as evaluator  # noqa: E402
import evidence  # noqa: E402
import inventory  # noqa: E402
import suite  # noqa: E402

_spec = importlib.util.spec_from_file_location(
    "s5_fake_code_host2",
    REPO_ROOT / "core" / "tests" / "fakes" / "fake_code_host.py")
fake = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(fake)

POLICY = {"scan": "secret-engine/v1", "fail_closed": True}
LANE = "s5/bar"
HEAD = fake.HEAD_SHA
BASE = fake.BASE_SHA


def _template():
    """One migrated store per process; a test copies it instead of building it."""
    if not getattr(_template, "root", None):
        root = Path(tempfile.mkdtemp(prefix="bvh-s5-store-"))
        (root / "incidents.json").write_text(
            json.dumps({"schema": "bvh.incidents/v1", "incidents": []}),
            encoding="utf-8")
        conn = schema.open_control(root / "control.db", create=True)
        import incidents_migrate
        incidents_migrate.import_json(conn)
        conn.close()
        _template.root = root
    return _template.root


class Reader:
    """The fake host plus the readers `bar.decide` needs and the fake lacks."""

    def __init__(self, host):
        object.__setattr__(self, "_host", host)

    def __getattr__(self, name):
        return getattr(object.__getattribute__(self, "_host"), name)

    def approvals_at(self, number, head):
        out = []
        for approved_head, accounts in (self._host.approvals.get(number) or {}).items():
            for account in accounts:
                out.append((type("A", (), {"id": account})(), approved_head))
        if not out:
            for account in (self._host.prs[number].approvals or ()):
                out.append((type("A", (), {"id": account})(), head))
        return tuple(out)

    def changed_paths(self, base, head):
        return ()

    def commit_message(self, sha):
        return "a change"

    def pr_text(self, number):
        return ("a change", "")


class Bed:
    """A host, a writer and a read, assembled the way the governor assembles them."""

    def __init__(self, test):
        self.root = Path(tempfile.mkdtemp(prefix="bvh-s5-"))
        test.addCleanup(shutil.rmtree, self.root, ignore_errors=True)
        origin = _template()
        for name in ("control.db", "control.db-wal", "control.db-shm",
                     "incidents.json"):
            if (origin / name).exists():
                shutil.copyfile(str(origin / name), str(self.root / name))
        self.host = fake.FakeCodeHost()
        for _path, _text in suite.files_for(("suites", "registry")).items():
            self.host.blobs[(BASE, _path)] = _text.encode("utf-8")
        self.host.runs = {"run-b": ifc.RunView(
            "run-b", HEAD, "success",
            jobs=("suites:success", "registry:success"),
            started_at="2026-12-24T11:00:00Z")}
        # the repo's rule as the host states it: one approval of the integration ref
        self.host.settings[fake.BASE_REF]["required_approvals"] = (
            "present", "required: 1")
        self.host.refs["topic"] = HEAD
        self.number = self.host.open_pr("topic", fake.BASE_REF, "a change",
                                        "body", "bvh:test")
        self.db = self.root / "control.db"
        self.conn = schema.open_control(self.db, create=False)
        self.gate = outbound_gate.OutboundGate(conn=self.conn, lane=LANE,
                                               policy=POLICY)
        self.reader = Reader(self.host)
        self.leases = leases_module.LeaseStore(self.db)
        self.writer = remote_writes.RemoteWriter(
            self.db, lane=LANE, policy=POLICY, repo=fake.REPO,
            settle_seconds=30, clock=time.time, sleep=lambda seconds: None,
            lease_store=self.leases)
        self.gated = self.gate.gated_code_host(self.host)
        test.addCleanup(self.close)
        self.outcome = self.root / approval.OUTCOME_NAME

    def close(self):
        for handle in (self.writer, self.leases, self.conn):
            try:
                handle.close()
            except Exception:
                pass

    def read(self):
        return read_of(self.reader)

    def verdict(self, read=None):
        read = read or self.read()
        return evaluator.evaluate(read, {
            "inventory": inventory.read(self.host, fake.BASE_REF),
            "agent_accounts": ("agent-bot",),
            "owner_accounts": ("owner-acct",),
            "governor_accounts": ("governor",),
            "accounts_given": True, "contains": True,
            "diff_paths": tuple(), "texts": (),
            "receipts": (), "check_authors": {}, "rulings": ()})

    def lines(self):
        if not self.outcome.exists():
            return []
        return [json.loads(line) for line in
                self.outcome.read_text(encoding="utf-8").splitlines() if line]


def read_of(host):
    return evidence.read(host, 1)


def approve(bed, read=None, verdict=None, findings=()):
    read = read or bed.read()
    verdict = verdict or bed.verdict(read)
    if findings:
        approval.post_findings(bed.gated, read.pr, findings, writer=bed.writer)
    return approval.approve_one(bed.gated, read, verdict, writer=bed.writer,
                                outcome_path=bed.outcome, settle=30)


def approvals_of(host, number):
    return host.approvals.get(number, {})


class Approved(unittest.TestCase):
    def test_a_green_head_is_approved_once_and_recorded_apart(self):
        bed = Bed(self)
        one = approve(bed)
        self.assertEqual(one.state, "approved", one.as_dict())
        self.assertEqual(sorted(one.host["approvals"]), ["governor"])
        self.assertEqual([a for a in approvals_of(bed.host, bed.number).values()],
                         [["governor"]])
        line = bed.lines()[0]
        self.assertEqual(line["state"], "approved")
        self.assertEqual(line["reasons"], [])
        self.assertEqual(line["host"]["approvals"], ["governor"])

    def test_a_refused_verdict_writes_nothing_and_keeps_its_reasons(self):
        bed = Bed(self)
        read = bed.read()
        verdict = evaluator.evaluate(read, {
            "inventory": inventory.Inventory((), "3.10", "base"),
            "governor_accounts": ("governor",)})
        one = approval.approve_one(bed.gated, read, verdict, writer=bed.writer,
                                   outcome_path=bed.outcome, settle=30)
        self.assertEqual(one.state, "refused")
        self.assertIn("inventory_empty", one.codes)
        self.assertEqual(bed.host.approvals, {})
        self.assertFalse(one.wrote)

    def test_no_writer_is_its_own_refusal(self):
        bed = Bed(self)
        one = approval.approve_one(bed.gated, bed.read(), bed.verdict())
        self.assertEqual(one.state, "refused")
        self.assertEqual(one.codes, ["approval_refused"])
        self.assertEqual(bed.host.approvals, {})


class Once(unittest.TestCase):
    def test_a_second_call_for_the_same_head_writes_nothing(self):
        bed = Bed(self)
        approved = []
        original = bed.host.approve

        def counted(number, expected_head, intent_key):
            approved.append(expected_head)
            return original(number, expected_head, intent_key)

        bed.host.approve = counted
        one = approve(bed)
        again = approve(bed)
        self.assertEqual(one.state, "approved")
        self.assertEqual(again.state, "already")
        self.assertEqual(len(approved), 1)
        self.assertEqual([a for a in approvals_of(bed.host, bed.number).values()],
                         [["governor"]])

    def test_a_lost_reply_is_settled_by_the_look_up_not_a_second_write(self):
        bed = Bed(self)
        entered = []
        original = bed.host.approve

        def lost(number, expected_head, intent_key):
            entered.append(expected_head)
            original(number, expected_head, intent_key)
            raise ifc.InterfaceRefused("CodeHost", "approve",
                                       ifc.ADAPTER_UNKNOWN, "reply lost")

        bed.host.approve = lost
        one = approve(bed)
        self.assertEqual(len(entered), 1)
        self.assertEqual(one.state, "approved", one.as_dict())
        again = approve(bed)
        self.assertEqual(again.state, "already")
        self.assertEqual(len(entered), 1)
        self.assertEqual([a for a in approvals_of(bed.host, bed.number).values()],
                         [["governor"]])

    def test_a_failed_look_up_is_unknown_and_writes_nothing(self):
        bed = Bed(self)
        calls = []
        original = bed.host.approve
        bed.host.approve = lambda *a, **k: calls.append(a) or original(*a, **k)

        def blind(key):
            raise ifc.InterfaceRefused("CodeHost", "lookup_by_key",
                                       ifc.ADAPTER_UNKNOWN, key)

        bed.host.lookup_by_key = blind
        one = approval.approve_one(bed.gated, bed.read(), bed.verdict(),
                                   writer=bed.writer, outcome_path=bed.outcome,
                                   settle=30)
        self.assertEqual(one.state, "unknown")
        self.assertEqual(one.codes, ["adapter_unknown"])
        self.assertEqual(calls, [])
        self.assertEqual(bed.host.approvals, {})


class Windows(unittest.TestCase):
    def test_a_push_between_the_read_and_the_approval_leaves_no_approval(self):
        """r20 (4): the write ends in doubt and the head has moved -- the re-read
        sees it and the approval is withdrawn, the safe side; nothing stands."""
        bed = Bed(self)
        read = bed.read()
        verdict = bed.verdict(read)
        moved = fake.sha_of("a third commit")
        bed.host.shas.add(moved)
        bed.host.parents[moved] = (HEAD,)
        bed.host.trees[moved] = "tree-moved"
        bed.host.refs["topic"] = moved
        one = approval.approve_one(bed.gated, read, verdict, writer=bed.writer,
                                   outcome_path=bed.outcome, settle=30)
        self.assertEqual(one.state, "revoked", one.as_dict())
        self.assertIn("push_in_window", one.codes, one.as_dict())
        self.assertNotIn("approved", [a for values in bed.host.approvals.values()
                                      for a in values])

    def test_a_push_between_the_approval_and_the_re_read_is_revoked(self):
        bed = Bed(self)
        read = bed.read()
        verdict = bed.verdict(read)
        moved = fake.sha_of("a commit after the approval")
        bed.host.shas.add(moved)
        bed.host.parents[moved] = (HEAD,)
        bed.host.trees[moved] = "tree-moved"
        original = bed.host.approve
        original_state = bed.host.pr_state

        def then_push(number, expected_head, intent_key):
            delivery = original(number, expected_head, intent_key)
            bed.host.refs["topic"] = moved
            bed.host.pr_state = lambda n: ifc.PrView(
                fake.REPO, n, "topic", moved, fake.BASE_REF, BASE, "agent-bot",
                "open", True, None, (), ())
            return delivery

        bed.host.approve = then_push
        one = approval.approve_one(bed.gated, read, verdict, writer=bed.writer,
                                   outcome_path=bed.outcome, settle=30)
        self.assertEqual(one.state, "revoked", one.as_dict())
        self.assertEqual(one.codes, ["push_in_window"])
        self.assertEqual(bed.host.approvals, {})

    def test_a_base_move_revokes_through_the_same_call(self):
        bed = Bed(self)
        approve(bed)
        one = approval.revoke(bed.gated, bed.number, HEAD, reason=(
            __import__("refusal").make("base_moved", fake.BASE_REF, "the base moved")))
        self.assertEqual(one.state, "revoked")
        self.assertEqual(bed.host.approvals, {})


class Findings(unittest.TestCase):
    def test_a_finding_is_listed_and_holds_nothing(self):
        bed = Bed(self)
        read = bed.read()
        verdict = bed.verdict(read)
        self.assertTrue(verdict.approved, verdict.text())
        listed = approval.post_findings(bed.gated, read.pr,
                                        ["one open finding, no failing test"],
                                        writer=bed.writer)
        self.assertEqual(listed.state, "approved", listed.as_dict())
        one = approval.approve_one(bed.gated, read, verdict, writer=bed.writer,
                                   outcome_path=bed.outcome, settle=30)
        self.assertEqual(one.state, "approved")
        names = [entry[1] for entry in bed.host.checks]
        self.assertIn(approval.FINDINGS_CHECK, names)

    def test_the_same_finding_as_a_failing_test_turns_required_ci_red(self):
        """COU-4 R12, plan line 430's third clause: the finding blocks as CI, not
        as a council row.

        A green head with the finding open and no failing test is approved and
        the finding is listed; once the finding's own case exists as a test that
        fails in required CI on the head, the run is red and no approval stands
        (the finding is still listed for the owner's merge decision).
        """
        bed = Bed(self)
        finding = "the finding's case added as a failing test"
        listed = approval.post_findings(bed.gated, bed.read().pr, [finding],
                                        writer=bed.writer)
        self.assertEqual(listed.state, "approved", listed.as_dict())
        self.assertIn(approval.FINDINGS_CHECK,
                      [entry[1] for entry in bed.host.checks])
        # the same head, the run CI makes of it once the case is a test: red
        bed.host.runs = {"run-c": ifc.RunView(
            "run-c", HEAD, "failure",
            jobs=("suites:failure", "registry:success"),
            started_at="2026-12-24T11:30:00Z")}
        verdict = bed.verdict()
        self.assertFalse(verdict.approved, verdict.text())
        codes = sorted({one.code for one in verdict.reasons})
        self.assertEqual(codes, ["job_not_success", "run_not_success"],
                         "the refusal is not the red run's own: %r" % (codes,))
        one = approval.approve_one(bed.gated, bed.read(), verdict,
                                   writer=bed.writer,
                                   outcome_path=bed.outcome, settle=30)
        self.assertEqual(one.state, "refused")
        self.assertEqual(bed.host.approvals, {})

    def test_a_council_pass_on_a_red_pr_gives_nothing(self):
        """The council's PASS is recorded evidence beside the run; the read decides.

        The bed differs from an approved one in nothing but the run — its status
        and its jobs — so the refusal's own code is the rule tried, never a
        neighbouring failure. With `run_not_success` and `job_not_success` both
        off the verdict is approved and this node goes red.
        """
        bed = Bed(self)
        twin = bed.verdict()
        self.assertTrue(twin.approved, twin.text())
        import ledger as ledger_module
        round_id = "round:plan-red:1:%s" % HEAD[:8]
        engine = ledger_module.Ledger(conn=bed.conn)
        ticket = "OPS-1"
        engine.create_ticket(bed.conn, ticket, "the red read's ticket")
        engine.record_plan(bed.conn, "plan-red", ticket, "comment:red",
                           "d" * 64)
        engine.record_plan_round(bed.conn, round_id, "plan-red", 1, HEAD,
                                 "PASS", 1)
        row = bed.conn.execute(
            "SELECT verdict FROM plan_rounds WHERE id=?", (round_id,)).fetchone()
        self.assertIsNotNone(row, "the council's PASS is not recorded")
        self.assertEqual(row[0], "PASS", row)
        bed.host.runs = {"run-b": ifc.RunView(
            "run-b", HEAD, "failure",
            jobs=("suites:failure", "registry:failure"),
            started_at="2026-12-24T11:00:00Z")}
        verdict = bed.verdict()
        self.assertFalse(verdict.approved, verdict.text())
        codes = sorted({one.code for one in verdict.reasons})
        self.assertEqual(codes, ["job_not_success", "run_not_success"],
                         "the refusal is not the red run's own: %r" % (codes,))
        one = approval.approve_one(bed.gated, bed.read(), verdict,
                                   writer=bed.writer, outcome_path=bed.outcome,
                                   settle=30)
        self.assertEqual(one.state, "refused")
        self.assertEqual(bed.host.approvals, {})


class Revoked(unittest.TestCase):
    """LED-4: the withdrawal is a remote write with its own intent row.

    The approval went through the writer; the revoke did not, so a kill between
    the host's withdrawal and the ledger left nothing to settle. It has its own
    key now (`approval.revoke_key_for` -- never the approval's, which would
    settle as the approval), its row is written before the call, and a reply
    lost to a kill is settled by the look-up of that key.
    """

    def test_the_withdrawal_has_its_own_intent_row(self):
        bed = Bed(self)
        approve(bed)
        key = approval.revoke_key_for(1, HEAD) + ":2"   # one withdrawal so far
        one = approval.revoke(bed.gated, 1, HEAD,
                              reason=refusal.make("grant_expired", "1", ""),
                              writer=bed.writer, settle=30)
        self.assertEqual(one.state, "revoked", one.as_dict())
        self.assertEqual(one.key, key)
        row = bed.conn.execute(
            "SELECT key, kind, state FROM remote_write_intents WHERE key=?",
            (key,)).fetchone()
        self.assertIsNotNone(row, "the revoke wrote no intent row")
        # r16: the withdrawal is the approval's **other state**, so its content is
        # the same fact text and the object its key answers is the approval kind
        # (a `status_write` would read back as a `check`, another object)
        self.assertEqual(row["kind"], "approval", dict(row))
        self.assertEqual(row["state"], "CONFIRMED", dict(row))
        # the approval's own row is untouched: one key per write
        approval_row = bed.conn.execute(
            "SELECT kind FROM remote_write_intents WHERE key=?",
            (approval.key_for(1, HEAD) + ":1",)).fetchone()
        self.assertEqual(approval_row["kind"], "approval", dict(approval_row))

    def test_a_lost_reply_is_settled_by_the_look_up_never_guessed(self):
        bed = Bed(self)
        approve(bed)
        key = approval.revoke_key_for(1, HEAD)
        real = bed.host.revoke_approval

        def lost(number, intent_key):
            real(number, intent_key)        # the host did withdraw it
            raise ifc.InterfaceRefused("CodeHost", "revoke_approval",
                                       ifc.ADAPTER_UNKNOWN, "the reply was lost")

        bed.host.revoke_approval = lost
        one = approval.revoke(bed.gated, 1, HEAD,
                              reason=refusal.make("base_moved", "1", ""),
                              writer=bed.writer, settle=30)
        # the reply was lost and the writer settled it from the host's own
        # object under the revoke's key, not from the silence
        self.assertEqual(one.state, "revoked", one.as_dict())
        row = bed.conn.execute(
            "SELECT state FROM remote_write_intents WHERE key=?",
            (key + ":2",)).fetchone()
        self.assertEqual(row["state"], "CONFIRMED", dict(row))

    def test_a_lost_reply_with_nothing_under_the_key_is_not_a_withdrawal(self):
        bed = Bed(self)
        approve(bed)

        def lost(number, intent_key):
            raise ifc.InterfaceRefused("CodeHost", "revoke_approval",
                                       ifc.ADAPTER_UNKNOWN, "the reply was lost")

        bed.host.revoke_approval = lost
        one = approval.revoke(bed.gated, 1, HEAD,
                              reason=refusal.make("base_moved", "1", ""),
                              writer=bed.writer, settle=30)
        self.assertEqual(one.state, "revoke_failed", one.as_dict())
        self.assertTrue(bed.host.approvals, "an unproven revoke was called done")


class TwoTurns(unittest.TestCase):
    """LED-4 on the conformance fake: two full turns of one head's vote.

    The acts are the hook's own two calls (`approval.approve_one`,
    `approval.revoke`) with the real writer: approve, a repeat that sends
    nothing, withdraw, approve again under a new grant's occasion, withdraw
    again -- and after each step the platform's state is the record's.
    """

    def state(self, bed):
        return {number: tuple(sorted(heads)) for number, heads in
                bed.host.approvals.items() if heads}

    def test_each_act_is_sent_once_and_the_platform_follows(self):
        bed = Bed(self)
        verdict = bed.verdict()
        first = approve(bed, verdict=verdict)
        self.assertEqual(first.state, "approved", first.as_dict())
        self.assertEqual(len(bed.host.writes), 1, bed.host.writes)
        self.assertTrue(self.state(bed), "the platform has no approval")

        again = approve(bed, verdict=verdict)
        self.assertEqual(again.state, "already", again.as_dict())
        self.assertEqual(len(bed.host.writes), 1, "a repeat wrote again")

        one = approval.revoke(bed.gated, 1, HEAD,
                              reason=refusal.make("grant_expired", "1", ""),
                              writer=bed.writer, settle=30)
        self.assertEqual(one.state, "revoked", one.as_dict())
        self.assertEqual(self.state(bed), {}, "the platform kept the approval")

        second = approve(bed, verdict=verdict)
        self.assertEqual(second.state, "approved", second.as_dict())
        self.assertTrue(self.state(bed), "the platform took no second approval")
        two = approval.revoke(bed.gated, 1, HEAD,
                              reason=refusal.make("grant_expired", "1", ""),
                              writer=bed.writer, settle=30)
        self.assertEqual(two.state, "revoked", two.as_dict())
        self.assertEqual(self.state(bed), {})

        # four acts, four keys; a second tick of the same act is the same key
        keys = sorted(one.key for one in bed.writer.intents("CONFIRMED"))
        self.assertEqual(len(keys), 4, keys)
        self.assertNotEqual(first.key, second.key, "the second approval reused "
                                                   "the withdrawn one's key")
        self.assertNotEqual(one.key, two.key)


class Unreadable(unittest.TestCase):
    """A store that cannot name the act refuses it: nothing is sent, nothing guessed."""

    def broken(self, bed, error=None):
        def intents(state=None):
            raise error or ifc.InterfaceRefused(
                "RemoteWriter", "intents", ifc.LOCK_HELD, "the store is busy")
        bed.writer.intents = intents

    def test_an_unreadable_intent_store_refuses_the_approval(self):
        bed = Bed(self)
        self.broken(bed)
        one = approval.approve_one(bed.gated, bed.read(), bed.verdict(),
                                   writer=bed.writer, outcome_path=bed.outcome,
                                   settle=30)
        self.assertEqual(one.state, "refused", one.as_dict())
        self.assertEqual(one.codes, ["intent_unread"], one.as_dict())
        self.assertEqual(bed.host.writes, [], "an act was sent on a guess")

    def test_an_unreadable_intent_store_refuses_the_withdrawal(self):
        bed = Bed(self)
        approve(bed)
        sent = len(bed.host.writes)
        self.broken(bed)
        one = approval.revoke(bed.gated, 1, HEAD,
                              reason=refusal.make("grant_expired", "1", ""),
                              writer=bed.writer, settle=30)
        self.assertEqual(one.state, "revoke_failed", one.as_dict())
        self.assertIn("intent_unread", one.codes, one.as_dict())
        self.assertEqual(len(bed.host.writes), sent,
                         "a withdrawal was sent on a guess")


class FindingsText(unittest.TestCase):
    def test_a_finding_carrying_a_separator_is_one_item(self):
        """r45 (1): a posted list is read at LF only, so one finding stays one."""
        text = approval.findings_text(["a\u2028b", "c"])
        self.assertEqual(approval.findings_lines(text), ["a\u2028b", "c"])

    def test_three_line_ends_state_the_same_findings_and_digest(self):
        """r46: a host answering CRLF states the same list as one answering LF.

        The CR before the LF belongs to the end, so neither the items nor the
        digest move; U+2028 inside a finding is a character on every line end.
        """
        lines = ["a\u2028b", "c", "d\r"]
        lf = approval.findings_text(lines)
        crlf = lf.replace("\n", "\r\n")
        self.assertEqual(approval.findings_digest(crlf),
                         approval.findings_digest(lf),
                         "one list, two digests: the approval would never "
                         "confirm")
        self.assertEqual(approval.findings_lines(crlf), lines,
                         "a CRLF host gave every finding a trailing CR")
        self.assertEqual(approval.findings_lines(lf), lines)


if __name__ == "__main__":
    unittest.main()
