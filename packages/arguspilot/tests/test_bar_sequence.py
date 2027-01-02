#!/usr/bin/env python3
"""LED-4: one head, two full turns of the bar's vote -- each act sent once.

A key is one act. The approval's occasion is 1 + the withdrawals the store has
confirmed at that head, the withdrawal's is 1 + the approvals, so the sequence
approve -> revoke -> a new grant -> approve -> revoke posts four acts under four
keys; a repeat of the same act (another tick with nothing moved) is its own key
again, the writer answers CONFIRMED with the stored result and sends nothing,
and an unsettled one is settled by the key's look-up.

Every step is driven through the shipped hook (`bar_hook.Hook.tick`) with the
**real writer**, and after each step the platform's own state is compared with
the record: exactly the one approval, or none, at the evaluated head.
"""

import json
import sys
import unittest
from pathlib import Path

_HERE = Path(__file__).resolve().parent
if str(_HERE) not in sys.path:
    sys.path.insert(0, str(_HERE))

import bar_paths  # noqa: E402,F401  (puts the package on the path first)
import gov_kit  # noqa: E402
import interfaces as ifc  # noqa: E402
import test_bar_b as bar_b  # noqa: E402

HEAD = "a" * 40
TICKET = "DEMO-1"
POLICY = {"scan": "secret-engine/v1", "fail_closed": True}


class Sequence(bar_b.Base):
    """One bed, one hook kept across ticks, one real writer."""

    def setUp(self):
        super().setUp()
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
            ledger_module.Ledger(conn=self.bed.conn))
        register.record_ruling(ifc.Ruling(
            ruling_id="R-scope-1", kind="scope",
            text="SCOPE %s: %s" % (ticket, paths), text_hash="",
            source_id=source, author_kind="owner", verbatim=True,
            created_at="2026-12-24T10:00:00"))

    def project(self):
        body = json.loads(json.dumps(bar_b.TierRules.CONFIG))
        body["selection"] = {"keys": [TICKET]}
        path = self.bed.roots.tmp / "project.json"
        path.write_text(json.dumps(body), encoding="utf-8", newline="\n")
        import project_config
        project_config.load(str(path))
        return str(path)

    def grant(self, grant_id):
        import grant_register
        import ledger as ledger_module
        register = grant_register.AuthorityRegister(
            ledger_module.Ledger(conn=self.bed.conn))
        made = register.record_grant(ifc.Grant(
            grant_id=grant_id, scope=TICKET, state="pending",
            source_id="jira:comment:9%02d" % (len(grant_id) + ord(grant_id[-1])),
            source_kind="owner_comment", expires_at="2999-01-01T00:00:00"))
        return register.activate_grant(made.grant_id)

    def end(self, grant_id):
        import grant_register
        import ledger as ledger_module
        register = grant_register.AuthorityRegister(
            ledger_module.Ledger(conn=self.bed.conn))
        return register.revoke_grant(grant_id, "the owner withdrew it",
                                     "jira:comment:100")

    def hook_over(self, host):
        import bar_hook
        import outbound_gate
        import remote_writes
        import lease_store
        db = str(self.bed.roots.db)
        body = self.bed.config(host)[0]["bar"]
        body.update({"db": db, "project": self.project(), "settle": 30,
                     "account": "gov-bot", "bases": ["integration/s2"],
                     "refs": ["integration/s2"],
                     "expected": {"integration/s2":
                                  {"required_approvals": "present"}},
                     "accounts": {"agent": ["agent-bot"],
                                  "owner": ["owner-acct"],
                                  "governor": ["gov-bot"]}})
        gate = outbound_gate.OutboundGate(conn=self.bed.conn, lane="governor",
                                          policy=POLICY)
        writer = remote_writes.RemoteWriter(
            db, lane="governor", policy=POLICY, repo="example/repo", gate=gate,
            settle_seconds=30, clock=lambda: 1000.0, sleep=lambda _s: None,
            lease_store=lease_store.LeaseStore(db))
        hook = bar_hook.build({"bar": body}, host=host, conn=self.bed.conn,
                              ledger=self.bed.conn, writer=writer, gate=gate,
                              page=self.page, posted=self.posted,
                              state_root=str(self.bed.roots.state))
        return hook, writer

    def one(self, hook, number=1):
        report = hook.tick()
        return dict((item["number"], item) for item in report["prs"])[number]

    # -- the two host doubles ---------------------------------------------
    def bar_real_host(self):
        host = bar_b.host_for(("docs/ONBOARDING.md",))
        host.check["message"] = TICKET + ": the change"
        return host

    def platform_approvals(self, host):
        return sorted(int(number) for number in
                      {value[0] for value in host.approved.values()})

    def writes(self, host):
        return [one[0] for one in host.writes]


class BarReal(Sequence):
    """The bar's own double (`test_gov_bar_real.FakeHost`)."""

    def test_the_platform_and_the_record_agree_at_every_step(self):
        self.bed.receipt("tree-head")
        host = self.bar_real_host()
        hook, writer = self.hook_over(host)
        g1 = self.grant("G-1")

        first = self.one(hook)
        self.assertTrue(first["approved"], first)
        self.assertEqual(self.platform_approvals(host), [1], host.approved)
        self.assertEqual(self.writes(host), ["approve"], host.writes)

        # another tick with nothing moved: the same act, and no second write
        again = self.one(hook)
        self.assertTrue(again["approved"], again)
        self.assertEqual(self.writes(host), ["approve"], host.writes)

        self.end(g1.grant_id)
        report = hook.tick()
        # the withdrawal lands after the PR loop of the same tick: the record's
        # own row says so, and the platform and the record agree at its end
        self.assertEqual([row["code"] for row in report["reliance_revoked"]],
                         ["grant_expired"], report["reliance_revoked"])
        self.assertEqual([one["state"] for one in
                          report["reliance_revoked"][0]["stale_revoked"]],
                         ["revoked"], report["reliance_revoked"])
        self.assertEqual(self.platform_approvals(host), [], host.approved)
        self.assertEqual(self.writes(host), ["approve", "revoke"], host.writes)

        g2 = self.grant("G-2")
        third = self.one(hook)
        self.assertTrue(third["approved"], third)
        self.assertEqual(self.platform_approvals(host), [1], host.approved)
        self.assertEqual(self.writes(host), ["approve", "revoke", "approve"],
                         host.writes)

        self.end(g2.grant_id)
        report = hook.tick()
        self.assertEqual([row["code"] for row in report["reliance_revoked"]],
                         ["grant_expired"], report["reliance_revoked"])
        self.assertEqual(self.platform_approvals(host), [], host.approved)
        self.assertEqual(self.writes(host),
                         ["approve", "revoke", "approve", "revoke"],
                         host.writes)
        # one key per act: two approvals, two withdrawals
        keys = sorted(one.key for one in writer.intents("CONFIRMED"))
        self.assertEqual(len(keys), 4, keys)


if __name__ == "__main__":
    unittest.main()
