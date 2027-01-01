#!/usr/bin/env python3
"""AUT-1#2 (R9) at the hard merge hook: the register the hook itself reads lets
exactly the named merge through, and the same grant passes no second merge.

The audit (recut rc-2) found the hook's own grant untested: the node handed the
register to `bar_evaluator.evaluate` and `bar.approval.approve_one` itself, so
dropping it where the hook hands it in (`gov/bar_hook.py`, `_one`: the `bar`
document's `grant_register`) left every assigned node green.

So the node is `bar_hook.build(...).tick()` -- the shipped hook, over the bed's
real host, store and register -- and nothing in the test passes a register to
either act. The grant is a row in the store the hook opens; the merge it names is
approved once and sent once; a second merge (another request) under the same
grant is refused with nothing sent.
"""
import json
import sys
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

_HERE = Path(__file__).resolve().parent
if str(_HERE) not in sys.path:
    sys.path.insert(0, str(_HERE))

import test_bar_b  # noqa: E402  (its own paths: core, the package, bar/)
import interfaces as ifc  # noqa: E402

REPO = "org/name"
HEAD = test_bar_b.HEAD


def _stamp(seconds=3600):
    moment = datetime.now(timezone.utc) + timedelta(seconds=seconds)
    return moment.strftime("%Y-%m-%dT%H:%M:%S")


class Bed(test_bar_b.Base):
    """Two requests at one head, one scope ruling, and one merge grant."""

    def ruling(self, text="SCOPE DEMO-1: docs/**"):
        import ledger
        self.bed.conn.execute(
            "INSERT INTO rulings(id, kind, text, text_hash, source_id, "
            "author_kind, verbatim, created_at) VALUES(?,?,?,?,?,?,?,?)",
            ("R-scope-1", "scope", text, ledger.text_hash(text),
             "github:comment:12", "owner", 1, "2026-12-24T10:00:00"))
        self.bed.conn.commit()

    def project(self):
        """The project config the bar reads its tickets from (selection only)."""
        body = json.loads(json.dumps(test_bar_b.TierRules.CONFIG))
        body["selection"] = {"keys": ["DEMO-1"]}
        path = self.bed.roots.tmp / "project.json"
        path.write_text(json.dumps(body), encoding="utf-8", newline="\n")
        import project_config
        project_config.load(str(path))
        return str(path)

    def host(self, numbers):
        """The host's own requests: two at one head, outside the ruled scope."""
        host = test_bar_b.PipelineHost(
            [test_bar_b.real.Pr(number, HEAD) for number in numbers],
            {HEAD: (test_bar_b.a_green_run(),)},
            settings={"integration/s2": test_bar_b.SPRINT_SETTINGS,
                      "main": test_bar_b.MAIN_SETTINGS})
        host.trees[HEAD] = "tree-head"
        host.changed = ("vendor/lib.py", "src.py")
        host.check["message"] = ("a change\nTier: T1\nData: repo_code\n"
                                 "Undo: <=2\n\nDEMO-1")
        host.repo = REPO
        return host

    def merge_grant(self, number=1, head=HEAD, expires=None):
        import grant_register
        import ledger as ledger_module
        register = grant_register.AuthorityRegister(
            ledger_module.Ledger(conn=self.bed.conn))
        made = register.record_grant(ifc.Grant(
            grant_id="G-merge", scope="merge:%s#%s@%s" % (REPO, number, head),
            state="pending", source_id="github:comment:1",
            source_kind="owner_comment", expires_at=expires or _stamp()))
        register.activate_grant(made.grant_id)
        return made

    def start(self, host):
        self.ruling()
        self.bed.receipt("tree-head")
        return self.fresh(host)

    def fresh(self, host):
        """One more hook over the same store and state: the one after a restart."""
        body = self.bed.config(host)[0]["bar"]
        body["db"] = str(self.bed.roots.db)
        body["project"] = self.project()
        return self.hook(host, body)

    def grant_row(self):
        return self.bed.conn.execute(
            "SELECT consumed_at, action_id, state FROM grants WHERE id='G-merge'"
        ).fetchone()

    def sent(self, host, number):
        return [one for one in host.writes
                if one[0] == "approve" and int(one[1]) == int(number)]


class Merge(Bed):
    """The named merge's admission, read from the hook's own answer."""

    def test_the_hook_passes_the_merge_on_the_grant_it_reads(self):
        """Red: the hook hands no register to the reader it calls."""
        self.merge_grant()
        host = self.host((1,))
        one = self.answer(self.start(host).tick())
        self.assertTrue(one["approved"], one)
        self.assertEqual((one.get("grant") or {}).get("grant_id"), "G-merge",
                         one)
        self.assertEqual(len(self.sent(host, 1)), 1, host.writes)
        spent = self.grant_row()
        self.assertIsNotNone(spent[0], "the grant was not spent by the hook")
        self.assertEqual(spent[1], "bvh:bar-approve:1:%s" % HEAD, spent)

    def test_the_same_grant_passes_no_second_merge(self):
        """Red: the grant named for one request carries the request beside it."""
        self.merge_grant(number=1)
        host = self.host((1, 2))
        answers = dict((entry["number"], entry)
                       for entry in self.start(host).tick()["prs"])
        self.assertTrue(answers[1]["approved"], answers[1])
        second = answers[2]
        self.assertFalse(second["approved"], second)
        self.assertEqual(second["codes"], ["scope_outside"], second)
        self.assertEqual(self.sent(host, 2), [], host.writes)
        self.assertEqual(self.grant_row()[1],
                         "bvh:bar-approve:1:%s" % HEAD,
                         "the grant was spent by a request it does not name")
        # a hook built after a restart: the same head stands on its spent
        # grant, nothing is sent twice, and nothing is withdrawn
        after = self.answer(self.fresh(host).tick())
        self.assertTrue(after["approved"], after)
        self.assertEqual(after["stale_revoked"], [], after)
        self.assertEqual(len(self.sent(host, 1)), 1, host.writes)


if __name__ == "__main__":
    unittest.main()
