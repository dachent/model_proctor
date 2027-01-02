#!/usr/bin/env python3
"""MRG-4: an approval that relied on an expired grant is revoked by the tick.

The plan's sentence is one clause — "when a grant expires, an approval that
relied on it is revoked" — and train 8 found no carrier for it: the register's
`expire_grants` ended the grant, `drift.Reader.tick(expiring=...)` could revoke,
and nothing joined the two. The hook now records, at the approval, the live typed
grant for merging the head's ticket (`_merge_grants`), and the tick that ends
that grant withdraws the approval with `grant_expired`.

Driven through the shipped `bar_hook.Hook.tick` over the real store and the fake
code host the other bar tests use:

  * a live merge grant: the approval is written and the reliance recorded;
  * the same grant past its expiry: the register ends it, the approval is gone
    from the host with `grant_expired`, and the next tick does not give it again;
  * a grant still in force, and an approval under no grant: nothing is revoked.

Run: python -m unittest discover -s packages/arguspilot/tests -p "test_gov_bar_grant_expiry.py" -v
"""
import json
import sys
import time
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

_HERE = Path(__file__).resolve().parent
if str(_HERE) not in sys.path:
    sys.path.insert(0, str(_HERE))

import gov_kit  # noqa: E402
import interfaces as ifc  # noqa: E402
import test_bar_b as bar_b  # noqa: E402

TICKET = "DEMO-1"


def _stamp(seconds=6):
    moment = datetime.now(timezone.utc) + timedelta(seconds=seconds)
    return moment.strftime("%Y-%m-%dT%H:%M:%S")


class Bed(bar_b.Base):
    """One bed, one hook kept across ticks, one grant for the head's ticket."""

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

    def project(self, keys=(TICKET,)):
        body = json.loads(json.dumps(bar_b.TierRules.CONFIG))
        body["selection"] = {"keys": list(keys)}
        path = self.bed.roots.tmp / "project.json"
        path.write_text(json.dumps(body), encoding="utf-8", newline="\n")
        import project_config
        project_config.load(str(path))
        return str(path)

    def grant(self, grant_id="G-1", expires=None, scope=TICKET,
              source="jira:comment:7700"):
        import grant_register
        import ledger as ledger_module
        register = grant_register.AuthorityRegister(
            ledger_module.Ledger(conn=self.bed.conn))
        made = register.record_grant(ifc.Grant(
            grant_id=grant_id, scope=scope, state="pending",
            source_id=source, source_kind="owner_comment",
            expires_at=expires or _stamp()))
        register.activate_grant(made.grant_id)
        return made

    def hook_for(self, host):
        body = self.bed.config(host)[0]["bar"]
        body["db"] = str(self.bed.roots.db)
        body["project"] = self.project()
        return self.hook(host, body)

    def later_approval(self, head):
        """A CONFIRMED approval row of ours at `head`, as a later act leaves it."""
        self.bed.conn.execute(
            "INSERT INTO remote_write_intents(intent_id, key, kind, state, "
            "target, key_placement, body_hash, created_by, created_at) "
            "VALUES(?,?,?,?,?,?,?,?,?)",
            ("i-later", "bvh:bar-approve:1:%s:1" % head, "approval",
             "CONFIRMED", "1", "comment:last-line", "0" * 64,
             "the governor", "2026-12-26T00:00:00"))
        self.bed.conn.commit()

    def host(self):
        host = bar_b.host_for(("docs/ONBOARDING.md",))
        host.check["message"] = TICKET + ": the change"
        return host

