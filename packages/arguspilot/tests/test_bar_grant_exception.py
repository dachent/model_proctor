#!/usr/bin/env python3
"""AUT-1#2: a scoped, unexpired grant lets exactly one named merge through, once.

The bar reads the grant (`bar_evaluator.evaluate` → `grant_exception`) and the
approval write spends it (`bar.approval.approve_one`), before anything is sent.
Only `paths_unruled` and `scope_outside` are exceptable; the grant names the
repository, the pull request and the full head; a spent grant passes the act it
was spent for and no other.

A real `core/grant_register.py` on a temporary ledger; public functions only.
"""
import datetime
import os
import sys
import tempfile
import unittest
from pathlib import Path

_HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(_HERE))

from _support import PKG, REPO_ROOT  # noqa: E402

sys.path.insert(0, str(REPO_ROOT / "core"))
sys.path.insert(0, str(PKG))
sys.path.insert(0, str(PKG / "bar"))

import contract_suite as suite  # noqa: E402
import grant_register as register_module  # noqa: E402
import interfaces as ifc  # noqa: E402
import ledger  # noqa: E402

import approval  # noqa: E402
import bar_evaluator as evaluator  # noqa: E402

NOW = "2032-02-02T00:00:00"
HEAD = "a" * 40
HEAD_2 = "b" * 40
REPO = "owner/project"


def utc(hours):
    moment = datetime.datetime.now(datetime.timezone.utc) \
        + datetime.timedelta(hours=hours)
    return moment.strftime("%Y-%m-%dT%H:%M:%S")


class Grant(object):
    """One live grant for one merge, on a real register over a temporary ledger."""

    def __init__(self, scope, expires_at=None, source_kind="owner_comment"):
        self.tmp = Path(tempfile.mkdtemp(prefix="bar-grant-"))
        store = ledger.Ledger.create(self.tmp / "control.db", at=NOW)
        self.addCleanup(store.close)
        suite.seed(store)
        self.register = register_module.AuthorityRegister(store)
        self.recorded = self.register.record_grant(ifc.Grant(
            grant_id="G-merge", scope=scope, state="active",
            source_id="github:comment:1", source_kind=source_kind,
            expires_at=expires_at))

    def addCleanup(self, *args):
        # unittest's cleanup is bound in setUp; this keeps the class usable
        import shutil
        self._cleanups = getattr(self, "_cleanups", [])
        self._cleanups.append((shutil.rmtree, (self.tmp,)))

    def tidy(self):
        import shutil
        for call, args in getattr(self, "_cleanups", []):
            call(*args, ignore_errors=True)


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="bar-grant-"))
        self.addCleanup(__import__("shutil").rmtree, self.tmp, ignore_errors=True)

    def register(self):
        store = ledger.Ledger.create(self.tmp / "control.db", at=NOW)
        self.addCleanup(store.close)
        suite.seed(store)
        return register_module.AuthorityRegister(store)

    def grant(self, register, scope, expires_at="2099-01-01T00:00:00"):
        # AUT-1: every grant is typed with an expiry; one with none carries
        # nothing (the expired case is spelled by the caller)
        return register.record_grant(ifc.Grant(
            grant_id="G-merge", scope=scope, state="active",
            source_id="github:comment:1", source_kind="owner_comment",
            expires_at=expires_at))

    def reasons(self, *codes):
        import refusal
        return [refusal.make(code, "the subject", "as the bar read it")
                for code in codes]

    def read(self, number=7, head=HEAD):
        import types
        return types.SimpleNamespace(
            pr=types.SimpleNamespace(number=number, head_sha=head,
                                     base_ref="integration/s1"),
            reasons=(), approvals=(), run=None)

    def scope(self, number=7, head=HEAD, repo=REPO):
        return evaluator.merge_scope(repo, self.read(number, head).pr)

    def verdict(self, grant):
        import types
        return types.SimpleNamespace(approved=True, grant=grant, codes=[],
                                     necessity="unknown", override=())


class Exception(Base):
    """What the bar reads: the closed list, the scope and the register."""

    def test_exactly_the_named_merge_is_approved_with_its_grant_named(self):
        register = self.register()
        grant = self.grant(register, self.scope())
        answer = evaluator.grant_exception(
            self.read(), {"grant_register": register,
                          "repository": REPO, "merge_scope": self.scope(),
                          "bases": ["integration/s1"]},
            self.reasons("paths_unruled", "scope_outside"))
        self.assertIsNotNone(answer)
        self.assertEqual(answer["grant_id"], grant.grant_id)
        self.assertEqual(answer["excepted"], ["paths_unruled", "scope_outside"])

    def test_another_pull_request_or_another_head_is_refused(self):
        register = self.register()
        self.grant(register, self.scope())
        for pr, head in ((8, HEAD), (7, HEAD_2)):
            answer = evaluator.grant_exception(
                self.read(pr, head), {"grant_register": register,
                                      "repository": REPO,
                                      "bases": ["integration/s1"]},
                self.reasons("paths_unruled"))
            self.assertIsNone(answer, (pr, head))

    def test_an_expired_grant_is_refused(self):
        register = self.register()
        self.grant(register, self.scope(), expires_at=utc(-1))
        answer = evaluator.grant_exception(
            self.read(), {"grant_register": register, "repository": REPO,
                          "bases": ["integration/s1"]},
            self.reasons("paths_unruled"))
        self.assertIsNone(answer)

    def test_red_ci_beside_the_exceptable_code_refuses_and_leaves_the_grant(self):
        register = self.register()
        grant = self.grant(register, self.scope())
        answer = evaluator.grant_exception(
            self.read(), {"grant_register": register, "repository": REPO,
                          "bases": ["integration/s1"]},
            self.reasons("paths_unruled", "run_not_success"))
        self.assertIsNone(answer)
        self.assertIsNone(register.grant(grant.grant_id).consumed_at,
                          "the grant is not spent by a refused read")

    def test_no_register_is_no_exception(self):
        self.assertIsNone(evaluator.grant_exception(
            self.read(), {"repository": REPO}, self.reasons("paths_unruled")))

    def test_an_agent_written_grant_is_refused_by_the_register(self):
        register = self.register()
        with self.assertRaises(ifc.InterfaceRefused) as caught:
            register.record_grant(ifc.Grant(
                grant_id="G-agent", scope=self.scope(), state="active",
                source_id="github:comment:1", source_kind="transcript_call"))
        self.assertIn(caught.exception.code,
                      (ifc.GRANT_MISSING, ifc.SCHEMA_REFUSED,
                       ifc.ARGUMENT_MISSING))


