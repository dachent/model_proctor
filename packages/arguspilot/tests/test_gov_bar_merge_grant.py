#!/usr/bin/env python3
"""AUT-1#2 through the shipped tick: one merge, once, and never into main.

The bar reads the grant (`bar_evaluator.grant_exception`, inside `evaluate` and
beside the hook's own scope check) and the approval write spends it. A grant
this act already spent carries the head on the next tick; a revoked one
withdraws the approval; a second merge, another head and a pull request into
main are refused; a send that raises after the spend is finished by a NEW hook.

Driven through `bar_hook.Hook.tick` over the bar's own doubles (`test_bar_b`).
"""
import json
import sys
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
import test_bar_b  # noqa: E402

REPO = "org/name"


def _stamp(seconds=3600):
    moment = datetime.now(timezone.utc) + timedelta(seconds=seconds)
    return moment.strftime("%Y-%m-%dT%H:%M:%S")


class Bed(test_bar_b.Base):
    """A path outside the ruled scope (`scope_outside`) and one merge grant.

    Its own helpers rather than `Scope`'s: the counter refuses a base two steps
    away in another file (`count_undecidable`), and these are three methods.
    """

    def project(self, keys=("DEMO-1",)):
        import json as _json
        import project_config
        body = _json.loads(_json.dumps(test_bar_b.TierRules.CONFIG))
        body["selection"] = {"keys": list(keys)}
        path = self.bed.roots.tmp / "project.json"
        path.write_text(_json.dumps(body), encoding="utf-8", newline="\n")
        project_config.load(str(path))
        return str(path)

    def ruling(self, text="SCOPE DEMO-1: docs/**",
               source="github:comment:12", ruling_id="R-scope-1"):
        import ledger
        self.bed.conn.execute(
            "INSERT INTO rulings(id, kind, text, text_hash, source_id, "
            "author_kind, verbatim, created_at) VALUES(?,?,?,?,?,?,?,?)",
            (ruling_id, "scope", text, ledger.text_hash(text), source, "owner",
             1, "2026-12-24T10:00:00"))
        self.bed.conn.commit()

    def host(self, changed):
        host = test_bar_b.PipelineHost(
            [test_bar_b.real.Pr(1, test_bar_b.HEAD)],
            {test_bar_b.HEAD: (test_bar_b.a_green_run(),)},
            settings={"integration/s2": test_bar_b.SPRINT_SETTINGS,
                      "main": test_bar_b.MAIN_SETTINGS})
        host.trees[test_bar_b.HEAD] = "tree-head"
        host.changed = tuple(changed)
        host.check["message"] = ("a change\nTier: T1\nData: repo_code\n"
                                 "Undo: <=2\n\nDEMO-1")
        host.repo = REPO
        return host

    def merge_grant(self, grant_id="G-merge", head=test_bar_b.HEAD, number=1,
                    expires=None):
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

    def start(self, writer=None):
        self.ruling()
        self.scope_host = self.host(("vendor/lib.py", "src.py"))
        self.bed.receipt("tree-head")
        return self.fresh(writer=writer)

    def fresh(self, writer=None):
        body = self.bed.config(self.scope_host)[0]["bar"]
        body["db"] = str(self.bed.roots.db)
        body["project"] = self.project()
        return self.hook(self.scope_host, body, writer=writer)

    def grant_row(self):
        return self.bed.conn.execute(
            "SELECT consumed_at, action_id, state FROM grants WHERE id='G-merge'"
        ).fetchone()


class Broken(object):
    """A writer whose send raises: the grant is spent, nothing is sent."""

    def __init__(self):
        self.sent = []

    def send(self, host, call, **kwargs):
        self.sent.append(kwargs.get("key"))
        raise ifc.InterfaceRefused("RemoteWriter", "send",
                                   ifc.ADAPTER_REFUSED, "the send did not answer")