class Expiry(Bed):
    """MRG-4: the grant's own expiry ends the approval it stood under."""

    def test_an_expired_merge_grant_revokes_the_approval(self):
        self.bed.receipt("tree-head")
        self.grant(expires=_stamp(6))
        host = self.host()
        hook = self.hook_for(host)
        report = hook.tick()
        one = self.answer(report)
        self.assertTrue(one["approved"], one)
        self.assertEqual(one["grants"], ["G-1"], one)
        self.assertEqual([value[0] for value in host.approved.values()], [1],
                         host.approved)
        time.sleep(7)
        report = hook.tick()
        self.assertEqual(report["expiry"]["ended"], ["G-1"], report["expiry"])
        self.assertEqual([row["code"] for row in report["reliance_revoked"]],
                         ["grant_expired"], report["reliance_revoked"])
        self.assertEqual([one["state"] for one in
                          report["reliance_revoked"][0]["stale_revoked"]],
                         ["revoked"], report["reliance_revoked"])
        self.assertEqual(host.approved, {},
                         "an approval stood after its grant expired")
        # the next tick does not give that head an approval again
        report = hook.tick()
        one = self.answer(report)
        self.assertFalse(one["approved"], one)
        self.assertIn("grant_expired", one["codes"], one)
        self.assertEqual(host.approved, {})

    def test_a_grant_in_force_and_an_approval_under_none_are_left_alone(self):
        self.bed.receipt("tree-head")
        self.grant(expires=_stamp(3600))
        host = self.host()
        hook = self.hook_for(host)
        report = hook.tick()
        one = self.answer(report)
        self.assertTrue(one["approved"], one)
        self.assertEqual(one["grants"], ["G-1"], one)
        report = hook.tick()
        self.assertEqual(report["expiry"]["ended"], [], report["expiry"])
        self.assertEqual(report["reliance_revoked"], [])
        self.assertEqual([value[0] for value in host.approved.values()], [1],
                         host.approved)

    def test_an_approval_with_no_merge_grant_is_not_revoked(self):
        self.bed.receipt("tree-head")
        self.grant(grant_id="G-other", scope="ticket:OTHER-1",
                   expires=_stamp(6))
        host = self.host()
        hook = self.hook_for(host)
        report = hook.tick()
        one = self.answer(report)
        self.assertTrue(one["approved"], one)
        self.assertNotIn("grants", one, one)
        time.sleep(7)
        report = hook.tick()
        self.assertEqual(report["expiry"]["ended"], ["G-other"],
                         report["expiry"])
        self.assertEqual(report["reliance_revoked"], [])
        self.assertEqual([value[0] for value in host.approved.values()], [1],
                         host.approved)


class Killed(Bed):
    """MRG-4: the revoke follows the register's state, so a lost tick loses nothing."""

    def approved_under(self, expires):
        self.bed.receipt("tree-head")
        self.grant(expires=expires)
        host = self.host()
        hook = self.hook_for(host)
        report = hook.tick()
        self.assertTrue(self.answer(report)["approved"], report)
        self.assertEqual([value[0] for value in host.approved.values()], [1],
                         host.approved)
        return host, hook

    def test_a_kill_between_the_expiry_and_the_revoke_loses_nothing(self):
        host, hook = self.approved_under(_stamp(6))
        time.sleep(7)
        # what the top of a tick does, and then the process dies before the
        # revoke and before the state file is written
        ended = hook._expire_grants()
        self.assertEqual(ended["ended"], ["G-1"], ended)
        report = hook.tick()
        self.assertEqual(report["expiry"]["ended"], [], report["expiry"])
        # the revoke is the register's state, not this tick's ending list
        self.assertEqual([row["code"] for row in report["reliance_revoked"]],
                         ["grant_expired"], report["reliance_revoked"])
        self.assertEqual([row["code"] for row in report["revokes"]],
                         ["grant_expired"], report["revokes"])
        self.assertEqual([one["state"] for one in
                          report["reliance_revoked"][0]["stale_revoked"]],
                         ["revoked"])
        self.assertEqual(host.approved, {}, "the approval outlived its grant")
        third = hook.tick()
        self.assertFalse(self.answer(third)["approved"], third)
        self.assertIn("grant_expired", self.answer(third)["codes"], third)
        self.assertEqual(host.approved, {})

    def test_a_kill_between_the_revoke_and_the_save_repeats_the_withdraw(self):
        host, hook = self.approved_under(_stamp(6))
        time.sleep(7)
        report = hook.tick()
        self.assertEqual([row["code"] for row in report["reliance_revoked"]],
                         ["grant_expired"], report["reliance_revoked"])
        self.assertEqual(host.approved, {})
        # the state file as it stood before that tick: the row still says the
        # reliance is open, although the host already showed the approval gone
        path = hook.state_path
        body = json.loads(Path(path).read_text(encoding="utf-8"))
        for row in body["bar"]["reliance"]:
            row[3] = False
        Path(path).write_text(json.dumps(body, sort_keys=True), encoding="utf-8",
                              newline="\n")
        again = self.hook_for(host)            # a restart reads that file
        report = again.tick()
        self.assertEqual([row["code"] for row in report["reliance_revoked"]],
                         ["grant_expired"], report["reliance_revoked"])
        self.assertEqual(host.approved, {}, "the retried withdraw left it standing")