class Spend(Base):
    """The approval write: spent once, before the send, and never for a second merge."""

    def bed(self):
        import test_bar_approval
        return test_bar_approval.Bed(self)

    def test_the_named_merge_is_sent_once_and_the_grant_is_spent(self):
        bed = self.bed()
        read = bed.read()
        register = self.register()
        scope = evaluator.merge_scope(self.repo(), read.pr)
        grant = self.grant(register, scope)
        named = {"grant_id": grant.grant_id, "scope": grant.scope,
                 "excepted": ["paths_unruled"]}
        outcome = approval.approve_one(
            bed.gated, read, self.verdict(named), writer=bed.writer,
            outcome_path=bed.outcome, settle=30, grant_register=register,
            bases=["integration/s1"])
        held = register.grant(grant.grant_id)
        self.assertIsNotNone(held.consumed_at, outcome)
        self.assertEqual(held.action_id, outcome.key)
        self.assertEqual(outcome.wrote, True, outcome)

    def test_a_crash_after_the_spend_lets_the_same_act_on_and_no_second_merge(self):
        bed = self.bed()
        read = bed.read()
        register = self.register()
        grant = self.grant(register, evaluator.merge_scope(self.repo(), read.pr))
        named = {"grant_id": grant.grant_id, "scope": grant.scope,
                 "excepted": ["paths_unruled"]}
        first = approval.approve_one(bed.gated, read, self.verdict(named),
                                     writer=bed.writer, outcome_path=None,
                                     settle=30, grant_register=register,
                                     bases=["integration/s1"])
        self.assertTrue(first.wrote, first)
        # the crash was after the spend and before the answer: the same act runs
        # again under its own key and the host's look-up settles it
        again = approval.approve_one(bed.gated, read, self.verdict(named),
                                     writer=bed.writer, outcome_path=None,
                                     settle=30, grant_register=register,
                                     bases=["integration/s1"])
        self.assertEqual(again.state, "already", again)
        self.assertNotIn("grant_consumed", [one.code for one in again.reasons])
        # another merge, at another head, may not: the grant is spent for one act
        import types
        moved = types.SimpleNamespace(
            pr=types.SimpleNamespace(number=read.pr.number,
                                     head_sha="c" * 40,
                                     base_ref="integration/s1",
                                     state=read.pr.state,
                                     base_sha=read.pr.base_sha,
                                     approvals=read.pr.approvals,
                                     mergeable=read.pr.mergeable),
            reasons=(), approvals=read.approvals, run=read.run)
        other = approval.approve_one(bed.gated, moved, self.verdict(named),
                                     writer=bed.writer, outcome_path=None,
                                     settle=30, grant_register=register,
                                     bases=["integration/s1"])
        self.assertIn("grant_consumed", [one.code for one in other.reasons])
        self.assertFalse(other.wrote, other)

    def test_no_register_refuses_and_sends_nothing(self):
        bed = self.bed()
        read = bed.read()
        before = len(list(bed.host.approvals.get(read.pr.number, {})))
        outcome = approval.approve_one(
            bed.gated, read,
            self.verdict({"grant_id": "G-merge", "excepted": ["paths_unruled"]}),
            writer=bed.writer, outcome_path=bed.outcome, settle=30)
        self.assertEqual(len(list(bed.host.approvals.get(read.pr.number, {}))),
                         before, "nothing was sent")
        self.assertIn("grant_unread", [one.code for one in outcome.reasons])

    def repo(self):
        import test_bar_approval as bar
        return bar.fake.REPO


def types_verdict(grant):
    import types
    return types.SimpleNamespace(approved=True, grant=grant, codes=[],
                                 necessity="unknown", override=())


class Overwrite(unittest.TestCase):
    """`grant_exception` is the function `evaluate` calls: its call site is named here."""

    def test_evaluate_calls_it(self):
        import inspect
        source = inspect.getsource(evaluator.evaluate)
        self.assertIn("grant_exception(", source)
        self.assertIn("except", source)


if __name__ == "__main__":
    unittest.main()
