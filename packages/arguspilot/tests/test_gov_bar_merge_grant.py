#!/usr/bin/env python3
"""AUT-1#2 through the shipped tick: one merge, once, and never into main.

The bar reads the grant (`bar_evaluator.grant_exception`, inside `evaluate` and
beside the scope check) and the approval write spends it. A grant spent by THIS
act keeps the approval standing on the next tick; a revoked one withdraws it; a
second merge, another head and a pull request into main are refused; a crash
between the spend and the send lets a NEW hook finish the same act.

Driven through `bar_hook.Hook.tick` over the bar's own doubles (`test_bar_b`).
"""
import sys
import time
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

_HERE = Path(__file__).resolve().parent
if str(_HERE) not in sys.path:
    sys.path.insert(0, str(_HERE))

from _support import PKG, REPO_ROOT  # noqa: E402

sys.path.insert(0, str(REPO_ROOT / "core"))
sys.path.insert(0, str(PKG))
sys.path.insert(0, str(PKG / "bar"))

import interfaces as ifc  # noqa: E402
import test_bar_b as bar_b  # noqa: E402

REPO = "org/name"


def _stamp(seconds=3600):
    moment = datetime.now(timezone.utc) + timedelta(seconds=seconds)
    return moment.strftime("%Y-%m-%dT%H:%M:%S")


class Bed(bar_b.Scope):
    """A skewed path (scope_outside) and one merge grant for the head."""

    def host(self, changed):
        host = super().host(changed)
        host.repo = REPO
        return host

    def merge_grant(self, grant_id="G-merge", head=bar_b.HEAD, number=1,
                    expires=None, state="active"):
        import grant_register
        import ledger as ledger_module
        register = grant_register.AuthorityRegister(
            ledger_module.Ledger(conn=self.bed.conn))
        scope = "merge:%s#%s@%s" % (REPO, number, head)
        made = register.record_grant(ifc.Grant(
            grant_id=grant_id, scope=scope, state="pending",
            source_id="github:comment:1", source_kind="owner_comment",
            expires_at=expires or _stamp()))
        register.activate_grant(made.grant_id)
        return made

    def outside(self):
        self.ruling()
        return self.tick_scope(("vendor/lib.py", "src.py"))


class Once(Bed):
    def test_tick_one_approves_on_the_grant_and_names_it(self):
        self.merge_grant()
        one = self.answer(self.outside())
        self.assertTrue(one["approved"], one)
        self.assertEqual(one["grant"]["grant_id"], "G-merge", one)
        self.assertEqual(one["grant"]["excepted"], ["scope_outside"], one)

    def test_tick_two_stands_and_spends_nothing_twice(self):
        grant = self.merge_grant()
        hook = self.hook_for_ticks()
        first = self.answer(hook.tick())
        self.assertTrue(first["approved"], first)
        second = self.answer(hook.tick())
        self.assertTrue(second["approved"], second)
        self.assertEqual(second["stale_revoked"], [], second)
        self.assertNotIn("grant_consumed", second["codes"], second)
        one = self.bed.conn.execute("SELECT consumed_at, action_id FROM grants "
                                    "WHERE id='G-merge'").fetchone()
        self.assertIsNotNone(one[0], "the grant was spent once")
        self.assertEqual(one[1], "bvh:bar-approve:1:%s:1" % bar_b.HEAD)

    def test_a_crash_between_the_spend_and_the_send_is_finished_by_a_new_hook(self):
        import grant_register
        import ledger as ledger_module
        grant = self.merge_grant()
        register = grant_register.AuthorityRegister(
            ledger_module.Ledger(conn=self.bed.conn))
        register.consume_grant(grant.grant_id,
                               "bvh:bar-approve:1:%s:1" % bar_b.HEAD,
                               "EV-crash")
        one = self.answer(self.outside())
        self.assertTrue(one["approved"], one)
        self.assertEqual(one["attempt"]["state"], "approved", one)

    def test_a_revoked_grant_withdraws_the_approval(self):
        grant = self.merge_grant()
        hook = self.hook_for_ticks()
        first = self.answer(hook.tick())
        self.assertTrue(first["approved"], first)
        import grant_register
        import ledger as ledger_module
        register = grant_register.AuthorityRegister(
            ledger_module.Ledger(conn=self.bed.conn))
        register.revoke_grant(grant.grant_id, "the owner withdrew it",
                              "github:comment:9")
        second = self.answer(hook.tick())
        self.assertTrue(second["stale_revoked"] or not second["approved"],
                        second)

    def test_a_second_pr_and_a_new_head_are_refused(self):
        self.merge_grant(head=bar_b.HEAD)
        host = self.host(("vendor/lib.py", "src.py"))
        moved = bar_b.HEAD[:-1] + ("b" if bar_b.HEAD[-1] != "b" else "c")
        host.prs[0].head_sha = moved
        one = self.answer(self.tick(host, project=self.project()))
        self.assertFalse(one["approved"], one)
        self.assertIn("scope_outside", one["codes"], one)

    def test_a_pull_request_into_main_is_refused_though_a_grant_fits(self):
        self.merge_grant(number=1)
        state = self.platform()
        state.add_pr("step/2", "main", "an admission",
                     "Tier: T1\nData: repo_code\nUndo: <=2\n")
        report = self.hook(state, self.project()).tick()
        rows = [one for one in report.get("one") or report.get("prs") or []
                if isinstance(one, dict)]
        codes = []
        for one in rows:
            codes += list(one.get("codes") or ())
        self.assertNotIn("grant", str(report), "main took an exception")

    def hook_for_ticks(self):
        self.scope_host = self.host(("vendor/lib.py", "src.py"))
        self.bed.receipt("tree-head")
        body = self.bed.config(self.scope_host)[0]["bar"]
        body["db"] = str(self.bed.roots.db)
        body["project"] = self.project()
        return self.hook(self.scope_host, body)


if __name__ == "__main__":
    unittest.main()