class Unread(Bed):
    """MRG-4 R24: an unreadable register is its own code and withdraws nothing."""

    def orphan(self):
        """A grant event whose row is gone: the register refuses its grants."""
        import ledger as ledger_module
        store = ledger_module.Ledger(conn=self.bed.conn)
        store.append(self.bed.conn, ifc.Event(
            event_id="grant:G-gone:create:1", kind="grant", entity_type="grant",
            entity_id="G-gone", at="2026-12-26T00:00:00", state_from=None,
            state_to="pending",
            payload={"scope": TICKET, "source_id": "jira:comment:9",
                     "source_kind": "owner_comment",
                     "expires_at": "2999-01-01T00:00:00"}), 0)

    def test_the_register_s_own_code_and_no_withdrawal(self):
        self.bed.receipt("tree-head")
        self.grant(expires=_stamp(3600))
        host = self.host()
        hook = self.hook_for(host)
        report = hook.tick()
        self.assertTrue(self.answer(report)["approved"], report)
        self.orphan()
        time.sleep(7)
        report = hook.tick()
        one = self.answer(report)
        self.assertFalse(one["approved"], one)
        self.assertIn("schema_refused", one["codes"], one)
        self.assertNotIn("grant_expired", one["codes"], one)
        self.assertEqual(one["register"]["state"], "unread", one)
        self.assertEqual(host.approved,
                         {key: value for key, value in host.approved.items()},
                         host.approved)
        self.assertEqual([value[0] for value in host.approved.values()], [1],
                         "a read that failed withdrew the approval")


class Superseded(Bed):
    """S3-N7 r14: a withdrawal that meets a later approval of ours is finished.

    The answer is `superseded` (the ledger holds a later approval at the head the
    request now carries), so the reliance row must end there -- else the expired
    grant is tried again on every tick -- and the words must say the ledger is
    the evidence.
    """

    def later_approval(self, head):
        """A CONFIRMED approval row of ours at `head`, as a later act leaves it."""
        self.bed.conn.execute(
            "INSERT INTO remote_write_intents(intent_id, key, kind, state, "
            "target, key_placement, body_hash, created_by, created_at) "
            "VALUES(?,?,?,?,?,?,?,?,?)",
            ("i-later", "bvh:bar-approve:1:%s:1" % head, "approval",
             "CONFIRMED", "1", "comment:last-line", "0" * 64,
             "the governor", "2026-12-26T00:00:00"))
        self.bed.conn.commit()

    def hook_for(self, host):
        """The hook over a REAL writer: the ledger's own rows are the evidence a
        withdrawal consults, and this scene's ledger is the shipped one."""
        import lease_store
        import remote_writes
        body = self.bed.config(host)[0]["bar"]
        db = str(self.bed.roots.db)
        body["db"] = db
        body["project"] = self.project()
        writer = remote_writes.RemoteWriter(
            db, lane="s3/r14",
            policy={"scan": "secret-engine/v1", "fail_closed": True},
            repo="org/name", settle_seconds=30,
            lease_store=lease_store.LeaseStore(db))
        self.addCleanup(writer.close)
        return self.hook(host, body, writer=writer)

    def test_a_later_approval_makes_the_withdrawal_moot_and_ends_the_row(self):
        self.bed.receipt("tree-head")
        self.grant(expires=_stamp(6))
        host = self.host()
        hook = self.hook_for(host)
        self.assertTrue(self.answer(hook.tick())["approved"])
        # a push, and a later act of ours approving the new head
        host.prs[1].head_sha = bar_b.NEXT
        host.trees[bar_b.NEXT] = "tree-head"
        self.later_approval(bar_b.NEXT)
        time.sleep(7)
        report = hook.tick()
        rows = [row for row in report["reliance_revoked"] if row["number"] == 1]
        self.assertTrue(rows, report["reliance_revoked"])
        self.assertEqual([step["state"] for step in rows[0]["stale_revoked"]],
                         ["superseded"], rows)
        self.assertIn("the ledger holds a later approval at",
                      str(rows[0]["stale_revoked"][0]["reasons"]), rows)
        # a finished act: the next tick does not try the withdrawal again
        again = hook.tick()
        self.assertEqual([row for row in again["reliance_revoked"]
                          if row["number"] == 1], [],
                         again["reliance_revoked"])