class Once(Bed):
    def test_tick_one_approves_on_the_grant_and_names_it(self):
        self.merge_grant()
        one = self.answer(self.start().tick())
        self.assertTrue(one["approved"], one)
        self.assertEqual(one["grant"]["grant_id"], "G-merge", one)
        self.assertEqual(one["grant"]["excepted"], ["scope_outside"], one)

    def test_tick_two_stands_and_withdraws_nothing(self):
        self.merge_grant()
        hook = self.start()
        self.assertTrue(self.answer(hook.tick())["approved"])
        second = self.answer(hook.tick())
        self.assertTrue(second["approved"], second)
        self.assertEqual(second["stale_revoked"], [], second)
        self.assertNotIn("grant_consumed", second["codes"], second)
        spent = self.grant_row()
        self.assertIsNotNone(spent[0], "the grant was spent once")
        self.assertEqual(spent[1], "bvh:bar-approve:1:%s" % test_bar_b.HEAD)

    def test_a_send_that_raises_after_the_spend_is_finished_by_a_new_hook(self):
        self.merge_grant()
        broken = Broken()
        first = self.answer(self.start(writer=broken).tick())
        self.assertEqual(broken.sent, ["bvh:bar-approve:1:%s" % test_bar_b.HEAD])
        self.assertFalse(first["approved"] and first["attempt"]
                         and first["attempt"].get("wrote"), first)
        spent = self.grant_row()
        self.assertIsNotNone(spent[0], "the grant is spent")
        self.assertEqual(self.scope_host.approved, {}, "nothing was sent")
        second = self.answer(self.fresh().tick())
        self.assertTrue(second["approved"], second)
        self.assertEqual(second["attempt"]["state"], "approved", second)

    def test_a_revoked_grant_withdraws_the_approval(self):
        grant = self.merge_grant()
        hook = self.start()
        self.assertTrue(self.answer(hook.tick())["approved"])
        self.assertTrue(self.scope_host.approved, "the approval landed")
        import grant_register
        import ledger as ledger_module
        register = grant_register.AuthorityRegister(
            ledger_module.Ledger(conn=self.bed.conn))
        register.revoke_grant(grant.grant_id, "the owner withdrew it",
                              "github:comment:9")
        second = self.answer(self.fresh().tick())
        self.assertFalse(second["approved"], second)
        self.assertNotIn("grant", second, second)
        self.assertEqual(self.scope_host.approved, {},
                         "an approval stood after its grant was revoked")

    def test_another_head_is_refused(self):
        self.merge_grant(head=test_bar_b.HEAD)
        self.scope_host = self.host(("vendor/lib.py", "src.py"))
        moved = test_bar_b.HEAD[:-1] + ("b" if test_bar_b.HEAD[-1] != "b" else "c")
        self.scope_host.prs[1].head_sha = moved
        self.bed.receipt("tree-head")
        one = self.answer(self.fresh().tick())
        self.assertFalse(one["approved"], one)
        self.assertNotIn("grant", one, one)

    def test_a_withdrawn_scope_is_not_excepted(self):
        """Only `scope_outside` is on the closed list: a withdrawal refuses."""
        self.merge_grant()
        self.ruling(text="SCOPE DEMO-1: docs/**")
        self.bed.conn.execute(
            "INSERT INTO rulings(id, kind, text, text_hash, source_id, "
            "author_kind, verbatim, created_at) VALUES(?,?,?,?,?,?,?,?)",
            ("R-withdraw", "scope", "WITHDRAW SCOPE DEMO-1", "h" * 64,
             "github:comment:13", "owner", 1, "2026-12-25T10:00:00"))
        self.bed.conn.commit()
        self.scope_host = self.host(("vendor/lib.py", "src.py"))
        self.bed.receipt("tree-head")
        one = self.answer(self.fresh().tick())
        self.assertFalse(one["approved"], one)
        self.assertIn("scope_withdrawn", one["codes"], one)
        self.assertNotIn("grant", one, one)

    def test_a_pull_request_into_main_takes_no_exception(self):
        self.merge_grant(number=1, head=test_bar_b.HEAD)
        host = test_bar_b.host_for(("vendor/lib.py", "src.py"), base="main")
        host.repo = REPO
        self.bed.receipt("tree-head")
        report = self.tick(host, project=self.project())
        self.assertNotIn("\"grant\"", json.dumps(report),
                         "a pull request into main took an exception")


if __name__ == "__main__":
    unittest.main()