class Refused(Bed):
    """r20 (2): a withdrawal the host refused is retried next tick, and the
    retry names its own entry instead of wiping the queue."""

    def test_a_refused_withdrawal_is_retried_and_lands(self):
        self.bed.receipt("tree-head")
        self.grant(expires=_stamp(6))
        host = self.host()
        hook = self.hook_for(host)
        self.assertTrue(self.answer(hook.tick())["approved"])
        host.check["revoke"] = True          # the host refuses the withdrawal
        time.sleep(7)
        report = hook.tick()                 # the grant ends; the withdrawal fails
        self.assertEqual([one["state"] for one in
                          report["reliance_revoked"][0]["stale_revoked"]],
                         ["revoke_failed"], report["reliance_revoked"])
        self.assertEqual([list(one)[:1] for one in hook.pending_revokes], [[1]],
                         hook.pending_revokes)
        host.check.pop("revoke")
        report = hook.tick()                 # the retry: it must run
        self.assertIsNone(report.get("refused"), report.get("refused"))
        self.assertEqual(host.approved, {},
                         "the refused withdrawal was never retried")
        self.assertEqual(hook.pending_revokes, [])

    def refused_then(self, host, hook):
        """Tick 1's withdrawal fails; leave the queue holding it."""
        host.check["revoke"] = True
        report = hook.tick()
        self.assertEqual([one["state"] for one in
                          report["reliance_revoked"][0]["stale_revoked"]],
                         ["revoke_failed"], report["reliance_revoked"])
        self.assertTrue(hook.pending_revokes, hook.pending_revokes)
        host.check.pop("revoke")

    def test_the_queue_holds_a_withdrawal_once_and_empties_when_it_lands(self):
        """S3-N7 (finding 4): each (number, head, code) is queued once, however
        many ticks fail, and the queue is empty once the withdrawal lands."""
        self.bed.receipt("tree-head")
        self.grant(expires=_stamp(6))
        host = self.host()
        hook = self.hook_for(host)
        self.assertTrue(self.answer(hook.tick())["approved"])
        host.check["revoke"] = True
        time.sleep(7)
        for tick in (1, 2, 3):
            report = hook.tick()
            self.assertIsNone(report.get("refused"), report.get("refused"))
            self.assertEqual(len(hook.pending_revokes), 1,
                             "tick %d queued %s" % (tick, hook.pending_revokes))
            self.assertEqual([list(one)[:1] for one in hook.pending_revokes],
                             [[1]], hook.pending_revokes)
        host.check.pop("revoke")
        hook.tick()                          # the withdrawal lands
        self.assertEqual(hook.pending_revokes, [],
                         "a stale entry survived the landing: %s"
                         % (hook.pending_revokes,))
        self.assertEqual(host.approved, {}, "the withdrawal never landed")

    def test_a_drift_that_raises_keeps_the_queue(self):
        """r23 (4): the queue is taken before drift, so a raise in drift does not
        wipe the withdrawal it was going to retry."""
        self.bed.receipt("tree-head")
        self.grant(expires=_stamp(6))
        host = self.host()
        hook = self.hook_for(host)
        self.assertTrue(self.answer(hook.tick())["approved"])
        time.sleep(7)
        self.refused_then(host, hook)
        real = hook.drift

        def broken(*args, **kwargs):
            raise RuntimeError("the drift cannot be read")

        hook.drift = broken
        report = hook.tick()
        self.assertIsNotNone(report.get("refused"), report)
        self.assertTrue(hook.pending_revokes,
                        "a raise in drift wiped the queue: %s"
                        % (hook.pending_revokes,))
        hook.drift = real
        hook.tick()
        self.assertEqual(host.approved, {},
                         "the queued withdrawal never landed")
        self.assertEqual(hook.pending_revokes, [])

    def test_a_raise_in_one_retry_keeps_the_ones_after_it_queued(self):
        """r24: a raise inside one of the tick's own retries stops the loop but
        keeps that retry and every one after it queued."""
        self.bed.receipt("tree-head")
        self.grant(expires=_stamp(6))
        host = self.host()
        hook = self.hook_for(host)
        self.assertTrue(self.answer(hook.tick())["approved"])
        time.sleep(7)
        self.refused_then(host, hook)
        head = hook.pending_revokes[0][1]
        hook.pending_revokes = [(1, head, "grant_expired"),
                                (2, head, "grant_expired")]
        real = hook._revoke
        calls = []

        def broken(number, code, entry, head=None):
            calls.append(int(number))
            if int(number) == 1:
                raise RuntimeError("the retry itself broke")
            return real(number, code, entry, head)

        hook._revoke = broken
        report = hook.tick()
        self.assertIsNotNone(report.get("refused"), report)
        self.assertEqual(calls, [1], "a retry after the raise ran anyway")
        self.assertEqual([list(one)[:1] for one in hook.pending_revokes],
                         [[1], [2]], hook.pending_revokes)

    def test_a_drift_that_names_nothing_does_not_drop_the_queue(self):
        """r23 (4): the queue's own retry runs even when drift names nothing (the
        PR left the reliance, the reason is gone) -- a withdrawal is never lost."""
        self.bed.receipt("tree-head")
        self.grant(expires=_stamp(6))
        host = self.host()
        hook = self.hook_for(host)
        self.assertTrue(self.answer(hook.tick())["approved"])
        time.sleep(7)
        self.refused_then(host, hook)
        real = hook.drift

        class Quiet:
            """A drift that names nothing: the reason has left it."""

            revokes = ()
            reasons = ()

            def as_dict(self):
                return {"reasons": [], "revokes": [], "pages": []}

        def quiet(*args, **kwargs):
            return Quiet()

        hook.drift = quiet
        hook.tick()
        self.assertEqual(host.approved, {},
                         "a withdrawal whose reason left drift was dropped")
        self.assertEqual(hook.pending_revokes, [])
        hook.drift = real


if __name__ == "__main__":
    unittest.main()
