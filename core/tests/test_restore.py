#!/usr/bin/env python3
"""test_restore -- the restore drill of P01 (`led-1-restore-drill`,
`led-1-restore-older-than-remote-write`, 4.3 S2 R11).

A restore leaves a marker in the store it produces, so the pack can say the store
was restored and whether `anchor.accept_restored` set that aside; until it has,
nothing is handed out, no write is sent, and no grant is usable. What the backup
did not know is named, never guessed, and the ways out are acts with a record:
`adopt`, `set_aside`, `decide_grant`.

Run: python -m unittest discover -s core/tests -v
"""
import json
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "core"))

import anchor  # noqa: E402
import grant_register  # noqa: E402
import interfaces as ifc  # noqa: E402
import lease_store  # noqa: E402
import ledger as ledger_module  # noqa: E402
import remote_writes  # noqa: E402
import resume  # noqa: E402

from test_resume import (  # noqa: E402
    ANCHOR_ISSUE, AT, ISSUE, LATER, POLICY, _Base)

#: The fixture's clock, in the shape `remote_writes` keeps its rows in.
AT_EPOCH = __import__("datetime").datetime.strptime(
    AT, "%Y-%m-%dT%H:%M:%S").replace(
        tzinfo=__import__("datetime").timezone.utc).timestamp()


class _Double:
    """A tracker double: a comment carries the key it was written under.

    `anchor` reads its comments back by issue and by author;
    `remote_writes.drift` reads them by intent key. Both legs of the drill use
    the same recorded object, so the double keeps each comment under the issue
    it was written to.
    """

    def __init__(self, author="governor-bot"):
        self.comments = []
        self.author = author

    @property
    def writes(self):
        return len(self.comments)

    def count(self, issue):
        return len([one for holder, one in self.comments if holder == issue])

    def comment(self, key, body, intent_key):
        comment = ifc.Comment("c%d" % (len(self.comments) + 1), self.author,
                             AT, body, intent_key)
        self.comments.append((key, comment))
        return ifc.Delivery("written", remote_id=comment.comment_id,
                            key=intent_key, read_back=body)

    def read_comments(self, key):
        return [one for holder, one in self.comments if holder == key]

    def principal_account(self):
        """The account this double's own writes carry (the adapter's own question)."""
        return self.author

    def lookup_by_key(self, intent_key):
        import remote_writes
        for _holder, one in self.comments:
            if one.key == intent_key:
                digest = (remote_writes.body_hash(one.body)
                          if isinstance(one.body, str) else None)
                return ifc.Found(intent_key, one.comment_id, "comment",
                                 digest)
        raise ifc.InterfaceRefused("TrackerAdapter", "lookup_by_key",
                                   ifc.KEY_LOOKUP_MISSING, intent_key)

    def read_ticket(self, key):
        return ifc.TicketView(key=key, state="CODING", revision=0)

    def list_ready(self, query):
        return []

    def validate_delivery(self, key, expected):
        return expected


class _Helpers(_Base):
    """4.3 S2 R11: a backup older than a remote write, restored and resumed.

    The restore puts a marker in the store it produces (`restore_drills` plus a
    `restore` event), and `anchor.accept_restored` is the only act that sets a
    restored, shorter history aside. Until that act, no work is handed out and
    the pack names what the backup did not know.
    """

    def setUp(self):
        super().setUp()
        import session_import
        self.spool = self.tmp / "spool"
        self.spool.mkdir()
        self.state_root = self.tmp / "sr"
        self.state_root.mkdir()
        session_import.import_bootstrap(
            self.conn, [{"name": ">> s1/a", "host_session_id": "S-1"}],
            lambda i: {"session_id": i, "name": ">> s1/a"})
        self.ledger.create_ticket(self.conn, "P-1", "a ticket", at=AT)
        for step in ("PLAN_PUBLISHED", "PLAN_VERIFIED", "CODING"):
            self.ledger.advance_ticket(
                self.conn, "P-1", step,
                self.ledger.current_revision(self.conn, "ticket", "P-1"),
                at=AT)
        self.backup_path = self.tmp / "backups" / "drill.db"
        self.tracker = _Double()

    def commands(self, **options):
        import state_commands
        options.setdefault("register", self.register)
        made = state_commands.StateCommands(
            self.db, self.spool, self.state_root, ledger=self.ledger,
            **options)
        self.addCleanup(made.close)
        return made

    def put(self, *, rid, verb="next", tickets=None, ticket=None,
            revision=None, resume_hash=None):
        """One request file in the spool, as the caller writes it."""
        import state_service
        request = ifc.StateRequest(
            request_id=rid, sid="S-1", verb=verb,
            register_revision=(self.register.revision(ticket)
                               if revision is None else revision),
            ticket_key=ticket,
            payload={} if tickets is None else {"tickets": list(tickets)},
            requested_at=AT, resume_hash=resume_hash)
        state_service.write_request(self.spool, request)
        return request

    def ask(self, commands, request):
        import state_service
        commands.take()
        return state_service.read_answer(self.spool, request.sid,
                                         request.request_id)

    def drill(self):
        """Take one backup of the store as it stands."""
        import backup
        return backup.take(self.ledger, self.backup_path, at=AT)

    def restore(self, at=LATER):
        """Close what holds the file, restore, and reopen on the copy.

        `backup.restore` replaces the file, so every handle on the old one is
        closed first; the register and the leases are rebuilt on the new file
        because a restored store is a different store.
        """
        import backup
        if getattr(self, "_shared_writer", None) is not None:
            self._shared_writer.close()
            self._shared_writer = None
        for handle in (self.leases, self.ledger):
            handle.close()
        backup.restore(self.backup_path, self.db, at=at, replace=True)
        self.ledger = ledger_module.Ledger.open(self.db)
        self.addCleanup(self.ledger.close)
        self.conn = self.ledger.connection()
        self.register = grant_register.AuthorityRegister(self.ledger)
        self.leases = lease_store.LeaseStore(self.db)
        self.addCleanup(self.leases.close)
        return resume.restore_state(self.conn)

    def issued_hash(self):
        row = self.conn.execute(
            "SELECT resume_issued_hash FROM sessions WHERE sid='S-1'"
        ).fetchone()
        return row["resume_issued_hash"]

    def post(self, at=LATER):
        import anchor
        return anchor.post(self.ledger, self.tracker, ANCHOR_ISSUE, at=at,
                           author="governor-bot")

    def accept(self, at=LATER):
        import anchor
        post = self.post(at)
        anchor.accept_restored(self.ledger, post, "the-owner",
                               "the drill restored an older copy", at=at)
        return post

    def ruling(self, rid="R7", source="github:comment:24", created_at=None,
               kind="grant", author="owner"):
        return ifc.Ruling(rid, kind, "merge it", "", source, author,
                          created_at="" if created_at is None else created_at)

    def mk(self, gid, scope="merge", state="active",
           source="github:comment:24"):
        """A grant from the fixture's owner comment, live today."""
        return self.register.record_grant(ifc.Grant(
            grant_id=gid, scope=scope, state=state, source_id=source,
            source_kind="owner_comment", expires_at="2099-01-01T00:00:00"))

    def write_comment(self, key="bvh:rw-drill"):
        """One comment on ISSUE through the writer (which stays open)."""
        import remote_writes
        writer = self.writer()
        return writer.send(
            self.adapter(), lambda gated, intent: gated.comment(
                ISSUE, remote_writes.body_with_key("x", intent), intent),
            kind="comment", target=ISSUE, body="x", key=key,
            ticket_key=ISSUE)

    def writer(self):
        """One writer per test: each one opens its own store and lease table.

        Its clock is the fixture's (`AT`), so a row it writes is older than the
        restore's stamp and the two can be ordered — the drill's own times are
        invented, and a real clock would put every write after the restore.
        """
        import remote_writes
        if getattr(self, "_shared_writer", None) is None:
            made = remote_writes.RemoteWriter(self.db, lane="s1/a",
                                              policy=POLICY,
                                              repo="example/repo",
                                              lease_store=self.leases,
                                              clock=lambda: AT_EPOCH)
            self.addCleanup(made.close)
            self._shared_writer = made
        return self._shared_writer

    def adapter(self):
        import outbound_gate
        gate = outbound_gate.OutboundGate(conn=self.conn, lane="s1/a",
                                          policy=POLICY)
        return gate.gated_tracker(self.tracker)


class Restore(_Helpers):
    """The drill: a backup taken, work done, a restore, a resume, an act."""

    def test_a_restored_row_less_lease_is_held_before_its_end_and_free_after(self):
        """The restored lease has no process row; the writer's two rules decide.

        Before the lease's end the dead-owner rule refuses a lease with no row
        (`lease_child_unreadable` -> `lease_held`); past its end the ordinary
        rule reclaims it (the expiry is the evidence), or a restored store could
        never write again — no shipped command calls `release_overdue`. The
        restore is accepted first, as the scenario runs; the acceptance is the
        restore's own act and does not change the lease's evidence.
        """
        import remote_writes
        import time as clock_module
        lease = self.leases.acquire(
            "remote_write", "example/repo", "governor/elsewhere",
            (ifc.ProcessIdentity.current(),), 600)
        self.drill()
        self.restore()
        self.accept()
        rows = self.conn.execute(
            "SELECT COUNT(*) FROM lease_processes WHERE lease_id=?",
            (lease.lease_id,)).fetchone()[0]
        self.assertEqual(rows, 0, "the source machine's rows came with the copy")
        clock = {"now": clock_module.time()}
        # one clock for the writer and the store it asks: the store decides
        # "expired" by its own, so the two must be the same clock
        import lease_store
        store = lease_store.LeaseStore(
            self.db, clock=lambda: remote_writes._iso(clock["now"]))
        self.addCleanup(store.close)

        def make():
            return remote_writes.RemoteWriter(
                self.db, lane="s1/p03",
                policy={"scan": "secret-engine/v1", "fail_closed": True},
                repo="example/repo", clock=lambda: clock["now"],
                sleep=lambda seconds: None, lease_store=store)
        writer = make()
        self.addCleanup(writer.close)
        with self.assertRaises(remote_writes.RemoteWriteRefused) as caught:
            with writer.holding():
                pass
        self.assertEqual(caught.exception.code, ifc.LEASE_HELD,
                         caught.exception.detail)
        clock["now"] += 700
        with writer.holding() as got:
            self.assertTrue(got.lease_id, got)

    def test_a_restored_store_forgets_the_source_machines_process_rows(self):
        """A backup restored here cannot vouch for a lease's owner.

        The rows name the source machine's pids and creation times; a foreign
        living owner's pid is free (or younger) here, so `dead_owner=True` would
        read a live owner dead and take its repo. The restore drops the rows, so
        the held lease is UNREADABLE and stays held until its owner or the
        lead's release_overdue frees it; the event chain is untouched.
        """
        import subprocess
        import time as clock_module
        child = subprocess.Popen([sys.executable, "-c",
                                  "import time; time.sleep(30)"])
        self.addCleanup(child.kill)
        created = ifc.process_creation_time(child.pid)
        self.assertIsNotNone(created, "the child's creation time is unreadable")
        lease = self.leases.acquire(
            "remote_write", "example/repo", "governor/elsewhere",
            (ifc.ProcessIdentity(child.pid, created),), 600)
        self.drill()
        self.restore()
        rows = self.conn.execute(
            "SELECT COUNT(*) FROM lease_processes").fetchone()[0]
        self.assertEqual(rows, 0, "a source machine's rows came with the copy")
        still = [one for one in self.leases.held() if one.lease_id == lease.lease_id]
        self.assertEqual(len(still), 1, "the restored lease is not held")
        with self.assertRaises(ifc.InterfaceRefused) as caught:
            self.leases.reclaim(lease.lease_id, (), dead_owner=True)
        self.assertEqual(caught.exception.code, ifc.LEASE_CHILD_UNREADABLE,
                         caught.exception.detail)


    def test_a_backup_restores_and_resumes(self):
        import anchor
        import state_service
        commands = self.commands()
        # the session's resume text comes first, and the request carries it;
        # then the state at the backup: an open request file, a held lease,
        # and the anchor that is the record outside this machine
        self.leases.acquire("session", "s1/a", "S-1",
                            (ifc.ProcessIdentity.current(),), 3600)
        first = anchor.post(self.ledger, self.tracker, ANCHOR_ISSUE, at=AT,
                            author="governor-bot")
        self.assertEqual(first.state, "confirmed", first)
        issued = resume.build(self.conn, register=self.register,
                              leases=self.leases, at=AT, session_sid="S-1",
                              ledger=self.ledger)
        opened = self.put(rid="R-open", resume_hash=issued.sha256)
        self.drill()

        # work after the backup: the request is applied and answered, a second
        # lease is taken, and the anchor posts the longer head
        answered = self.ask(commands, opened)
        self.assertTrue(answered.ok, answered.code)
        self.leases.acquire("session", "s1/b", "S-2",
                            (ifc.ProcessIdentity.current(),), 3600)
        second = anchor.post(self.ledger, self.tracker, ANCHOR_ISSUE, at=LATER,
                             author="governor-bot")
        self.assertEqual(second.state, "confirmed", second)
        self.assertGreater(second.seq, first.seq)

        marker = self.restore()
        self.assertEqual(marker["state"], "unaccepted", marker)
        # a governor that can read the tracker: the reconcile after the act has
        # to be able to read P-1, or nothing is handed out (R11)
        commands = self.commands(writer=self.writer(), adapter=self.adapter())
        # the resume text issued before the restore was kept in the copy ...
        self.assertEqual(self.issued_hash(), issued.sha256)

        # the request answered after the backup is not applied a second time:
        # the answer file is the only record of it, so it is named, not re-run
        answers, named = commands.take()
        self.assertEqual(answers, [])
        self.assertTrue(any(opened.request_id in json.dumps(one)
                            for one in named), named)
        again = state_service.read_answer(self.spool, "S-1",
                                          opened.request_id)
        self.assertEqual((again.ok, again.payload),
                         (answered.ok, answered.payload))

        # ... and the text is refused, because the state behind it moved
        old = self.put(rid="R-old", verb="reconcile",
                       resume_hash=issued.sha256)
        self.assertEqual(self.ask(commands, old).code, "stale_revision")

        # the anchor reports the shorter ledger and withholds the post
        withheld = anchor.post(self.ledger, self.tracker, ANCHOR_ISSUE, at=LATER,
                               author="governor-bot")
        self.assertEqual(withheld.state, "withheld", withheld)
        self.assertIn("restored or rewritten", withheld.detail)

        # the pack names the restore and what the backup did not know
        pack = resume.build(self.conn, register=self.register,
                            leases=self.leases, at=LATER, session_sid="S-1",
                            ledger=self.ledger,
                            spool_root=self.spool)
        restore_lines = [one for one in pack.entries if one.kind == "restore"]
        self.assertEqual(len(restore_lines), 1, pack.text)
        self.assertEqual(restore_lines[0].state, "unaccepted")
        self.assertIn(marker["drill"], pack.text)
        later = [one for one in pack.entries if one.kind == "later_request"]
        self.assertEqual([one.id for one in later],
                         ["S-1/" + opened.request_id], pack.text)
        # the lease taken after the backup is gone, the one in it is shown
        held = [one for one in pack.entries if one.kind == "lease"]
        self.assertEqual(len(held), 1, pack.text)
        self.assertIn("s1/a", held[0].line())
        self.assertNotIn("s1/b", pack.text)

        # no work is handed out while the restore is unaccepted
        nxt = self.put(rid="R-next", tickets=["P-1"],
                       resume_hash=pack.sha256)
        refused = self.ask(commands, nxt)
        self.assertEqual(refused.code, "policy_refused")
        self.assertIn(marker["drill"], refused.payload["detail"])

        # the act, and then work still waits for a reconcile that has read the
        # live tickets: the acceptance alone does not vouch for them (R11)
        anchor.accept_restored(self.ledger, withheld, "the-owner",
                               "the drill restored an older copy")
        marker = resume.restore_state(self.conn)
        self.assertEqual(marker["state"], "accepted")
        self.assertEqual(marker["accepted_by"], "the-owner")
        after = resume.build(self.conn, register=self.register,
                             leases=self.leases, at=LATER, session_sid="S-1",
                             ledger=self.ledger)
        self.assertNotEqual(after.sha256, pack.sha256)
        self.assertIn("state=accepted", after.text)
        waiting = self.ask(commands, self.put(rid="R-wait", tickets=["P-1"],
                                              resume_hash=after.sha256))
        self.assertEqual(waiting.code, "policy_refused")
        self.assertIn("not read since the restore: P-1",
                      waiting.payload["detail"])
        read = self.ask(commands, self.put(rid="R-rec", verb="reconcile",
                                           tickets=["P-1"],
                                           resume_hash=after.sha256))
        self.assertTrue(read.ok, read.code)
        self.assertEqual(read.payload["read"], ["P-1"])
        self.assertTrue(read.payload["complete"], read.payload)
        nxt = self.put(rid="R-next2", tickets=["P-1"],
                       resume_hash=after.sha256)
        handed = self.ask(commands, nxt)
        self.assertTrue(handed.ok, handed.code)
        self.assertEqual(handed.payload["action"]["ticket"], "P-1")

    def test_a_write_after_the_backup_makes_no_duplicate_and_holds_the_grant(self):
        import anchor
        import remote_writes
        # a grant that is live today: the fixture's own expiry has passed by
        # now, and an expired grant cannot be spent by the drill
        self.grant(expires_at="2099-01-01T00:00:00")
        first = anchor.post(self.ledger, self.tracker, ANCHOR_ISSUE, at=AT,
                            author="governor-bot")
        self.assertEqual(first.state, "confirmed", first)
        self.drill()

        # the governor writes a comment after the backup: one object on the
        # tracker, one intent row in this store, and the grant is spent by it
        writer = self.writer()
        outcome = writer.send(
            self.adapter(), lambda gated, key: gated.comment(
                ISSUE, remote_writes.body_with_key("the drill", key), key),
            kind="comment", target=ISSUE, body="the drill", key="bvh:rw-drill")
        self.assertIsNotNone(outcome.result, outcome.why)
        self.assertEqual(self.tracker.count(ISSUE), 1)
        self.register.consume_grant("G-24H", "act-drill", "grant-use:drill:1")
        self.assertEqual(self.register.grants("merge"), [])
        second = anchor.post(self.ledger, self.tracker, ANCHOR_ISSUE, at=LATER,
                             author="governor-bot")
        self.assertEqual(second.state, "confirmed", second)
        writer.close()

        marker = self.restore()
        self.assertEqual(marker["state"], "unaccepted", marker)

        # the pack shows the grant as OUTCOME_UNKNOWN rather than as usable
        pack = resume.build(self.conn, register=self.register,
                            leases=self.leases, at=LATER)
        grants = [one for one in pack.entries if one.kind == "grant"]
        self.assertEqual(len(grants), 1, pack.text)
        self.assertEqual(grants[0].state, "OUTCOME_UNKNOWN")
        self.assertIn("state=OUTCOME_UNKNOWN", pack.text)
        # the register itself hands out no usable grant while the restore is
        # unaccepted: whoever asks it (the merge tool does) gets nothing (R11)
        self.assertEqual(self.register.grants("merge"), [])
        with self.assertRaises(ifc.InterfaceRefused) as caught:
            self.register.consume_grant("G-24H", "act-drill", "grant-use:x:1")
        # no usable grant until the act: grant_missing, and the text says which
        self.assertEqual(caught.exception.code, ifc.GRANT_MISSING)
        self.assertIn(marker["drill"], str(caught.exception))
        self.assertIn("not been accepted", str(caught.exception))
        with self.assertRaises(ifc.InterfaceRefused) as caught:
            self.register.require_grant("merge")
        self.assertEqual(caught.exception.code, ifc.GRANT_MISSING)
        self.assertIn(marker["drill"], str(caught.exception))
        self.assertIn("not been accepted", str(caught.exception))
        # the one act applies to a held grant, never to a live one
        with self.assertRaises(ifc.InterfaceRefused) as caught:
            self.register.decide_grant("G-24H", "active", "the-owner", "r")
        self.assertEqual(caught.exception.code, ifc.ILLEGAL_TRANSITION)
        with self.assertRaises(ifc.InterfaceRefused) as caught:
            self.register.decide_grant("G-24H", "expired", "the-owner", "r")
        self.assertEqual(caught.exception.code, ifc.REQUEST_INVALID)

        commands = self.commands(writer=self.writer(), adapter=self.adapter())
        # reconcile finds the object by its key and settles nothing as complete
        found = self.ask(commands, self.put(rid="R-rec", verb="reconcile",
                                            tickets=[ISSUE]))
        self.assertTrue(found.ok, found.code)
        self.assertEqual([one["key"] for one in found.payload["found"]],
                         ["bvh:rw-drill"])
        self.assertFalse(found.payload["complete"])
        self.assertEqual(self.tracker.count(ISSUE), 1)
        import state_service
        snapshot = state_service.read_snapshot(self.state_root)
        self.assertEqual([one["key"] for one in snapshot.payload["found"]],
                         ["bvh:rw-drill"])

        # the owner sets the restored history aside; the object is still
        # unaccounted for, so no action is handed out and the write cannot be
        # made twice and the spent grant cannot pass another merge
        withheld = anchor.post(self.ledger, self.tracker, ANCHOR_ISSUE,
                               at=LATER, author="governor-bot")
        self.assertEqual(withheld.state, "withheld", withheld)
        anchor.accept_restored(self.ledger, withheld, "the-owner",
                               "the drill restored an older copy")
        self.assertEqual(resume.restore_state(self.conn)["state"], "accepted")
        # the act held every grant that was active at that moment, in its unit
        held = self.register.grant("G-24H")
        self.assertEqual(held.state, "OUTCOME_UNKNOWN")
        self.assertEqual(self.register.grants("merge"), [])
        refused = self.ask(commands, self.put(rid="R-next", tickets=["P-1"]))
        self.assertEqual(refused.code, "policy_refused")
        self.assertIn("bvh:rw-drill", refused.payload["detail"])
        self.assertIn("adopt(", refused.payload["detail"])
        self.assertEqual(self.tracker.count(ISSUE), 1)

    # -- A to D of the round-2 review, and the way out ----------------------
    def test_A_a_restore_after_the_last_anchor_is_accepted(self):
        # the most ordinary restore: the backup is newer than the last anchor,
        # so nothing outside is longer, the post answers confirmed and there is
        # no deviation to withhold (A)
        first = self.post(AT)
        self.assertEqual(first.state, "confirmed", first)
        self.drill()
        self.restore()
        again = self.post(LATER)
        self.assertEqual(again.state, "confirmed", again)
        self.assertEqual(again.deviations, ())
        import anchor
        anchor.accept_restored(self.ledger, again, "the-owner", "the drill")
        marker = resume.restore_state(self.conn)
        self.assertEqual(marker["state"], "accepted", marker)
        self.assertEqual(marker["accepted_by"], "the-owner")
        # and the acceptance is an act with a record, never automatic
        row = self.conn.execute(
            "SELECT COUNT(*) FROM events WHERE entity_type='anchor_acceptance'"
        ).fetchone()[0]
        self.assertEqual(row, 1)

    def test_A_a_confirmed_post_from_before_the_restore_is_not_an_act(self):
        first = self.post(AT)
        self.drill()
        imported = self.restore()
        self.assertEqual(imported["state"], "unaccepted")
        import anchor
        with self.assertRaises(ifc.InterfaceRefused) as caught:
            anchor.accept_restored(self.ledger, first, "the-owner", "stale")
        self.assertEqual(caught.exception.code, ifc.ARGUMENT_MISSING)
        self.assertIn("not later than the restore", str(caught.exception))
        self.assertEqual(resume.restore_state(self.conn)["state"], "unaccepted")


    def test_C_a_later_reconcile_keeps_the_findings(self):
        self.post(AT)
        self.drill()
        self.write_comment()
        self.restore()
        self.accept()
        commands = self.commands(writer=self.writer(), adapter=self.adapter())
        self.ask(commands, self.put(rid="Q1", verb="reconcile",
                                    tickets=[ISSUE]))
        second = self.ask(commands, self.put(rid="Q2", verb="reconcile"))
        self.assertEqual([one["key"] for one in second.payload["found"]],
                         ["bvh:rw-drill"])
        self.assertFalse(second.payload["complete"])
        # a third one, with two reconcile events behind it: the findings of the
        # first are still there, and the board shows them too (R11)
        third = self.ask(commands, self.put(rid="Q3", verb="reconcile"))
        self.assertEqual([one["key"] for one in third.payload["found"]],
                         ["bvh:rw-drill"])
        import state_service
        snapshot = state_service.read_snapshot(self.state_root)
        self.assertEqual([one["key"] for one in snapshot.payload["found"]],
                         ["bvh:rw-drill"])
        import state_service
        ticket = ifc.StateRequest(request_id="R1", sid="S-tickets",
                                  verb="next", register_revision=0,
                                  payload={"tickets": ["P-1"]},
                                  requested_at=AT)
        state_service.write_request(self.spool, ticket)
        refused = self.ask(commands, ticket)
        self.assertEqual(refused.code, "policy_refused")
        self.assertIn("bvh:rw-drill", refused.payload["detail"])

    def test_adopt_records_a_found_object_and_settles_the_refusal(self):
        self.grant(expires_at="2099-01-01T00:00:00")
        self.post(AT)
        self.drill()
        self.write_comment()
        self.restore()
        self.accept()
        commands = self.commands(writer=self.writer(), adapter=self.adapter())
        self.ask(commands, self.put(rid="Q1", verb="reconcile",
                                    tickets=[ISSUE, "P-1"]))
        before = self.ask(commands, self.put(rid="R1", tickets=["P-1"]))
        self.assertIn("adopt(", before.payload["detail"])
        adopted = self.writer().adopt(self.adapter(), "bvh:rw-drill", ISSUE,
                                      "the-owner", "the drill's own write")
        self.assertEqual(adopted.state, "CONFIRMED")
        self.assertEqual(adopted.key, "bvh:rw-drill")
        self.assertEqual(self.tracker.count(ISSUE), 1)
        # the key left the list: it has a row, and the object was not re-sent
        after = self.ask(commands, self.put(rid="R2", tickets=["P-1"]))
        self.assertTrue(after.ok, after.code)
        self.assertEqual(self.tracker.count(ISSUE), 1)

    def test_the_whole_way_after_a_restore(self):
        self.grant(expires_at="2099-01-01T00:00:00")
        self.post(AT)
        self.drill()
        self.write_comment()
        self.register.consume_grant("G-24H", "act-drill", "grant-use:whole:1")
        self.restore()
        commands = self.commands(writer=self.writer(), adapter=self.adapter())
        # 1: the restore is not accepted yet
        step = self.ask(commands, self.put(rid="S1", tickets=["P-1"]))
        self.assertEqual(step.code, "policy_refused")
        self.assertIn("not been accepted", step.payload["detail"])
        # 2: the act
        self.accept()
        # 3: the object is still unaccounted for
        self.ask(commands, self.put(rid="S2", verb="reconcile",
                                    tickets=[ISSUE, "P-1"]))
        step = self.ask(commands, self.put(rid="S3", tickets=["P-1"]))
        self.assertIn("adopt(", step.payload["detail"])
        # 4: adopt, and the key is settled
        self.writer().adopt(self.adapter(), "bvh:rw-drill", ISSUE,
                            "the-owner", "the drill's own write")
        # 5: the grant is held; one act brings it back
        self.assertEqual(self.register.grant("G-24H").state, "OUTCOME_UNKNOWN")
        self.register.decide_grant("G-24H", "active", "the-owner",
                                   "the write is accounted for")
        self.assertEqual([one.grant_id for one in self.register.grants("merge")],
                         ["G-24H"])
        # 6: work goes on
        step = self.ask(commands, self.put(rid="S4", tickets=["P-1"]))
        self.assertTrue(step.ok, step.code)
        self.assertEqual(step.payload["action"]["ticket"], "P-1")

    # -- the round-3 review -------------------------------------------------
    def test_no_grant_works_again_after_a_restore(self):
        # g1: pending in the backup, activated and spent later — the spend is
        # gone with the restore, so neither the activation nor a second record
        # may make it usable again (R11)
        self.register.record_grant(ifc.Grant(
            grant_id="G-P", scope="merge", state="pending",
            source_id="github:comment:41", source_kind="owner_comment",
            expires_at="2099-01-01T00:00:00"))
        self.post(AT)
        self.drill()
        self.restore()
        self.accept()
        with self.assertRaises(ifc.InterfaceRefused) as caught:
            self.register.activate_grant("G-P")
        self.assertEqual(caught.exception.code, ifc.GRANT_CONSUMED)
        self.assertIn("not an owner ruling later than it", str(caught.exception))
        self.assertEqual(self.register.grant("G-P").state, "pending")

    def test_a_second_record_of_a_held_source_is_refused_by_name(self):
        # g3: the held row is the question, and only the act answers it
        self.grant(expires_at="2099-01-01T00:00:00")
        self.post(AT)
        self.drill()
        self.restore()
        self.accept()
        self.assertEqual(self.register.grant("G-24H").state, "OUTCOME_UNKNOWN")
        with self.assertRaises(ifc.InterfaceRefused) as caught:
            self.grant(grant_id="G-OTHER", expires_at="2099-01-01T00:00:00")
        self.assertEqual(caught.exception.code, ifc.GRANT_CONSUMED)
        self.assertIn("decide_grant", str(caught.exception))
        self.assertEqual(self.register.decide_grant(
            "G-24H", "active", "the-owner", "it was not spent").state, "active")

    def test_send_refuses_while_the_restore_is_unaccepted(self):
        # c4: nothing is sent from a store whose restore is not accepted
        import remote_writes
        self.post(AT)
        self.drill()
        self.restore()
        before = self.tracker.count(ISSUE)
        with self.assertRaises(remote_writes.RemoteWriteRefused) as caught:
            self.write_comment()
        self.assertEqual(caught.exception.code, ifc.POLICY_REFUSED)
        self.assertIn("not been accepted", str(caught.exception))
        self.assertEqual(self.tracker.count(ISSUE), before)

    def test_a_restored_store_looks_the_key_up_before_it_writes(self):
        # h2: after the act, a "new" or "retry" send sees the object by its key
        # and settles from what was read: one object, never two
        import remote_writes
        self.post(AT)
        self.drill()
        self.write_comment()
        self.restore()
        self.accept()
        self.ask(self.commands(writer=self.writer(), adapter=self.adapter()),
                 self.put(rid="Q1", verb="reconcile", tickets=["P-1"]))
        outcome = self.write_comment()
        self.assertEqual(self.tracker.count(ISSUE), 1)
        self.assertFalse(outcome.sent, outcome.why)
        self.assertEqual(outcome.intent.state, "CONFIRMED")

    def test_set_aside_settles_a_ticket_that_is_gone(self):
        # b2 / b4: a 404 or a deleted object would hold `next` for ever; the act
        # names a witness the tracker answers for, so a failure (timeout, 403)
        # is never read as an absence
        self.post(AT)
        self.drill()
        self.write_comment()
        self.restore()
        self.accept()
        commands = self.commands(writer=self.writer(), adapter=self.adapter())
        self.ask(commands, self.put(rid="Q1", verb="reconcile",
                                    tickets=[ISSUE, "P-1"]))
        refused = self.ask(commands, self.put(rid="R1", tickets=["P-1"]))
        self.assertIn("set_aside", refused.payload["detail"])
        # the comment was deleted on the tracker: the lookup misses it and the
        # witness's listing does not carry the key
        self.tracker.comments = [one for one in self.tracker.comments
                                 if one[0] != ISSUE]
        writer = self.writer()
        writer.set_aside(self.adapter(), "bvh:rw-drill", "the-owner",
                         "the comment was deleted", witness=ISSUE)
        again = self.ask(commands, self.put(rid="R2", verb="reconcile",
                                            tickets=["P-1"]))
        self.assertEqual(again.payload["unaccounted"], [])
        handed = self.ask(commands, self.put(rid="R3", tickets=["P-1"]))
        self.assertTrue(handed.ok, handed.code)

    def test_an_unreadable_identity_is_no_answer_and_holds_no_restore(self):
        """LED-4#0 (r24): identity-unknown is "not read", never a drift or a hold."""
        self.post(AT)
        self.drill()
        self.write_comment()
        self.restore()
        self.accept()
        # the platform cannot state the account we write as, and the only
        # object on the witness is keyless: it might be ours, it might be the
        # owner's, and nothing says which
        self.tracker.principal_account = lambda: ""
        self.tracker.comments = [(ISSUE, ifc.Comment(
            "k-1", "someone", AT, "a question", None))]
        commands = self.commands(writer=self.writer(), adapter=self.adapter())
        asked = self.ask(commands, self.put(rid="Q1", verb="reconcile",
                                            tickets=[ISSUE]))
        found = [one.get("why") for one in asked.payload["found"]]
        self.assertIn("comment:identity-unknown", found, asked.payload)
        self.assertNotIn(ISSUE, asked.payload["read"],
                         "an identity that cannot be read is not read")
        # no answer, so the restored act is not spent by it: the apply is not
        # refused with the set-aside reason
        handed = self.ask(commands, self.put(rid="R1", tickets=["P-1"]))
        self.assertNotIn("the tracker answers for it now",
                         handed.payload.get("detail") or "", handed.payload)
        # and the resume reading carries it, not as a read
        import resume
        since = resume.since_restore(self.conn, 0)
        self.assertIn("comment:identity-unknown",
                      [one.get("why") for one in since["found"]])
        self.assertNotIn(ISSUE, since["read"])


    def test_complete_needs_every_ticket_of_this_request(self):
        # b7 / rule 4: P-1 read, ISSUE fails in the same request: not complete
        self.post(AT)
        self.drill()
        self.restore()
        self.accept()
        commands = self.commands(writer=self.writer(), adapter=self.adapter())

        def down(key):
            raise OSError("the tracker is down")
        self.tracker.read_comments = down
        answer = self.ask(commands, self.put(rid="Q1", verb="reconcile",
                                             tickets=["P-1"]))
        self.assertFalse(answer.payload["complete"])
        self.assertEqual(answer.payload["read"], [])

    def test_an_apart_clock_cannot_block_a_resume_text(self):
        # h1: the sequence decides, not a clock that is ahead
        import anchor
        self.post(AT)
        self.drill()
        self.restore()
        import backup
        marker = resume.restore_state(self.conn)
        self.assertEqual(marker["state"], "unaccepted")
        issued = resume.build(self.conn, register=self.register,
                              leases=self.leases, at="2030-01-01T00:00:00",
                              session_sid="S-1", ledger=self.ledger)
        self.assertEqual(resume.restore_state(self.conn)["state"], "unaccepted")
        commands = self.commands(writer=self.writer(), adapter=self.adapter())
        answer = self.ask(commands, self.put(rid="R1", verb="reconcile",
                                             resume_hash=issued.sha256))
        self.assertTrue(answer.ok, answer.code)

    # -- round 4: an approval through its ruling, and one aggregation ---------
    def test_g7_an_old_comment_rerecorded_as_a_ruling_is_not_a_new_approval(self):
        self.post(AT)
        self.drill()
        self.mk("G7")
        self.register.consume_grant("G7", "act", "use:7")
        self.restore()
        self.accept()
        with self.assertRaises(ifc.InterfaceRefused) as caught:
            self.mk("G7")
        self.assertEqual(caught.exception.code, ifc.GRANT_CONSUMED)
        # recording the old ruling again stores it (as before) — it is its time
        # that decides, and this one is not later than the restore
        self.register.record_ruling(self.ruling(created_at=AT))
        with self.assertRaises(ifc.InterfaceRefused) as caught:
            self.mk("G7")
        self.assertEqual(caught.exception.code, ifc.GRANT_CONSUMED)
        self.assertIn("new comment of the owner", str(caught.exception))
        self.assertEqual(self.register.grants("merge"), [])
        with self.assertRaises(ifc.InterfaceRefused):
            self.register.consume_grant("G7", "act", "use:7")

    def test_a_new_owner_comment_works_once(self):
        self.post(AT)
        self.drill()
        self.restore()
        self.accept()
        later = "2027-01-01T00:00:00"
        self.register.record_ruling(self.ruling("R-NEW", "github:comment:77",
                                                created_at=later))
        grant = self.register.record_grant(ifc.Grant(
            grant_id="G-NEW", scope="merge", state="active",
            source_id="github:comment:77", source_kind="owner_comment",
            expires_at="2099-01-01T00:00:00"))
        self.assertEqual(grant.state, "active")
        self.assertEqual([one.grant_id for one in self.register.grants("merge")],
                         ["G-NEW"])
        self.register.consume_grant("G-NEW", "act", "use:new")
        with self.assertRaises(ifc.InterfaceRefused):
            self.register.consume_grant("G-NEW", "act", "use:new2")


    def test_a_decide_grant_or_a_grant_event_is_not_a_later_act(self):
        self.grant(expires_at="2099-01-01T00:00:00")
        self.post(AT)
        self.drill()
        self.restore()
        self.accept()
        self.register.decide_grant("G-24H", "active", "the-owner", "not spent")
        # the act's event and the grant's own event both name the source, and
        # neither is an approval: another scope from it is still refused
        with self.assertRaises(ifc.InterfaceRefused) as caught:
            self.mk("G-SCOPE", scope="review")
        self.assertEqual(caught.exception.code, ifc.GRANT_CONSUMED)
        self.assertIn("new comment of the owner", str(caught.exception))

    def test_a_second_scope_from_the_same_old_source_is_refused(self):
        self.post(AT)
        self.drill()
        self.restore()
        self.accept()
        with self.assertRaises(ifc.InterfaceRefused) as caught:
            self.mk("G-OTHER", scope="review")
        self.assertEqual(caught.exception.code, ifc.GRANT_CONSUMED)

    def test_a_reconcile_before_the_restore_does_not_count(self):
        # mutant 2: a reconcile that ran before the backup is in the copy, and
        # its read is still not a read since the restore (cut by sequence)
        self.post(AT)
        writer = self.writer()
        commands = self.commands(writer=writer, adapter=self.adapter())
        read = self.ask(commands, self.put(rid="Q0", verb="reconcile",
                                           tickets=["P-1"]))
        self.assertEqual(read.payload["read"], ["P-1"])
        commands.close()
        writer.close()
        self.drill()
        self.restore()
        self.accept()
        commands = self.commands(writer=self.writer(), adapter=self.adapter())
        refused = self.ask(commands, self.put(rid="R1", tickets=["P-1"]))
        self.assertEqual(refused.code, "policy_refused")
        self.assertIn("not read since the restore: P-1",
                      refused.payload["detail"])

    def test_a_reconcile_with_a_ticket_key_runs_while_unaccepted(self):
        # round 7, point 4: the gate is an allow-list of verbs; a reconcile
        # states no ticket's state, so it runs with a ticket as well
        self.post(AT)
        self.drill()
        self.restore()
        commands = self.commands(writer=self.writer(), adapter=self.adapter())
        answer = self.ask(commands, self.put(rid="Q1", verb="reconcile",
                                             ticket="P-1",
                                             tickets=["P-1"]))
        self.assertTrue(answer.ok, answer.code)
        refused = self.ask(commands, self.put(rid="R1", tickets=["P-1"]))
        self.assertEqual(refused.code, "policy_refused")
        self.assertIn("not been accepted", refused.payload["detail"])

    def test_a_request_with_no_ticket_is_refused_only_by_the_gate(self):
        # mutant 6: with no ticket and no reconcile the gate still holds `next`
        self.post(AT)
        self.drill()
        self.restore()
        self.accept()
        commands = self.commands(writer=self.writer(), adapter=self.adapter())
        refused = self.ask(commands, self.put(rid="R1", tickets=["P-1"]))
        self.assertEqual(refused.code, "policy_refused")
        self.assertIn("no reconcile has run since the restore",
                      refused.payload["detail"])

    def test_a_done_ticket_is_not_owed_a_read(self):
        # mutant 4: a ticket in a final state cannot have been touched by a lost
        # write, so it is not required
        self.ledger.create_ticket(self.conn, "P-2", "t", at=AT)
        for step in ("PLAN_PUBLISHED", "PLAN_VERIFIED", "CODING", "VERIFY",
                     "REVIEW", "INTEGRATE", "DONE"):
            self.ledger.advance_ticket(
                self.conn, "P-2", step,
                self.ledger.current_revision(self.conn, "ticket", "P-2"),
                at=AT)
        self.post(AT)
        self.drill()
        self.restore()
        self.accept()
        commands = self.commands(writer=self.writer(), adapter=self.adapter())
        self.ask(commands, self.put(rid="Q1", verb="reconcile",
                                    tickets=["P-1"]))
        handed = self.ask(commands, self.put(rid="R1", tickets=["P-1"]))
        self.assertTrue(handed.ok, handed.code)
        self.assertNotIn("P-2", handed.payload.get("detail") or "")

    def test_an_open_comment_intent_target_is_owed_a_read(self):
        # mutant 3: a comment-kind intent still open is where a lost write went
        self.post(AT)
        writer = self.writer()
        writer.begin(self.adapter(), "comment", ISSUE, body="x",
                     key="bvh:rw-open", ticket_key=ISSUE)
        writer.close()
        self.drill()
        self.restore()
        self.accept()
        commands = self.commands(writer=self.writer(), adapter=self.adapter())
        self.ask(commands, self.put(rid="Q1", verb="reconcile",
                                    tickets=["P-1"]))
        refused = self.ask(commands, self.put(rid="R1", tickets=["P-1"]))
        self.assertEqual(refused.code, "policy_refused")
        self.assertIn(ISSUE, refused.payload["detail"])

    # -- round 6: the clock, the one spelling, and both senses of "after" -----
    def test_a1_a_spent_approval_does_not_work_again(self):
        """a1: the restore's own stamp is UTC, so a comment half an hour old is
        not read as later than the restore and the spent approval stays spent."""
        import time
        half = time.strftime("%Y-%m-%dT%H:%M:%S",
                             time.gmtime(time.time() - 1800))
        self.post(AT)
        self.drill()
        self.register.record_ruling(self.ruling("R-A1", created_at=half))
        self.mk("G-A1")
        self.register.consume_grant("G-A1", "act-a1", "use:a1")
        self.restore(at=None)          # the store's own clock
        self.accept(at=None)
        # the same comment, recorded again after the restore, is no new approval
        self.register.record_ruling(self.ruling("R-A1", created_at=half))
        with self.assertRaises(ifc.InterfaceRefused) as caught:
            self.mk("G-A1-again")
        self.assertEqual(caught.exception.code, ifc.GRANT_CONSUMED)
        self.assertIn("not an owner ruling later than it",
                      str(caught.exception))
        self.assertEqual(self.register.grants("merge"), [])

    def test_a2_a_ruling_inside_the_backup_is_not_after_the_restore(self):
        """a2: its own time is later than the restore's, its sequence is not,
        and both are required (the copy cannot hold an act that follows it)."""
        self.register.record_ruling(
            self.ruling("R-A2", created_at="2026-12-22T16:00:00"))
        self.post(AT)
        self.drill()
        self.restore()                 # at=LATER, 15:00: the ruling is "later"
        self.accept()
        with self.assertRaises(ifc.InterfaceRefused) as caught:
            self.mk("G-A2")
        self.assertEqual(caught.exception.code, ifc.GRANT_CONSUMED)
        self.assertIn("not an owner ruling later than it",
                      str(caught.exception))
        self.assertEqual(self.register.grants("merge"), [])

    def test_the_restore_and_the_act_carry_a_utc_stamp(self):
        import time
        self.post(AT)
        self.drill()
        before = time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime())
        self.restore(at=None)
        after = time.strftime("%Y-%m-%dT%H:%M:%S",
                              time.gmtime(time.time() + 1))
        marker = resume.restore_state(self.conn)
        self.assertTrue(before <= marker["restored_at"] <= after,
                        (marker, before, after))
        self.accept(at=None)
        after = time.strftime("%Y-%m-%dT%H:%M:%S",
                              time.gmtime(time.time() + 1))
        marker = resume.restore_state(self.conn)
        self.assertEqual(marker["state"], "accepted", marker)
        self.assertTrue(before <= marker["accepted_at"] <= after,
                        (marker, before, after))

    def test_another_spelling_of_a_time_is_refused(self):
        # an offset, a Z and a word are not the one spelling: the restore and
        # the act refuse them before they touch the store
        import backup
        import anchor
        self.post(AT)
        self.drill()
        other = self.tmp / "form.db"
        for text in ("yesterday", "2026-12-22T15:00:00Z",
                     "2026-12-22T15:00:00+05:00"):
            with self.assertRaises(ifc.InterfaceRefused) as caught:
                backup.restore(self.backup_path, other, at=text, replace=True)
            self.assertEqual(caught.exception.code, ifc.ARGUMENT_MISSING)
            self.assertIn("one spelling only", str(caught.exception))
        self.assertFalse(other.exists(), "a refused restore wrote a file")
        self.restore()
        post = self.post(LATER)
        with self.assertRaises(ifc.InterfaceRefused) as caught:
            anchor.accept_restored(self.ledger, post, "the-owner", "r",
                                   at="2026-12-22T15:00:00Z")
        self.assertEqual(caught.exception.code, ifc.ARGUMENT_MISSING)
        self.assertEqual(resume.restore_state(self.conn)["state"], "unaccepted")

    # -- round 6, point 4: every refusal names a way out that works ----------
    def test_every_refusal_of_adopt_set_aside_and_next_names_a_way_out(self):
        import remote_writes
        self.post(AT)
        self.drill()
        self.write_comment()
        self.restore()
        self.accept()
        commands = self.commands(writer=self.writer(), adapter=self.adapter())
        writer = self.writer()

        # 1: the listing fails: no act can tell a failure from an absence, so
        # the text names the cause and the only way out (the tracker answers)
        def down(key):
            raise OSError("the tracker is down")
        self.tracker.read_comments = down
        self.ask(commands, self.put(rid="Q1", verb="reconcile",
                                    tickets=["P-1"]))
        refused = self.ask(commands, self.put(rid="R1", tickets=["P-1"]))
        self.assertEqual(refused.code, "policy_refused")
        self.assertIn("not read since the restore: P-1",
                      refused.payload["detail"])
        with self.assertRaises(remote_writes.RemoteWriteRefused) as caught:
            writer.set_aside(self.adapter(), "P-1", "o", "r", witness=ISSUE)
        self.assertIn("does not answer", str(caught.exception))
        self.tracker.read_comments = _Double.read_comments.__get__(self.tracker)
        self.ask(commands, self.put(rid="Q2", verb="reconcile",
                                    tickets=["P-1"]))
        handed = self.ask(commands, self.put(rid="R2", tickets=["P-1"]))
        self.assertTrue(handed.ok, handed.code)

        # 2: two objects with one key: adopt, set_aside and `next` all say what
        # to do, and doing it settles the key
        self.tracker.comment(ISSUE, "x\nbvh:rw-drill", "bvh:rw-drill")
        self.ask(commands, self.put(rid="Q3", verb="reconcile",
                                    tickets=[ISSUE]))
        refused = self.ask(commands, self.put(rid="R3", tickets=["P-1"]))
        self.assertIn("delete all but one on the tracker, then reconcile",
                      refused.payload["detail"])
        with self.assertRaises(remote_writes.RemoteWriteRefused) as caught:
            writer.adopt(self.adapter(), "bvh:rw-drill", ISSUE, "o", "r")
        self.assertIn("delete all but one on the tracker, then reconcile",
                      str(caught.exception))
        with self.assertRaises(remote_writes.RemoteWriteRefused) as caught:
            writer.set_aside(self.adapter(), "bvh:rw-drill", "o", "r",
                             witness=ISSUE)
        self.assertIn("delete all but one on the tracker, then reconcile",
                      str(caught.exception))
        self.tracker.comments = self.tracker.comments[:-1]
        self.ask(commands, self.put(rid="Q4", verb="reconcile",
                                    tickets=[ISSUE]))
        self.assertEqual(writer.adopt(self.adapter(), "bvh:rw-drill", ISSUE,
                                      "the-owner", "it is ours").state,
                         "CONFIRMED")
        handed = self.ask(commands, self.put(rid="R4", tickets=["P-1"]))
        self.assertTrue(handed.ok, handed.code)

        # 3: the object's content hash was not read: adopt and set_aside name the
        # adapter and what it must deliver, and it does
        self.tracker.comment(ISSUE, "x\nbvh:rw-nohash", "bvh:rw-nohash")
        real = self.tracker.lookup_by_key

        def no_hash(key):
            found = real(key)
            return ifc.Found(found.key, found.remote_id, found.kind, None)
        self.tracker.lookup_by_key = no_hash
        self.ask(commands, self.put(rid="Q5", verb="reconcile",
                                    tickets=[ISSUE]))
        refused = self.ask(commands, self.put(rid="R5", tickets=["P-1"]))
        self.assertIn("body_hash", refused.payload["detail"])
        with self.assertRaises(remote_writes.RemoteWriteRefused) as caught:
            writer.adopt(self.adapter(), "bvh:rw-nohash", ISSUE, "o", "r")
        self.assertIn("body_hash", str(caught.exception))
        with self.assertRaises(remote_writes.RemoteWriteRefused) as caught:
            writer.set_aside(self.adapter(), "bvh:rw-nohash", "o", "r",
                             witness=ISSUE)
        self.assertIn("body_hash", str(caught.exception))
        self.tracker.lookup_by_key = real
        self.ask(commands, self.put(rid="Q6", verb="reconcile",
                                    tickets=[ISSUE]))
        self.assertEqual(writer.adopt(self.adapter(), "bvh:rw-nohash", ISSUE,
                                      "the-owner", "it is ours").state,
                         "CONFIRMED")
        handed = self.ask(commands, self.put(rid="R6", tickets=["P-1"]))
        self.assertTrue(handed.ok, handed.code)

    def test_13_the_board_of_an_unaccepted_restore_shows_held_grants(self):
        # 13: the board and the pack say OUTCOME_UNKNOWN while the restore is
        # unaccepted, never `active` about a grant nothing can use
        import state_service
        self.grant(expires_at="2099-01-01T00:00:00")
        self.post(AT)
        self.drill()
        self.restore()
        self.assertEqual(resume.restore_state(self.conn)["state"], "unaccepted")
        commands = self.commands()
        commands.publish()
        snapshot = state_service.read_snapshot(self.state_root)
        self.assertEqual(
            [one["state"] for one in snapshot.payload["grants"]["value"]],
            ["OUTCOME_UNKNOWN"])
        pack = resume.build(self.conn, register=self.register,
                            leases=self.leases, at=LATER)
        self.assertEqual([one.state for one in pack.entries
                          if one.kind == "grant"], ["OUTCOME_UNKNOWN"])

    def test_15_a_relay_ruling_for_an_owner_shaped_source_is_no_approval(self):
        # 15: the owner's ruling is in the copy, the relay's comes after the
        # restore: a relay word is never an approval, however late it is
        self.register.record_ruling(self.ruling(
            "R-OWNER-88", "github:comment:88",
            created_at="2026-12-22T12:00:00"))
        self.post(AT)
        self.drill()
        self.restore()
        self.accept()
        self.register.record_ruling(ifc.Ruling(
            "R-RELAY-88", "grant", "merge it", "", "github:comment:88",
            "relay", created_at="2027-01-01T00:00:00"))
        with self.assertRaises(ifc.InterfaceRefused) as caught:
            self.register.record_grant(ifc.Grant(
                grant_id="G-RELAY", scope="merge", state="active",
                source_id="github:comment:88", source_kind="owner_comment",
                expires_at="2099-01-01T00:00:00"))
        self.assertEqual(caught.exception.code, ifc.GRANT_CONSUMED)
        self.assertIn("not an owner ruling later than it",
                      str(caught.exception))
        self.assertEqual(self.register.grants("merge"), [])

    def test_a_confirmed_target_from_before_the_restore_is_owed_a_read(self):
        # v5: a comment that landed before the backup on ISSUE is a target the
        # restore cannot vouch for; only a listing shows whether it is still there
        self.write_comment("bvh:rw-old")
        self.post(AT)
        self.drill()
        self.restore()
        self.accept()
        commands = self.commands(writer=self.writer(), adapter=self.adapter())
        answer = self.ask(commands, self.put(rid="Q1", verb="reconcile",
                                             tickets=["P-1"]))
        self.assertIn(ISSUE, answer.payload["missing"])
        self.assertFalse(answer.payload["complete"])
        refused = self.ask(commands, self.put(rid="R1", tickets=["P-1"]))
        self.assertEqual(refused.code, "policy_refused")
        self.assertIn(ISSUE, refused.payload["detail"])
        self.ask(commands, self.put(rid="Q2", verb="reconcile",
                                    tickets=[ISSUE]))
        handed = self.ask(commands, self.put(rid="R2", tickets=["P-1"]))
        self.assertTrue(handed.ok, handed.code)

    def test_the_pin_after_a_restore_names_an_owner_comment(self):
        # point 5: a pin cannot be re-approved by a ruling of itself; the way out
        # is the owner's own comment for that scope
        import test_grant_register as TG
        manifest = self.ledger.import_manifest(
            self.conn, TG.ReplyHost("a" * 40, TG.repo_blobs()), TG.REPO, "main",
            "a" * 40, pusher="the-owner", at=AT)
        self.register.record_grant(ifc.Grant(
            grant_id="G-S2", scope="S2", state="active", source_id="the pin",
            source_kind="g0_manifest", manifest_id=manifest.manifest_id,
            expires_at="2099-01-01T00:00:00"))
        self.post(AT)
        self.drill()
        self.restore()
        self.accept()
        with self.assertRaises(ifc.InterfaceRefused) as caught:
            self.register.record_grant(ifc.Grant(
                grant_id="G-S4", scope="S4", state="active",
                source_id="the pin", source_kind="g0_manifest",
                manifest_id=manifest.manifest_id,
                expires_at="2099-01-01T00:00:00"))
        detail = str(caught.exception)
        self.assertIn("an owner comment for this scope", detail)
        self.assertNotIn("record its ruling", detail)

    # -- round 6, points 3 and 4: the witness, and every text's way out ------
    def test_set_aside_needs_a_witness_and_a_failure_is_not_an_absence(self):
        # v1: a ticket that cannot be read because the tracker is down is not a
        # ticket that is gone; the act names a ticket the tracker answers for
        import remote_writes
        self.post(AT)
        self.drill()
        self.write_comment()
        self.restore()
        self.accept()
        writer = self.writer()
        adapter = self.adapter()

        def down(key):
            raise OSError("the tracker is down")
        real = self.tracker.read_comments
        self.tracker.read_comments = down
        with self.assertRaises(remote_writes.RemoteWriteRefused) as caught:
            writer.set_aside(adapter, "P-1", "the-owner", "moved",
                             witness=ISSUE)
        self.assertIn("does not answer", str(caught.exception))
        self.tracker.read_comments = real
        # ... and the same when only the thing under the act fails that way
        real_ticket = self.tracker.read_ticket

        def down_comments(key):
            if key == "P-1":
                raise OSError("the tracker timed out")
            return real(key)

        def down_ticket(key):
            if key == "P-1":
                raise OSError("the tracker timed out")
            return real_ticket(key)
        self.tracker.read_comments = down_comments
        self.tracker.read_ticket = down_ticket
        with self.assertRaises(remote_writes.RemoteWriteRefused) as caught:
            writer.set_aside(adapter, "P-1", "the-owner", "moved",
                             witness=ISSUE)
        self.assertIn("does not answer", str(caught.exception))
        self.tracker.read_comments = real
        self.tracker.read_ticket = real_ticket
        with self.assertRaises(remote_writes.RemoteWriteRefused) as caught:
            writer.set_aside(adapter, "P-1", "the-owner", "moved")
        self.assertIn("witness", str(caught.exception))
        real_ticket = self.tracker.read_ticket

        def only_issue(key):
            if key != ISSUE:
                raise ifc.InterfaceRefused("TrackerAdapter", "read_ticket",
                                           ifc.POLICY_REFUSED, "404")
            return real_ticket(key)
        self.tracker.read_ticket = only_issue
        with self.assertRaises(remote_writes.RemoteWriteRefused) as caught:
            writer.set_aside(adapter, "P-1", "the-owner", "moved",
                             witness="P-9")
        self.assertIn("witness", str(caught.exception))
        # one readable read of `what` is not an absence
        with self.assertRaises(remote_writes.RemoteWriteRefused) as caught:
            writer.set_aside(adapter, "P-1", "the-owner", "moved",
                             witness=ISSUE)
        self.assertIn("can still be read", str(caught.exception))

        def gone(key):
            if key == "P-1":
                raise ifc.InterfaceRefused("TrackerAdapter", "read_comments",
                                           ifc.POLICY_REFUSED, "404")
            return real(key)
        self.tracker.read_comments = gone
        self.assertEqual(writer.set_aside(adapter, "P-1", "the-owner", "moved",
                                          witness=ISSUE), "P-1")
        row = self.conn.execute(
            "SELECT payload FROM events WHERE entity_type='set_aside'"
        ).fetchone()
        self.assertEqual(json.loads(row["payload"])["witness"], ISSUE)

    def test_a_set_aside_act_counts_only_after_the_latest_restore(self):
        # v3: the second restore is a later history; the act spent on the first
        # one does not cover it, so P-1 is owed a read again
        self.post(AT)
        self.drill()
        self.restore()
        self.accept()
        real_comments = self.tracker.read_comments
        real_ticket = self.tracker.read_ticket

        def gone_comments(key):
            if key == "P-1":
                raise ifc.InterfaceRefused("TrackerAdapter", "read_comments",
                                           ifc.POLICY_REFUSED, "404")
            return real_comments(key)

        def gone_ticket(key):
            if key == "P-1":
                raise ifc.InterfaceRefused("TrackerAdapter", "read_ticket",
                                           ifc.POLICY_REFUSED, "404")
            return real_ticket(key)
        self.tracker.read_comments = gone_comments
        self.tracker.read_ticket = gone_ticket
        self.writer().set_aside(self.adapter(), "P-1", "the-owner", "moved",
                                witness=ISSUE)
        self.backup_path = self.tmp / "backups" / "second.db"
        self.drill()
        self.restore()
        self.accept()
        self.tracker.read_comments = real_comments
        self.tracker.read_ticket = real_ticket
        commands = self.commands(writer=self.writer(), adapter=self.adapter())
        self.ask(commands, self.put(rid="Q1", verb="reconcile"))
        refused = self.ask(commands, self.put(rid="R1", tickets=["P-1"]))
        self.assertEqual(refused.code, "policy_refused")
        self.assertIn("not read since the restore: P-1",
                      refused.payload["detail"])

    def test_a_ticket_set_aside_that_can_be_read_again_is_required_again(self):
        # v2 / next checks again: the act said the tracker no longer answers for
        # P-1; when it does, the act is spent and work waits for a read
        self.post(AT)
        self.drill()
        self.restore()
        self.accept()
        commands = self.commands(writer=self.writer(), adapter=self.adapter())
        real_comments = self.tracker.read_comments
        real_ticket = self.tracker.read_ticket

        def gone_comments(key):
            if key == "P-1":
                raise ifc.InterfaceRefused("TrackerAdapter", "read_comments",
                                           ifc.POLICY_REFUSED, "404")
            return real_comments(key)

        def gone_ticket(key):
            if key == "P-1":
                raise ifc.InterfaceRefused("TrackerAdapter", "read_ticket",
                                           ifc.POLICY_REFUSED, "404")
            return real_ticket(key)
        self.tracker.read_comments = gone_comments
        self.tracker.read_ticket = gone_ticket
        self.writer().set_aside(self.adapter(), "P-1", "the-owner", "moved",
                                witness=ISSUE)
        handed = self.ask(commands, self.put(rid="R1", tickets=["P-1"]))
        self.assertTrue(handed.ok, handed.code)
        # the tracker answers for P-1 again: the act is spent, so work waits for
        # a reconcile that reads it
        self.tracker.read_comments = real_comments
        self.tracker.read_ticket = real_ticket
        refused = self.ask(commands, self.put(rid="R2", tickets=["P-1"]))
        self.assertEqual(refused.code, "policy_refused")
        self.assertIn("set aside", refused.payload["detail"])
        self.ask(commands, self.put(rid="Q2", verb="reconcile",
                                    tickets=["P-1"]))
        handed = self.ask(commands, self.put(rid="R3", tickets=["P-1"]))
        self.assertTrue(handed.ok, handed.code)

    # -- round 7, point 6: a held row is the question, from any source --------
    def test_a_second_record_of_a_held_source_is_refused_even_from_a_fresh_ruling(self):
        # n5: the held row is answered by decide_grant, not by a second record
        self.grant(expires_at="2099-01-01T00:00:00")
        self.post(AT)
        self.drill()
        self.restore()
        self.accept()
        self.assertEqual(self.register.grant("G-24H").state, "OUTCOME_UNKNOWN")
        self.register.record_ruling(self.ruling(
            "R-FRESH-24", created_at="2027-01-01T00:00:00"))
        with self.assertRaises(ifc.InterfaceRefused) as caught:
            self.mk("G-HELD-AGAIN")
        self.assertEqual(caught.exception.code, ifc.GRANT_CONSUMED)
        self.assertIn("decide_grant", str(caught.exception))

    # -- round 8, point 1: the evidence is what claim wrote -------------------
    def test_a_hashless_attempt_killed_after_the_call_is_still_an_attempt(self):
        # a1: claim marked, the call ran, the process died before the return
        # mark: the marks are the row and the lease, not written_at
        import remote_writes
        writer = self.writer()
        real_after = writer._after

        def die(*args, **kwargs):
            raise SystemExit()
        real_lookup = self.tracker.lookup_by_key
        self.tracker.lookup_by_key = lambda key: ifc.Found(
            key, real_lookup(key).remote_id, real_lookup(key).kind, None)
        writer._after = die
        try:
            with self.assertRaises(SystemExit):
                writer.send(self.adapter(), lambda gated, key: gated.comment(
                    ISSUE, remote_writes.body_with_key("x", key), key),
                    kind="comment", target=ISSUE, body="x", key="bvh:rw-k",
                    ticket_key=ISSUE)
        finally:
            writer._after = real_after
        row = self.conn.execute(
            "SELECT i.body_ref, r.written_at FROM remote_write_intents i "
            "LEFT JOIN remote_write_results r USING(intent_id) "
            "WHERE i.key='bvh:rw-k'").fetchone()
        self.assertEqual(row["written_at"], None, dict(row))
        self.assertTrue(str(row["body_ref"] or "").startswith("lease:"))
        outcomes = [one for one in writer.reconcile(self.adapter())
                    if one.intent.key == "bvh:rw-k"]
        self.assertEqual([one.intent.state for one in outcomes], ["CONFIRMED"],
                         [(one.intent.state, one.why) for one in outcomes])
        self.assertIn(remote_writes.NOT_COMPARED, outcomes[0].result.read_back)
        self.assertNotIn("did not attempt", outcomes[0].why)

    # -- round 8, point 4: held requests run first, in arrival order ----------
    def test_held_handler_requests_run_first_in_the_order_of_arrival(self):
        import state_service
        self.post(AT)
        self.drill()
        self.restore()
        did = []

        def loop_step(conn, store, request):
            did.append(request.request_id)
            return {"applied": True}
        commands = self.commands(handlers={"loop_step": loop_step})
        for index in range(450):
            self.put(rid="A%03d" % index, verb="loop_step")
        self.put(rid="Z1", verb="init")
        answers, named = commands.take()
        self.assertEqual(answers, [], answers)
        # rule Q: the front holds, and every held fact behind it is named once
        self.assertEqual(len(commands.held), 450, len(commands.held))
        commands.take()
        commands.take()
        # each request is named once, however many ticks it waits
        self.assertEqual(len(commands.held), 450, len(commands.held))
        self.assertEqual(len(set(commands.held)), 450)
        # a request that arrives after them and sorts before them waits behind
        # them; the tick's reserve is what lets it in at all (r9, e1)
        self.put(rid="0NEW", verb="loop_step")
        commands = self.commands(handlers={"loop_step": loop_step})
        self.accept()
        first = [one.request_id for one in commands.take()[0]]
        # rule Q: the queue is the writer's number and the name, so the hand id
        # that sorts first runs first, and the rest follow it
        self.assertEqual(first[:2], ["0NEW", "A000"])
        for _tick in range(4):
            commands.take()
        self.assertEqual(did[:3], ["0NEW", "A000", "A001"])
        self.assertEqual(sorted(did),
                         sorted(["A%03d" % index for index in range(450)]
                                + ["0NEW"]))
        self.assertNotIn("Z1", did)

    # -- round 8, point 2 (b): held requests run in the order they were claimed -
    def test_held_requests_run_in_the_order_they_were_written(self):
        # a fixed clock makes every received_at one second: rule Q orders the
        # queue by the writer's number, and a hand id by its name
        self.post(AT)
        self.drill()
        self.restore()
        did = []

        def loop_step(conn, store, request):
            did.append(request.request_id)
            return {"applied": True}
        commands = self.commands(handlers={"loop_step": loop_step},
                                 clock=lambda: AT)
        for rid in ("H3", "H2", "H1"):
            self.put(rid=rid, verb="loop_step", revision=0)
            commands.take()
        self.assertEqual(len(commands.held), 3, commands.held)
        self.accept()
        for _tick in range(2):
            commands.take()
        self.assertEqual(did, ["H1", "H2", "H3"])

    # -- round 10, point 1: a folder away for a tick loses nothing ------------
    def test_a_folder_away_for_a_tick_keeps_its_facts(self):
        # g1: the spool folder is gone for a tick, before and after the act
        self.post(AT)
        self.drill()
        self.restore()
        did = []

        def loop_step(conn, store, request):
            did.append(request.request_id)
            return {"applied": True}
        commands = self.commands(handlers={"loop_step": loop_step})
        for index in range(3):
            self.put(rid="H%d" % index, verb="loop_step")
        commands.take()
        folder = self.spool / "S-1"
        away = self.tmp / "away"
        folder.rename(away)
        named = []
        for _tick in range(2):        # one front a tick: the front is named
            named.extend(commands.take()[1])
        gone = [one for one in named if "file is gone" in str(one.get("why"))]
        self.assertEqual([one["request_id"] for one in gone], ["H0"], named)
        self.assertEqual(len(gone), 1, "the front is named once, not each tick")
        rows = [tuple(one) for one in self.conn.execute(
            "SELECT request_id, state FROM spool_requests ORDER BY rowid")]
        # rule Q2: only the folder's front was ever touched
        self.assertEqual([one[1] for one in rows], ["received"], rows)
        away.rename(folder)
        self.accept()
        for _tick in range(3):
            commands.take()
        self.assertEqual(did, ["H0", "H1", "H2"])
        for index in range(3):
            self.assertTrue(
                (folder / ("ans-H%d.json" % index)).is_file(), index)

    def test_a_file_put_back_after_the_act_runs(self):
        # g2: the session folder is away after the act, then back
        self.post(AT)
        self.drill()
        self.restore()
        did = []

        def loop_step(conn, store, request):
            did.append(request.request_id)
            return {"applied": True}
        commands = self.commands(handlers={"loop_step": loop_step})
        self.put(rid="H1", verb="loop_step")
        commands.take()
        self.accept()
        folder = self.spool / "S-1"
        away = self.tmp / "away"
        folder.rename(away)
        self.assertIn(("S-1", "H1"), commands.held)
        self.assertTrue(any("file is gone" in str(one.get("why"))
                            for one in commands.take()[1]))
        self.assertEqual(did, [])
        away.rename(folder)
        for _tick in range(2):
            commands.take()
        self.assertEqual(did, ["H1"])
        self.assertTrue((folder / "ans-H1.json").is_file())

    def test_an_away_row_is_the_front_and_stops_its_folder(self):
        import state_service
        self.post(AT)
        self.drill()
        self.restore()

        def loop_step(conn, store, request):
            return {"applied": True}
        commands = self.commands(handlers={"loop_step": loop_step})
        for rid in ("A000", "A001", "A002"):
            self.put(rid=rid, verb="loop_step")
        commands.take()
        folder = self.spool / "S-1"
        (folder / "req-A000.json").unlink()
        commands.take()          # the away row is the front (rule Q2)
        self.accept()
        commands.take()
        self.assertFalse((folder / "ans-A001.json").is_file())
        self.assertFalse((folder / "ans-A002.json").is_file())
        self.assertFalse((folder / "ans-A000.json").is_file())
        rows = self.conn.execute(
            "SELECT state FROM spool_requests WHERE request_id='A000'"
        ).fetchone()
        self.assertEqual(rows[0], "received")
        # its way out is the file: put it back and the whole folder runs
        state_service.write_request(self.spool, ifc.StateRequest(
            request_id="A000", sid="S-1", verb="loop_step",
            register_revision=0, payload={}, requested_at=AT))
        for _tick in range(2):
            commands.take()
        self.assertTrue((folder / "ans-A000.json").is_file())
        self.assertTrue((folder / "ans-A001.json").is_file())
        self.assertTrue((folder / "ans-A002.json").is_file())

    # -- round 10, point 2: an unreadable marker holds a fact -----------------
    def test_a_marker_unreadable_and_repaired_runs_the_held_fact(self):
        import state_service
        self.post(AT)
        self.drill()
        self.restore()
        did = []

        def loop_step(conn, store, request):
            did.append(request.request_id)
            return {"applied": True}
        commands = self.commands(handlers={"loop_step": loop_step})
        self.conn.execute(
            "INSERT INTO restore_drills(id, at, backup_id, outcome, notes) "
            "VALUES('drill-rowless', '2026-12-22T15:00:00', NULL, 'passed', "
            "'x')")
        self.conn.commit()
        self.put(rid="H1", verb="loop_step")
        state_service.write_request(self.spool, ifc.StateRequest(
            request_id="N1", sid="S-tickets", verb="next",
            register_revision=0, payload={}, requested_at=AT))
        answers, named = commands.take()
        self.assertEqual([(one.request_id, one.code) for one in answers],
                         [("N1", ifc.SCHEMA_REFUSED)], answers)
        self.assertIn(("S-1", "H1"), commands.held)
        self.assertEqual(did, [])
        # the marker is readable again, and the restore accepted
        self.conn.execute("DELETE FROM restore_drills WHERE id='drill-rowless'")
        self.conn.commit()
        self.accept()
        for _tick in range(2):
            commands.take()
        self.assertEqual(did, ["H1"])
        self.assertTrue((self.spool / "S-1" / "ans-H1.json").is_file())


    def test_a_held_request_that_runs_gets_its_answer_file(self):
        # a1: the sender waits for the answer file, not for a restart
        import state_service
        self.post(AT)
        self.drill()
        self.restore()
        did = []

        def loop_step(conn, store, request):
            did.append(request.request_id)
            return {"applied": True}
        commands = self.commands(handlers={"loop_step": loop_step})
        self.put(rid="H1", verb="loop_step")
        answers, named = commands.take()
        self.assertEqual(answers, [])
        self.assertIn(("S-1", "H1"), commands.held)
        self.accept()
        answers, named = commands.take()
        self.assertEqual(did, ["H1"])
        self.assertTrue(answers and answers[0].ok, answers)
        self.assertTrue((self.spool / "S-1" / "ans-H1.json").is_file())
        self.assertEqual(list(commands.unsettled), [])
        self.assertTrue(state_service.read_answer(self.spool, "S-1", "H1").ok)
        self.assertEqual(commands.held, [("S-1", "H1")])

    def test_a_held_request_whose_file_is_gone_is_named_and_waits(self):
        import state_service
        self.post(AT)
        self.drill()
        self.restore()
        did = []

        def loop_step(conn, store, request):
            did.append(request.request_id)
            return {"applied": True}
        commands = self.commands(handlers={"loop_step": loop_step})
        self.put(rid="%020d-H1" % 1, verb="loop_step")
        for index in range(210):
            self.put(rid="%020d-Z%03d" % (10 + index, index),
                     verb="loop_step")
        commands.take()
        commands.take()
        (self.spool / "S-1" / ("req-%020d-H1.json" % 1)).unlink()
        self.put(rid="I1", verb="init")
        self.accept()
        # a restart: only the rows can say that H1 waits, and it waits as
        # received — a file that is away is no reason to lose the fact
        self.assertIn(("S-1", "%020d-H1" % 1), commands.held)
        commands.close()
        commands = self.commands(handlers={"loop_step": loop_step})
        named = []
        for _tick in range(5):
            named.extend(commands.take()[1])
        self.assertTrue(any("file is gone" in str(one.get("why") or one)
                            for one in named), named)
        self.assertNotIn("H1", did)
        self.assertNotIn("A000", did, "rule Q2: nothing behind the front runs")
        rows = [tuple(one) for one in self.conn.execute(
            "SELECT state FROM spool_requests WHERE request_id=?",
            ("%020d-H1" % 1,))]
        self.assertEqual([one[0] for one in rows], ["received"], rows)
        # rule Q2: the rest of the folder is still the queue, not settled
        self.assertNotIn(("S-1", "%020d-H1" % 1),
                         list(commands.unsettled))

    # -- round 9, point 2: an unreadable marker stops nothing -----------------
    def test_an_unreadable_restore_marker_does_not_stop_the_tick(self):
        import state_service
        self.conn.execute(
            "INSERT INTO restore_drills(id, at, backup_id, outcome, notes) "
            "VALUES('drill-rowless', '2026-12-22T15:00:00', NULL, 'passed', "
            "'x')")
        self.conn.commit()
        commands = self.commands()
        self.put(rid="I1", verb="init")
        answers, named = commands.take()      # no exception out of the tick
        self.assertTrue(answers, named)
        self.assertFalse(answers[0].ok)
        self.assertEqual(answers[0].code, ifc.SCHEMA_REFUSED)
        self.assertIn("restore marker cannot be read",
                      str(answers[0].payload.get("detail")))
        snapshot = state_service.read_snapshot(self.state_root)
        self.assertTrue(snapshot.payload, "the board was published")

    # -- round 9, point 3: a tick keeps places for the new files --------------
    def test_a_tick_keeps_places_for_a_new_request(self):
        # rule Q: a folder of failing rows costs one place a round, so a new
        # request in another folder runs in the same tick
        import state_commands
        self.post(AT)
        self.drill()
        self.restore()
        commands = self.commands()
        for index in range(201):
            self.put(rid="B%03d" % index, verb="init")
        real = state_commands.StateCommands._record

        def die(*args, **kwargs):
            raise OSError("killed before the record")
        state_commands.StateCommands._record = die
        try:
            commands.take()
        finally:
            state_commands.StateCommands._record = real
        waiting = self.conn.execute(
            "SELECT COUNT(*) FROM spool_requests WHERE state='received'"
        ).fetchone()[0]
        self.assertEqual(waiting, 1, waiting)     # the front, one place a tick
        import state_service
        state_service.write_request(self.spool, ifc.StateRequest(
            request_id="I2", sid="S-other", verb="init",
            register_revision=0, payload={}, requested_at=AT))
        answers, named = self.commands().take()
        self.assertIn("I2", [one.request_id for one in answers])
        read_bytes = type(self.spool).read_bytes
        owner = type(self.spool)
        had_own = "read_bytes" in owner.__dict__

        def locked(path):
            if "req-B" in path.name:
                raise PermissionError("held open")
            return read_bytes(path)
        type(self.spool).read_bytes = locked
        try:
            self.put(rid="I1", verb="init")
            commands.take()
        finally:
            # never leave the subclass with an attribute of its own: another
            # test patches Path.read_bytes and a shadow here would hide it
            if had_own:
                owner.read_bytes = owner.__dict__["read_bytes"]
            else:
                del owner.read_bytes
        self.assertTrue((self.spool / "S-1" / "ans-I1.json").is_file(),
                        "the new request waited behind the failing ones")

    # -- round 8, point 5: a handler records a fact, not a request for work ---
    def test_a_handler_request_is_not_judged_by_revision_or_resume(self):
        import state_service
        pack = resume.build(self.conn, register=self.register, leases=self.leases,
                            at=AT, session_sid="S-1", ledger=self.ledger)
        self.post(AT)
        self.drill()
        self.restore()
        did = []

        def loop_step(conn, store, request):
            did.append(request.request_id)
            return {"applied": True, "revision": request.register_revision}
        commands = self.commands(handlers={"loop_step": loop_step})
        self.assertGreater(self.register.revision("P-1"), 0)
        # held: an old revision and an old resume hash are no reason to refuse
        self.put(rid="H1", verb="loop_step", ticket="P-1", revision=0,
                 resume_hash=pack.sha256)
        answers, named = commands.take()
        self.assertEqual(answers, [], answers)
        self.assertIn(("S-1", "H1"), commands.held)
        self.accept()
        answers, named = commands.take()
        self.assertEqual(did, ["H1"], (did, [(one.request_id, one.code)
                                             for one in answers]))
        self.assertTrue(answers and answers[0].ok, answers)
        self.assertEqual(answers[0].payload["revision"], 0)

    def test_a_result_without_the_lease_mark_is_no_attempt(self):
        # k1: an older store can hold a result row with no claim mark; the row
        # alone is no evidence (this store was never restored)
        import remote_writes
        writer = self.writer()
        digest = remote_writes.body_hash("x\nbvh:rw-hand")
        self.conn.execute(
            "INSERT INTO remote_write_intents(intent_id, key, kind, state, "
            "target, key_placement, ticket_key, run_id, body_hash, body_ref, "
            "created_by, created_at) VALUES('rw-hand', 'bvh:rw-hand', "
            "'comment', 'OUTCOME_UNKNOWN', 'P-7', 'comment:last-line', 'P-7', "
            "NULL, ?, NULL, 'o', ?)", (digest, AT))
        self.conn.execute(
            "INSERT INTO remote_write_results(intent_id, outcome, remote_id, "
            "read_back, body_hash, written_at, confirmed_at, reconcile_seq) "
            "VALUES('rw-hand', 'OUTCOME_UNKNOWN', NULL, NULL, ?, NULL, NULL, 0)",
            (digest,))
        self.conn.commit()
        self.tracker.comment(ISSUE, "x\nbvh:rw-hand", "bvh:rw-hand")
        outcomes = [one for one in writer.reconcile(self.adapter())
                    if one.intent.key == "bvh:rw-hand"]
        self.assertEqual([one.intent.state for one in outcomes],
                         ["OUTCOME_UNKNOWN"],
                         [(one.intent.state, one.why) for one in outcomes])
        self.assertIn("another ticket", outcomes[0].why)


_TEMPLATE = []
_TEMPLATE_COMMENTS = []


def restored_store():
    """One restored, accepted store per process; a test copies it instead.

    Building a drill and a restore costs about a second, and the tests that only
    read the state it leaves change nothing, so they share one copy: the same
    store is written once and every test gets its own directory.
    """
    if _TEMPLATE:
        return _TEMPLATE[0]
    import shutil
    import tempfile

    import backup
    import incidents_migrate
    import session_import
    import state_service

    root = Path(tempfile.mkdtemp(prefix="bvh-p01-template-"))
    db = root / "state" / "control.db"
    db.parent.mkdir(parents=True)
    ledger = ledger_module.Ledger.create(db)
    try:
        conn = ledger.connection()
        (db.parent / "incidents.json").write_text(
            '{"schema": "bvh.incidents/v1", "incidents": []}',
            encoding="utf-8")
        incidents_migrate.import_json(conn)
        session_import.import_bootstrap(
            conn, [{"name": ">> s1/a", "host_session_id": "S-1"}],
            lambda i: {"session_id": i, "name": ">> s1/a"})
        ledger.create_ticket(conn, "P-1", "a ticket", at=AT)
        for step in ("PLAN_PUBLISHED", "PLAN_VERIFIED", "CODING"):
            ledger.advance_ticket(
                conn, "P-1", step,
                ledger.current_revision(conn, "ticket", "P-1"), at=AT)
        register = grant_register.AuthorityRegister(ledger)
        register.record_grant(ifc.Grant(
            grant_id="G-24H", scope="merge", state="active",
            source_id="github:comment:24", source_kind="owner_comment",
            expires_at="2099-01-01T00:00:00"))
        tracker = _Double()
        anchor.post(ledger, tracker, ANCHOR_ISSUE, at=AT,
                    author="governor-bot")
        spool = root / "spool"
        spool.mkdir()
        state_root = root / "sr"
        state_root.mkdir()
        backup_path = root / "backups" / "drill.db"
        backup.take(ledger, backup_path, at=AT)
        leases = lease_store.LeaseStore(db)
        leases.close()
        ledger.close()
        backup.restore(backup_path, db, at=LATER, replace=True)
        ledger = ledger_module.Ledger.open(db)
        register = grant_register.AuthorityRegister(ledger)
        post = anchor.post(ledger, tracker, ANCHOR_ISSUE, at=LATER,
                           author="governor-bot")
        anchor.accept_restored(ledger, post, "the-owner", "the drill")
        ledger.close()
        for leftover in (root / "backups",):
            shutil.rmtree(leftover, ignore_errors=True)
    finally:
        try:
            ledger.close()
        except Exception:
            pass
    _TEMPLATE.append(root)
    _TEMPLATE_COMMENTS.extend(tracker.comments)
    return root


class Shared(_Helpers):
    """The restored, accepted store, copied per test; nothing is built twice.

    It carries `Restore`'s helpers and none of its tests: the situations here
    need the state a drill leaves, not a drill of their own.
    """

    def setUp(self):
        # no throwaway store: the template is copied and opened, nothing else
        import shutil
        import tempfile
        self.tmp = Path(tempfile.mkdtemp(prefix="bvh-p01-shared-"))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        shutil.copytree(restored_store(), self.tmp, dirs_exist_ok=True)
        self.db = self.tmp / "state" / "control.db"
        self.ledger = ledger_module.Ledger.open(self.db)
        self.addCleanup(self.ledger.close)
        self.conn = self.ledger.connection()
        self.register = grant_register.AuthorityRegister(self.ledger)
        self.leases = lease_store.LeaseStore(self.db)
        self.addCleanup(self.leases.close)
        self.spool = self.tmp / "spool"
        self.state_root = self.tmp / "sr"
        self.tracker = _Double()
        self.tracker.comments = list(_TEMPLATE_COMMENTS)
        self.backup_path = self.tmp / "backups" / "shared.db"

    # -- the read-only ones, on the shared store ----------------------------
    def test_D_a_listing_that_failed_is_not_read_and_not_complete(self):
        self.post(AT)
        self.drill()
        self.restore()
        self.accept()
        commands = self.commands(writer=self.writer(), adapter=self.adapter())

        def down(key):
            raise OSError("the tracker is down")

        self.tracker.read_comments = down
        answer = self.ask(commands, self.put(rid="Q1", verb="reconcile",
                                             tickets=[ISSUE]))
        self.assertEqual([one["why"] for one in answer.payload["found"]],
                         ["listing:not-checked"])
        self.assertEqual(answer.payload["read"], [])
        self.assertFalse(answer.payload["complete"])
        refused = self.ask(commands, self.put(rid="R1", tickets=["P-1"]))
        self.assertIn("not read since the restore", refused.payload["detail"])

    def test_an_empty_listing_is_read_unless_a_written_row_contradicts_it(self):
        import remote_writes
        writer = self.writer()
        # an honest ticket with no comments: read, nothing found
        self.assertEqual(writer.drift(self.adapter(), "P-1"), [])
        # ... but an empty listing over a row this store wrote is no read at all
        self.write_comment()
        self.tracker.read_comments = lambda key: []
        findings = writer.drift(self.adapter(), ISSUE)
        self.assertEqual([one.kind for one in findings], ["listing:emptied"])
        self.assertIn("listing:emptied", remote_writes.LISTING_UNREAD)

    def test_adopt_refuses_a_key_with_no_object_two_objects_or_a_row(self):
        import remote_writes
        writer = self.writer()
        adapter = self.adapter()
        with self.assertRaises(remote_writes.RemoteWriteRefused) as caught:
            writer.adopt(adapter, "bvh:rw-missing", ISSUE, "o", "r")
        self.assertEqual(caught.exception.code, ifc.KEY_LOOKUP_MISSING)
        for _ in (1, 2):
            self.tracker.comment(ISSUE, "x", "bvh:rw-twin")
        with self.assertRaises(remote_writes.RemoteWriteRefused) as caught:
            writer.adopt(adapter, "bvh:rw-twin", ISSUE, "o", "r")
        self.assertEqual(caught.exception.code, ifc.DUPLICATE_EVENT)
        writer.begin(adapter, "comment", ISSUE, key="bvh:rw-row", body="x")
        with self.assertRaises(remote_writes.RemoteWriteRefused) as caught:
            writer.adopt(adapter, "bvh:rw-row", ISSUE, "o", "r")
        self.assertEqual(caught.exception.code, ifc.REQUEST_ID_REUSED)

    def test_set_aside_refuses_what_can_still_be_read(self):
        import remote_writes
        self.write_comment()
        writer = self.writer()
        with self.assertRaises(remote_writes.RemoteWriteRefused) as caught:
            writer.set_aside(self.adapter(), "bvh:rw-drill", "o", "r",
                             witness=ISSUE)
        self.assertEqual(caught.exception.code, ifc.POLICY_REFUSED)
        self.assertIn("adopt it", str(caught.exception))

    def test_a_forged_answer_file_is_overwritten_when_no_restore_happened(self):
        # f1: without a restore the base's behaviour stays — the row wins and
        # the file is replaced; only a restored store reads it as "not applied"
        import state_service
        request = self.put(rid="R1", tickets=["P-1"])
        commands = self.commands()
        first = self.ask(commands, request)
        forged = self.spool / "S-1" / "ans-R1.json"
        forged.write_text(
            '{"schema": "bvh.state-answer/v1", "request_id": "R1", "ok": true, '
            '"code": null, "payload": {"forged": true}, "answered_at": "x", '
            '"register_revision": 0}', encoding="utf-8")
        # after a restart every file is looked at again: the row wins
        self.commands().take()
        again = state_service.read_answer(self.spool, "S-1", "R1")
        self.assertEqual(again.payload, first.payload)
        self.assertNotIn("forged", again.payload)

    def test_anchor_keys_are_left_to_the_anchor(self):
        # b8: a chain-head comment is not an orphan of the write path
        self.post(AT)
        self.post(LATER)
        self.drill()
        self.restore()
        self.accept()
        self.assertGreaterEqual(self.tracker.count(ANCHOR_ISSUE), 1)
        findings = self.writer().drift(self.adapter(), ANCHOR_ISSUE)
        self.assertTrue(findings, "the anchor comments are named, never hidden")
        self.assertEqual({one.kind for one in findings},
                         {"comment:anchor-key"})
        self.assertEqual({one.key for one in findings}, {""})
        self.assertIn("anchor.py", findings[0].why)
        for one in findings:
            self.assertNotIn(one.kind, ("comment:no-intent",
                                        "comment:duplicate"))

    def test_B_next_needs_a_reconcile_since_the_restore(self):
        commands = self.commands(writer=self.writer(), adapter=self.adapter())
        refused = self.ask(commands, self.put(rid="R1", tickets=["P-1"]))
        self.assertEqual(refused.code, "policy_refused")
        self.assertIn("no reconcile has run since the restore",
                      refused.payload["detail"])
        self.assertIn("not read since the restore: P-1",
                      refused.payload["detail"])

    def test_a_ruling_without_its_own_time_is_refused_after_a_restore(self):
        with self.assertRaises(ifc.InterfaceRefused) as caught:
            self.register.record_ruling(self.ruling("R-NOTIME"))
        self.assertEqual(caught.exception.code, ifc.ARGUMENT_MISSING)
        self.assertIn("created_at", str(caught.exception))

    # -- the twelve mutants of round 5 -------------------------------------
    def test_7_complete_is_false_while_an_object_is_unaccounted(self):
        # 7: an unaccounted object on the tracker: the board is not complete
        self.drill()
        self.write_comment()
        self.restore()
        commands = self.commands(writer=self.writer(), adapter=self.adapter())
        answer = self.ask(commands, self.put(rid="Q1", verb="reconcile",
                                             tickets=["P-1", ISSUE]))
        self.assertEqual([one["key"] for one in answer.payload["unaccounted"]],
                         ["bvh:rw-drill"])
        self.assertFalse(answer.payload["complete"])

    def test_8_complete_is_false_while_a_ticket_is_unread(self):
        # 8: this request's own ticket is read; another live one, known before
        # the restore, is not
        self.backup_path = self.tmp / "backups" / "eight.db"
        self.ledger.create_ticket(self.conn, "P-2", "t", at=AT)
        for step in ("PLAN_PUBLISHED", "PLAN_VERIFIED", "CODING"):
            self.ledger.advance_ticket(
                self.conn, "P-2", step,
                self.ledger.current_revision(self.conn, "ticket", "P-2"),
                at=AT)
        self.drill()
        self.restore()
        self.accept()
        commands = self.commands(writer=self.writer(), adapter=self.adapter())
        answer = self.ask(commands, self.put(rid="Q1", verb="reconcile",
                                             tickets=["P-1"]))
        self.assertEqual(answer.payload["read"], ["P-1"])
        self.assertEqual(answer.payload["missing"], ["P-2"])
        self.assertFalse(answer.payload["complete"])

    def test_9_a_reconcile_that_cannot_be_read_is_not_complete(self):
        # 9: the drift raises: the ticket is not read and nothing is complete
        self.tracker.read_comments = _raising
        commands = self.commands(writer=self.writer(), adapter=self.adapter())
        answer = self.ask(commands, self.put(rid="Q1", verb="reconcile",
                                             tickets=["P-1"]))
        self.assertEqual(answer.payload["read"], [])
        self.assertFalse(answer.payload["complete"])
        self.assertIn("P-1", answer.payload["missing"])

    def test_13_the_board_shows_a_held_grant_as_unknown(self):
        # 13: the pack and the board say OUTCOME_UNKNOWN, never `active`
        import state_service
        self.commands().publish()
        snapshot = state_service.read_snapshot(self.state_root)
        grants = snapshot.payload["grants"]["value"]
        self.assertEqual([one["state"] for one in grants], ["OUTCOME_UNKNOWN"])

    def test_15_a_ruling_by_another_author_opens_nothing(self):
        # 15: only the owner's own word is an approval; a relay's later word is
        # not, and no grant of that source is ever usable
        self.register.record_ruling(ifc.Ruling(
            "R-RELAY", "grant", "merge it", "", "github:comment:88", "relay",
            created_at="2027-01-01T00:00:00"))
        refused = None
        try:
            self.register.record_grant(ifc.Grant(
                grant_id="G-RELAY", scope="merge", state="active",
                source_id="github:comment:88", source_kind="owner_comment",
                expires_at="2099-01-01T00:00:00"))
        except ifc.InterfaceRefused as exc:
            refused = exc
        self.assertIsNotNone(refused, "a relay ruling opened a grant")
        self.assertEqual(self.register.grants("merge"), [])

    def test_16_the_second_reconcile_event_holds_only_its_own(self):
        # 16: the event is what its own request saw; the aggregate is derived
        import json
        commands = self.commands(writer=self.writer(), adapter=self.adapter())
        self.ask(commands, self.put(rid="Q1", verb="reconcile",
                                    tickets=["P-1"]))
        self.ask(commands, self.put(rid="Q2", verb="reconcile",
                                    tickets=[ISSUE]))
        rows = self.conn.execute(
            "SELECT payload FROM events WHERE entity_type='spool_request' AND "
            "json_extract(payload, '$.verb')='reconcile' ORDER BY seq DESC "
            "LIMIT 1").fetchall()
        own = json.loads(rows[0]["payload"])["answer"]
        self.assertEqual(own["read"], [ISSUE])
        self.assertNotIn("P-1", own["read"])

    def test_11_adopt_refuses_an_answer_about_another_key(self):
        # 11: the lookup must answer the key that was asked for
        class Elsewhere(_Double):
            def lookup_by_key(self, intent_key):
                return ifc.Found("bvh:rw-other", "c9", "comment", "0" * 64)

        self.tracker = Elsewhere()
        self.tracker.comment(ISSUE, "x", "bvh:rw-drill")
        with self.assertRaises(remote_writes.RemoteWriteRefused) as caught:
            self.writer().adopt(self.adapter(), "bvh:rw-drill", ISSUE,
                                "the-owner", "the drill")
        self.assertEqual(caught.exception.code, ifc.ADAPTER_UNKNOWN)

    def test_12_adopt_refuses_a_row_that_appeared_under_the_key(self):
        # 12: the early check passed, the row is there when the unit runs
        self.tracker.comment(ISSUE, "x", "bvh:rw-late")
        self.writer().begin(self.adapter(), "comment", ISSUE,
                            key="bvh:rw-late", body="x")
        writer = self.writer()
        writer.intent_by_key = lambda key: None
        with self.assertRaises(remote_writes.RemoteWriteRefused) as caught:
            writer.adopt(self.adapter(), "bvh:rw-late", ISSUE, "o", "r")
        self.assertEqual(caught.exception.code, ifc.REQUEST_ID_REUSED)

    def test_20_a_status_object_does_not_empty_a_comment_listing(self):
        # 20: only a comment-kind row contradicts an empty listing
        import remote_writes
        writer = self.writer()
        writer.send(self.adapter(), lambda gated, intent: gated.comment(
            ISSUE, remote_writes.body_with_key("x", intent), intent),
            kind="status_write", target=ISSUE, body="x", key="bvh:rw-status",
            ticket_key=ISSUE)
        self.tracker.read_comments = lambda key: []
        self.assertEqual(writer.drift(self.adapter(), ISSUE), [])

    # -- round 6: one reading, shared by `settle` and `send` ---------------
    def test_p_b_s1_a_listing_that_shows_the_key_keeps_the_send_in_doubt(self):
        # s1: the lookup lags the listing; sending again would make a duplicate
        self.tracker.comment(ISSUE, "x\nbvh:rw-drill", "bvh:rw-drill")

        def missing(key):
            raise ifc.InterfaceRefused("TrackerAdapter", "lookup_by_key",
                                       ifc.KEY_LOOKUP_MISSING, key)
        self.tracker.lookup_by_key = missing
        outcome = self.write_comment()
        self.assertFalse(outcome.sent, outcome.why)
        self.assertEqual(outcome.intent.state, "OUTCOME_UNKNOWN")
        self.assertIn("the listing shows it", outcome.why)
        self.assertEqual(self.tracker.count(ISSUE), 1)

    def test_p_b_s2_another_body_under_the_key_is_in_doubt(self):
        # s2: the same key, another text: not this write, so not confirmed
        self.tracker.comment(ISSUE, "another text\nbvh:rw-drill", "bvh:rw-drill")
        outcome = self.write_comment()
        self.assertFalse(outcome.sent, outcome.why)
        self.assertEqual(outcome.intent.state, "OUTCOME_UNKNOWN")
        self.assertIn("content differs", outcome.why)
        self.assertEqual(self.tracker.count(ISSUE), 1)
        # ... and an object whose hash the adapter does not report is no read
        self.tracker.comment(ISSUE, "x\nbvh:rw-nohash", "bvh:rw-nohash")
        real = self.tracker.lookup_by_key

        def no_hash(key):
            found = real(key)
            return ifc.Found(found.key, found.remote_id, found.kind, None)
        self.tracker.lookup_by_key = no_hash
        outcome = self.write_comment("bvh:rw-nohash")
        self.assertFalse(outcome.sent, outcome.why)
        self.assertIn("content hash was not read", outcome.why)
        self.assertIn("body_hash", outcome.why)
        self.assertEqual(self.tracker.count(ISSUE), 2)

    def test_p_b_s3_an_object_on_another_ticket_and_a_twin_are_in_doubt(self):
        import remote_writes
        # s3: the key stands on ISSUE, the write's target is another ticket
        self.tracker.comment(ISSUE, "x\nbvh:rw-drill", "bvh:rw-drill")
        writer = self.writer()
        outcome = writer.send(
            self.adapter(), lambda gated, key: gated.comment(
                "P-7", remote_writes.body_with_key("x", key), key),
            kind="comment", target="P-7", body="x", key="bvh:rw-drill",
            ticket_key="P-7")
        self.assertFalse(outcome.sent, outcome.why)
        self.assertIn("another ticket", outcome.why)
        self.assertEqual(self.tracker.count("P-7"), 0)
        self.assertEqual(self.tracker.count(ISSUE), 1)
        # ... and two objects with one key are not a confirmation either
        for _round in "ab":
            self.tracker.comment(ISSUE, "x\nbvh:rw-tw", "bvh:rw-tw")
        outcome = writer.send(
            self.adapter(), lambda gated, key: gated.comment(
                ISSUE, remote_writes.body_with_key("x", key), key),
            kind="comment", target=ISSUE, body="x", key="bvh:rw-tw",
            ticket_key=ISSUE)
        self.assertFalse(outcome.sent, outcome.why)
        self.assertIn("delete all but one", outcome.why)
        self.assertEqual(self.tracker.count(ISSUE), 3)
        # ... and a lookup that answers another key says so
        class Elsewhere(_Double):
            def lookup_by_key(self, intent_key):
                return ifc.Found("bvh:rw-other", "c9", "comment", "0" * 64)

        self.tracker = Elsewhere()
        self.tracker.comment(ISSUE, "x\nbvh:rw-third", "bvh:rw-third")
        outcome = self.writer().send(
            self.adapter(), lambda gated, key: gated.comment(
                ISSUE, remote_writes.body_with_key("x", key), key),
            kind="comment", target=ISSUE, body="x", key="bvh:rw-third",
            ticket_key=ISSUE)
        self.assertFalse(outcome.sent, outcome.why)
        self.assertIn("another key", outcome.why)
        self.assertEqual(self.tracker.count(ISSUE), 1)

    def test_9_a_writer_whose_drift_raises_is_not_a_read(self):
        # 9: the writer's own drift raises as a whole (not the adapter below it):
        # the ticket is not read, not complete, and named in `missing`
        writer = self.writer()

        def broken(adapter, ticket):
            raise OSError("the drift could not run")
        writer.drift = broken
        commands = self.commands(writer=writer, adapter=self.adapter())
        answer = self.ask(commands, self.put(rid="Q1", verb="reconcile",
                                             tickets=["P-1"]))
        self.assertEqual(answer.payload["read"], [])
        self.assertFalse(answer.payload["complete"])
        self.assertEqual([one["why"] for one in answer.payload["found"]],
                         ["unreadable"])
        self.assertIn("P-1", answer.payload["missing"])

    def test_complete_needs_this_request_s_own_read(self):
        # b7: a read in an earlier reconcile is not this request's read
        commands = self.commands(writer=self.writer(), adapter=self.adapter())
        first = self.ask(commands, self.put(rid="Q1", verb="reconcile",
                                            tickets=["P-1"]))
        self.assertTrue(first.payload["complete"], first.payload)

        def down(key):
            raise OSError("the tracker is down")
        self.tracker.read_comments = down
        second = self.ask(commands, self.put(rid="Q2", verb="reconcile",
                                             tickets=["P-1"]))
        self.assertEqual(second.payload["read"], ["P-1"])    # the aggregate
        self.assertFalse(second.payload["complete"], second.payload)

    def test_adopt_writes_its_row_and_its_event_in_one_unit(self):
        # v6: a kill between the row and the event leaves neither behind
        import ledger as ledger_module
        self.tracker.comment(ISSUE, "x\nbvh:rw-drill", "bvh:rw-drill")
        real = ledger_module.Ledger.append

        def broken(*args, **kwargs):
            raise OSError("killed between the row and the event")
        ledger_module.Ledger.append = broken
        try:
            with self.assertRaises(Exception):
                self.writer().adopt(self.adapter(), "bvh:rw-drill", ISSUE,
                                    "the-owner", "the drill")
        finally:
            ledger_module.Ledger.append = real
        self.assertIsNone(self.writer().intent_by_key("bvh:rw-drill"))
        self.assertEqual(self.conn.execute(
            "SELECT COUNT(*) FROM events WHERE id LIKE 'adopt:%'"
        ).fetchone()[0], 0)
        adopted = self.writer().adopt(self.adapter(), "bvh:rw-drill", ISSUE,
                                      "the-owner", "the drill")
        self.assertEqual(adopted.state, "CONFIRMED")

    def test_a_resume_text_is_issued_into_the_ledger_or_not_at_all(self):
        # w: without the ledger there is no note to order, so there is no pack
        with self.assertRaises(resume.ResumeRefused) as caught:
            resume.build(self.conn, register=self.register, leases=self.leases,
                         at=LATER, session_sid="S-1")
        self.assertEqual(caught.exception.code, ifc.ARGUMENT_MISSING)
        self.assertIn("ledger", str(caught.exception))
        pack = resume.build(self.conn, register=self.register,
                            leases=self.leases, at=LATER, session_sid="S-1",
                            ledger=self.ledger)
        self.assertEqual(len(pack.sha256), 64)
        self.assertEqual(self.issued_hash(), pack.sha256)

    def test_the_internal_own_key_does_not_leave_in_the_answer(self):
        # point 5: `own` is the event's own view, not part of what a caller reads
        import json
        commands = self.commands(writer=self.writer(), adapter=self.adapter())
        answer = self.ask(commands, self.put(rid="Q1", verb="reconcile",
                                             tickets=["P-1"]))
        self.assertNotIn("own", answer.payload)
        row = self.conn.execute(
            "SELECT payload FROM events WHERE entity_type='spool_request' "
            "ORDER BY seq DESC LIMIT 1").fetchone()
        self.assertIn("read", json.loads(row["payload"])["answer"])

    def test_the_kinds_a_listing_cannot_show_are_named_once(self):
        # point 5: push, PR, status and label objects are not checked, and both
        # the refusal and the board say so
        import state_service
        commands = self.commands(writer=self.writer(), adapter=self.adapter())
        refused = self.ask(commands, self.put(rid="R1", tickets=["P-1"]))
        self.assertEqual(refused.code, "policy_refused")
        self.assertIn("not checked", refused.payload["detail"])
        self.assertIn("push", refused.payload["detail"])
        self.assertIn("label", refused.payload["detail"])
        commands.publish()
        snapshot = state_service.read_snapshot(self.state_root)
        self.assertIn("push", snapshot.payload["not_checked"])
        self.assertIn("status", snapshot.payload["not_checked"])
        self.assertIn("label", snapshot.payload["not_checked"])

    def test_the_restore_marker_is_read_by_an_index(self):
        # point 5: the marker is read on every grant and every send, so it is an
        # indexed lookup, not a scan of every event
        plans = [str(row[3]) for row in self.conn.execute(
            "EXPLAIN QUERY PLAN " + resume.RESTORE_EVENT_SQL,
            (resume.RESTORE_ENTITY, "drill-x")).fetchall()]
        self.assertTrue(any("events_cas" in one for one in plans), plans)
        self.assertFalse(any(one.startswith("SCAN events") for one in plans),
                         plans)

    def test_1_the_first_acceptance_does_not_cover_the_second_restore(self):
        # 1: a later restore needs its own act; the earlier acceptance is spent
        self.backup_path = self.tmp / "backups" / "second.db"
        self.drill()
        import backup
        self.restore()
        marker = resume.restore_state(self.conn)
        self.assertEqual(marker["state"], "unaccepted", marker)
        commands = self.commands(writer=self.writer(), adapter=self.adapter())
        refused = self.ask(commands, self.put(rid="R1", tickets=["P-1"]))
        self.assertEqual(refused.code, "policy_refused")
        self.assertIn("not been accepted", refused.payload["detail"])


    # -- round 7, point 2: a comment of this store deleted on purpose --------
    def test_a_confirmed_comment_deleted_on_the_tracker_does_not_block_its_ticket(self):
        """b1: the walk out — the finding names the key, the act settles it, the
        ticket is read, and work goes on."""
        self.write_comment("bvh:rw-note")
        self.post(AT)
        self.drill()
        self.restore()
        self.accept()
        commands = self.commands(writer=self.writer(), adapter=self.adapter())
        self.tracker.comments = [one for one in self.tracker.comments
                                 if one[0] != ISSUE]
        answer = self.ask(commands, self.put(rid="Q1", verb="reconcile",
                                             tickets=[ISSUE, "P-1"]))
        self.assertEqual([one["why"] for one in answer.payload["found"]],
                         ["listing:emptied"], answer.payload)
        self.assertEqual([one["key"] for one in answer.payload["found"]],
                         ["bvh:rw-note"], answer.payload)
        refused = self.ask(commands, self.put(rid="R1", tickets=["P-1"]))
        self.assertEqual(refused.code, "policy_refused")
        self.assertIn("set_aside(<key>", refused.payload["detail"])
        writer = self.writer()
        writer.set_aside(self.adapter(), "bvh:rw-note", "the-owner",
                         "the comment was deleted", witness=ISSUE)
        again = self.ask(commands, self.put(rid="Q2", verb="reconcile",
                                            tickets=[ISSUE]))
        self.assertIn(ISSUE, again.payload["read"], again.payload)
        self.assertTrue(again.payload["complete"], again.payload)
        self.assertEqual(again.payload["missing"], [], again.payload)
        handed = self.ask(commands, self.put(rid="R2", tickets=["P-1"]))
        self.assertTrue(handed.ok, handed.code)

    def test_a_deleted_comment_on_a_finished_ticket_blocks_nothing(self):
        import remote_writes
        self.ledger.create_ticket(self.conn, "P-2", "t", at=AT)
        for step in ("PLAN_PUBLISHED", "PLAN_VERIFIED", "CODING", "VERIFY",
                     "REVIEW", "INTEGRATE", "DONE"):
            self.ledger.advance_ticket(
                self.conn, "P-2", step,
                self.ledger.current_revision(self.conn, "ticket", "P-2"),
                at=AT)
        self.writer().send(
            self.adapter(), lambda gated, key: gated.comment(
                "P-2", remote_writes.body_with_key("x", key), key),
            kind="comment", target="P-2", body="x", key="bvh:rw-done",
            ticket_key="P-2")
        self.post(AT)
        self.drill()
        self.restore()
        self.accept()
        commands = self.commands(writer=self.writer(), adapter=self.adapter())
        self.tracker.comments = [one for one in self.tracker.comments
                                 if one[0] != "P-2"]
        answer = self.ask(commands, self.put(rid="Q1", verb="reconcile",
                                             tickets=["P-1"]))
        self.assertTrue(answer.payload["complete"], answer.payload)
        handed = self.ask(commands, self.put(rid="R1", tickets=["P-1"]))
        self.assertTrue(handed.ok, handed.code)

    # -- round 7, point 1: the second look is not a looser one ---------------
    def _send_here(self, writer, key, target=ISSUE, body="x"):
        import remote_writes
        return writer.send(
            self.adapter(), lambda gated, intent: gated.comment(
                target, remote_writes.body_with_key(body, intent), intent),
            kind="comment", target=target, body=body, key=key,
            ticket_key=target)

    def _state(self, key):
        row = self.conn.execute("SELECT state FROM remote_write_intents WHERE "
                                "key=?", (key,)).fetchone()
        return None if row is None else row["state"]

    def test_every_doubt_of_a_send_survives_the_second_look_and_the_reconcile(self):
        """a1, a1b, a2 as a table: no doubt becomes a confirmation by looking
        again — not the second send, not the sweep, not both — and the remote
        with the object on the right ticket and the right body is what does."""
        import remote_writes
        writer = self.writer()
        real_lookup = self.tracker.lookup_by_key
        real_comments = self.tracker.read_comments

        def other_ticket():
            self.tracker.comment(ISSUE, "x\nbvh:r7-a", "bvh:r7-a")

        def repair_other_ticket():
            self.tracker.comments = [one for one in self.tracker.comments
                                     if one[1].key != "bvh:r7-a"]
            self.tracker.comment("P-7", "x\nbvh:r7-a", "bvh:r7-a")

        def other_body():
            self.tracker.comment(ISSUE, "ANOTHER TEXT\nbvh:r7-b", "bvh:r7-b")

        def repair_other_body():
            self.tracker.comments = [one for one in self.tracker.comments
                                     if one[1].key != "bvh:r7-b"]
            self.tracker.comment(ISSUE, "x\nbvh:r7-b", "bvh:r7-b")

        def no_hash():
            self.tracker.comment(ISSUE, "x\nbvh:r7-c", "bvh:r7-c")

            def stripped(key):
                found = real_lookup(key)
                return ifc.Found(found.key, found.remote_id, found.kind, None)
            self.tracker.lookup_by_key = stripped

        def repair_no_hash():
            self.tracker.lookup_by_key = real_lookup

        def twin():
            for _round in "ab":
                self.tracker.comment(ISSUE, "x\nbvh:r7-d", "bvh:r7-d")

        def repair_twin():
            self.tracker.comments = [one for one in self.tracker.comments
                                     if one[1].key != "bvh:r7-d"]
            self.tracker.comment(ISSUE, "x\nbvh:r7-d", "bvh:r7-d")

        def lookup_elsewhere():
            self.tracker.comment(ISSUE, "x\nbvh:r7-e", "bvh:r7-e")
            self.tracker.lookup_by_key = lambda key: ifc.Found(
                "bvh:rw-other", "c9", "comment", "0" * 64)

        def repair_lookup_elsewhere():
            self.tracker.lookup_by_key = real_lookup

        def lookup_down():
            self.tracker.comment(ISSUE, "x\nbvh:r7-f", "bvh:r7-f")

            def down(key):
                raise OSError("the tracker is down")
            self.tracker.lookup_by_key = down

        def repair_lookup_down():
            self.tracker.lookup_by_key = real_lookup

        def listing_down():
            self.tracker.comment(ISSUE, "x\nbvh:r7-g", "bvh:r7-g")

            def down(key):
                raise OSError("the tracker is down")
            self.tracker.read_comments = down

        def repair_listing_down():
            self.tracker.read_comments = real_comments

        table = [("another ticket", "bvh:r7-a", "P-7", other_ticket,
                  repair_other_ticket),
                 ("another body", "bvh:r7-b", ISSUE, other_body,
                  repair_other_body),
                 ("no content hash", "bvh:r7-c", ISSUE, no_hash,
                  repair_no_hash),
                 ("a twin", "bvh:r7-d", ISSUE, twin, repair_twin),
                 ("a lookup about another key", "bvh:r7-e", ISSUE,
                  lookup_elsewhere, repair_lookup_elsewhere),
                 ("a lookup that fails", "bvh:r7-f", ISSUE, lookup_down,
                  repair_lookup_down),
                 ("a listing that fails", "bvh:r7-g", ISSUE, listing_down,
                  repair_listing_down)]
        for label, key, target, arrange, repair in table:
            with self.subTest(label):
                arrange()
                seen = [self._send_here(writer, key, target)]
                seen.append(self._send_here(writer, key, target))
                sweep = [one for one in writer.reconcile(self.adapter())
                         if one.intent.key == key]
                seen.extend(sweep)
                sweep_again = [one for one in writer.reconcile(self.adapter())
                               if one.intent.key == key]
                seen.extend(sweep_again)
                for outcome in seen:
                    self.assertFalse(outcome.sent, (label, outcome.why))
                    self.assertNotEqual(outcome.intent.state, "CONFIRMED",
                                        (label, outcome.why))
                    self.assertNotIn("landed and confirmed", outcome.why, label)
                self.assertEqual(self._state(key), "OUTCOME_UNKNOWN", label)
                # the remote really has it on this ticket with this body now
                repair()
                landed = self._send_here(writer, key, target)
                self.assertEqual(landed.intent.state, "CONFIRMED",
                                 (label, landed.why))
                self.assertFalse(landed.sent, (label, landed.why))
        self.tracker.read_comments = real_comments
        self.tracker.lookup_by_key = real_lookup


    # -- round 7, point 3: the finding's ticket decides a key, not the witness -
    def test_a_key_is_set_aside_only_from_the_ticket_the_finding_names(self):
        """c1: the lookup lags, so a witness must not hide where the object is."""
        import remote_writes
        self.tracker.comment(ISSUE, "x\nbvh:rw-free", "bvh:rw-free")
        commands = self.commands(writer=self.writer(), adapter=self.adapter())
        first = self.ask(commands, self.put(rid="Q1", verb="reconcile",
                                            tickets=[ISSUE]))
        self.assertEqual([one["key"] for one in first.payload["found"]],
                         ["bvh:rw-free"], first.payload)
        real = self.tracker.lookup_by_key

        def missing(key):
            raise ifc.InterfaceRefused("TrackerAdapter", "lookup_by_key",
                                       ifc.KEY_LOOKUP_MISSING, key)
        self.tracker.lookup_by_key = missing
        writer = self.writer()
        with self.assertRaises(remote_writes.RemoteWriteRefused) as caught:
            writer.set_aside(self.adapter(), "bvh:rw-free", "the-owner", "r",
                             witness="P-1")
        self.assertIn("listing of %s" % ISSUE, str(caught.exception))
        # the object really goes: the same act, and the witness is not the judge
        self.tracker.comments = [one for one in self.tracker.comments
                                 if one[1].key != "bvh:rw-free"]
        self.assertEqual(writer.set_aside(self.adapter(), "bvh:rw-free",
                                          "the-owner", "it was deleted",
                                          witness="P-1"), "bvh:rw-free")
        # ... and an object that comes back is a finding later than the act
        self.tracker.lookup_by_key = real
        self.tracker.comment(ISSUE, "x\nbvh:rw-free", "bvh:rw-free")
        answer = self.ask(commands, self.put(rid="Q2", verb="reconcile",
                                             tickets=[ISSUE]))
        self.assertEqual([one["key"] for one in answer.payload["unaccounted"]],
                         ["bvh:rw-free"], answer.payload)
        self.assertFalse(answer.payload["complete"], answer.payload)
        refused = self.ask(commands, self.put(rid="R1", tickets=["P-1"]))
        self.assertEqual(refused.code, "policy_refused")
        self.assertIn("bvh:rw-free", refused.payload["detail"])


    # -- round 7, point 4: the gate is an allow-list, and a handler waits ------
    def test_an_unaccepted_restore_holds_every_verb_but_its_two(self):
        self.post(AT)
        self.drill()
        self.restore()
        marker = resume.restore_state(self.conn)
        self.assertEqual(resume.unaccepted_restore(self.conn), marker["drill"])
        did = []

        def loop_step(conn, store, request):
            did.append(request.request_id)
            return {"applied": True}
        commands = self.commands(writer=self.writer(), adapter=self.adapter(),
                                 handlers={"loop_step": loop_step})
        # the two verbs of the allow-list still run
        self.assertTrue(commands.apply(self.put(rid="I1", verb="init")).ok)
        self.put(rid="H1", verb="loop_step")
        answers, named = commands.take()
        self.assertEqual(answers, [])
        self.assertTrue(any("H1" in str(one) and "restore" in str(one)
                            for one in named), named)
        self.assertEqual(did, [])
        # work and a decision are refused by name (in their own folder: rule Q
        # stops a folder at its held front)
        import state_service
        ticket = ifc.StateRequest(request_id="R1", sid="S-tickets",
                                  verb="next", register_revision=0,
                                  payload={"tickets": ["P-1"]},
                                  requested_at=AT)
        state_service.write_request(self.spool, ticket)
        refused = self.ask(commands, ticket)
        self.assertEqual(refused.code, "policy_refused")
        self.assertIn(marker["drill"], refused.payload["detail"])
        # the act: the handler runs, without waiting for a reconcile
        import anchor
        post = self.post(LATER)
        anchor.accept_restored(self.ledger, post, "the-owner", "the drill")
        self.assertIsNone(resume.unaccepted_restore(self.conn))
        answers, named = commands.take()
        self.assertEqual(did, ["H1"])
        self.assertTrue(answers and answers[0].ok, (answers, named))


    # -- round 7, point 5: the small rules ------------------------------------
    def test_a_witness_in_another_spelling_is_the_same_ticket(self):
        import remote_writes
        self.post(AT)
        self.drill()
        self.restore()
        self.accept()
        writer = self.writer()
        for spelling in ("p-1", " P-1", "P-1 "):
            with self.subTest(spelling):
                with self.assertRaises(remote_writes.RemoteWriteRefused) as caught:
                    writer.set_aside(self.adapter(), "P-1", "o", "r",
                                     witness=spelling)
                self.assertIn("another ticket", str(caught.exception))
        with self.assertRaises(remote_writes.RemoteWriteRefused) as caught:
            writer.set_aside(self.adapter(), "P-1", "o", "r")
        self.assertIn("also a new one", str(caught.exception))

    def test_a_witness_whose_read_ticket_answers_nothing_is_no_witness(self):
        import remote_writes
        self.post(AT)
        self.drill()
        self.restore()
        self.accept()
        real = self.tracker.read_ticket
        self.tracker.read_ticket = lambda key: None
        try:
            with self.assertRaises(remote_writes.RemoteWriteRefused) as caught:
                self.writer().set_aside(self.adapter(), "P-1", "o", "r",
                                        witness=ISSUE)
        finally:
            self.tracker.read_ticket = real
        self.assertIn("cannot be read", str(caught.exception))

    def test_a_listing_with_an_entry_that_is_no_comment_is_no_listing(self):
        self.tracker.comment(ISSUE, "x\nbvh:rw-odd", "bvh:rw-odd")
        real = self.tracker.read_comments
        self.tracker.read_comments = lambda key: [None]
        try:
            outcome = self.write_comment("bvh:rw-odd")
        finally:
            self.tracker.read_comments = real
        self.assertFalse(outcome.sent, outcome.why)
        self.assertIn("the listing failed", outcome.why)
        self.assertEqual(self.tracker.count(ISSUE), 1)

    def test_a_ticket_set_aside_that_answers_with_an_empty_listing_is_owed_a_read(self):
        import remote_writes
        self.writer().send(
            self.adapter(), lambda gated, key: gated.comment(
                "P-1", remote_writes.body_with_key("x", key), key),
            kind="comment", target="P-1", body="x", key="bvh:rw-note",
            ticket_key="P-1")
        self.post(AT)
        self.drill()
        self.restore()
        self.accept()
        commands = self.commands(writer=self.writer(), adapter=self.adapter())
        real_c, real_t = self.tracker.read_comments, self.tracker.read_ticket

        def gone(key):
            if key == "P-1":
                raise ifc.InterfaceRefused("TrackerAdapter", "read_comments",
                                           ifc.POLICY_REFUSED, "404")
            return real_c(key)

        def gone_ticket(key):
            if key == "P-1":
                raise ifc.InterfaceRefused("TrackerAdapter", "read_ticket",
                                           ifc.POLICY_REFUSED, "404")
            return real_t(key)
        self.tracker.read_comments = gone
        self.tracker.read_ticket = gone_ticket
        self.writer().set_aside(self.adapter(), "P-1", "the-owner", "moved",
                                witness=ISSUE)
        # it answers again — with an empty listing, over the row this store
        # wrote for it: a deletion is not a read
        self.tracker.read_ticket = real_t
        self.tracker.comments = [one for one in self.tracker.comments
                                 if one[0] != "P-1"]
        self.tracker.read_comments = real_c
        refused = self.ask(commands, self.put(rid="R1", tickets=["P-1"]))
        self.assertEqual(refused.code, "policy_refused")
        self.assertIn("set aside", refused.payload["detail"])
        # the act the text names settles the comment, and the ticket is read
        self.writer().set_aside(self.adapter(), "bvh:rw-note", "the-owner",
                                "deleted", witness=ISSUE)
        self.ask(commands, self.put(rid="Q1", verb="reconcile",
                                    tickets=["P-1"]))
        handed = self.ask(commands, self.put(rid="R2", tickets=["P-1"]))
        self.assertTrue(handed.ok, handed.code)

    def test_a_confirmed_target_is_owed_by_sequence_not_by_time(self):
        self.write_comment("bvh:rw-note")
        self.post(AT)
        self.drill()
        self.restore(at="2026-12-20T00:00:00")   # stamped before the row
        self.accept()
        commands = self.commands(writer=self.writer(), adapter=self.adapter())
        answer = self.ask(commands, self.put(rid="Q1", verb="reconcile",
                                             tickets=["P-1"]))
        self.assertIn(ISSUE, answer.payload["missing"], answer.payload)
        self.assertFalse(answer.payload["complete"], answer.payload)

    def test_a_restore_event_without_its_row_counts_as_a_restore(self):
        # an older store can hold the event and have lost the row: the marker is
        # still a restore, never "none"
        self.conn.execute("DELETE FROM restore_drills")
        self.conn.commit()
        self.ledger.append(self.conn, ifc.Event(
            event_id="restore_drill:drill-orphan:create:1", kind="restore",
            entity_type="restore_drill", entity_id="drill-orphan", at=AT,
            payload={"outcome": "passed"}), 0)
        marker = resume.restore_state(self.conn)
        self.assertEqual(marker["state"], "unaccepted", marker)
        self.assertEqual(marker["drill"], "drill-orphan", marker)
        self.assertEqual(resume.unaccepted_restore(self.conn), "drill-orphan")


    # -- round 7, point 6: the mutants' own cases ------------------------------
    def test_an_adopted_target_is_not_owed_a_read(self):
        # n2: the act after the restore is the sequence that settles it; a
        # target this store adopted is not owed, one written earlier is
        import remote_writes
        self.tracker.comment(ISSUE, "x\nbvh:rw-drill", "bvh:rw-drill")
        self.assertEqual(self.writer().adopt(self.adapter(), "bvh:rw-drill",
                                             ISSUE, "the-owner", "ours").state,
                         "CONFIRMED")
        commands = self.commands(writer=self.writer(), adapter=self.adapter())
        answer = self.ask(commands, self.put(rid="Q1", verb="reconcile",
                                             tickets=["P-1"]))
        self.assertEqual(answer.payload["missing"], [], answer.payload)
        self.assertTrue(answer.payload["complete"], answer.payload)
        handed = self.ask(commands, self.put(rid="R1", tickets=["P-1"]))
        self.assertTrue(handed.ok, handed.code)

    def test_a_drill_row_without_its_event_is_not_a_store_never_restored(self):
        # n6: a marker that cannot be read refuses; it never reads as "none"
        self.conn.execute(
            "INSERT INTO restore_drills(id, at, backup_id, outcome, notes) "
            "VALUES('drill-rowless', '2026-12-22T15:00:00', NULL, 'passed', "
            "'x')")
        self.conn.commit()
        with self.assertRaises(resume.ResumeRefused) as caught:
            resume.restore_state(self.conn)
        self.assertEqual(caught.exception.code, ifc.SCHEMA_REFUSED)


    # -- round 8, point 2: a restored store always demands the target ---------
    def test_a_restored_store_settles_a_hashless_attempt_from_the_read(self):
        # a3: claim marked, the call ran, no hash, the process died inside it:
        # the write is settled from what the tracker read, never in doubt for
        # good — the target is demanded, the hash is not asked of an attempt
        import remote_writes
        writer = self.writer()
        real_after = writer._after
        real_lookup = self.tracker.lookup_by_key

        def die(*args, **kwargs):
            raise SystemExit()
        self.tracker.lookup_by_key = lambda key: ifc.Found(
            key, real_lookup(key).remote_id, real_lookup(key).kind, None)
        writer._after = die
        try:
            with self.assertRaises(SystemExit):
                writer.send(self.adapter(), lambda gated, key: gated.comment(
                    ISSUE, remote_writes.body_with_key("x", key), key),
                    kind="comment", target=ISSUE, body="x", key="bvh:rw-k",
                    ticket_key=ISSUE)
        finally:
            writer._after = real_after
        outcomes = [one for one in writer.reconcile(self.adapter())
                    if one.intent.key == "bvh:rw-k"]
        self.assertEqual([one.intent.state for one in outcomes], ["CONFIRMED"],
                         [(one.intent.state, one.why) for one in outcomes])
        self.assertIn(remote_writes.NOT_COMPARED, outcomes[0].result.read_back)

    def test_a_restored_store_demands_the_target_even_with_an_attempt(self):
        # b1: a failed call on another ticket while the lookup lagged
        self.tracker.comment(ISSUE, "x\nbvh:rw-drill", "bvh:rw-drill")
        real = self.tracker.lookup_by_key

        def missing(key):
            raise ifc.InterfaceRefused("TrackerAdapter", "lookup_by_key",
                                       ifc.KEY_LOOKUP_MISSING, key)
        self.tracker.lookup_by_key = missing
        writer = self.writer()

        def call(gated, key):
            self.tracker.lookup_by_key = real     # the lag lifts inside the call
            raise OSError("500")                  # ... and the call fails
        outcome = writer.send(self.adapter(), call, kind="comment", target="P-7",
                              body="x", key="bvh:rw-drill", ticket_key="P-7")
        self.assertNotEqual(outcome.intent.state, "CONFIRMED", outcome.why)
        self.assertIn("another ticket", outcome.why)
        self.assertEqual(self.tracker.count("P-7"), 0)

    # -- round 8, point 3: one check for a listing ----------------------------
    def test_one_check_for_a_listing(self):
        import remote_writes
        self.tracker.comment("P-1", "x\nbvh:rw-lost", "bvh:rw-lost")
        writer = self.writer()
        real = self.tracker.read_comments
        for odd in ([None], [{"key": "bvh:rw-lost"}], ["x"], {"a": 1}, ()):
            with self.subTest(repr(odd)):
                self.tracker.read_comments = lambda key: odd
                self.assertEqual(
                    [one.kind for one in writer.drift(self.adapter(), "P-1")],
                    ["listing:not-checked"])
        # adopt and the witness listing ask the same question
        self.tracker.read_comments = lambda key: [{"key": "bvh:rw-lost"}]
        with self.assertRaises(remote_writes.RemoteWriteRefused) as caught:
            writer.adopt(self.adapter(), "bvh:rw-lost", "P-1", "o", "r")
        self.assertIn("cannot be listed", str(caught.exception))
        # a key with a row: the ticket it stands on is asked the same question
        self.write_comment("bvh:rw-odd")
        self.tracker.read_comments = lambda key: [None]
        with self.assertRaises(remote_writes.RemoteWriteRefused) as caught:
            writer.set_aside(self.adapter(), "bvh:rw-odd", "o", "r",
                             witness=ISSUE)
        self.assertIn("list of comments", str(caught.exception))
        self.tracker.read_comments = real

    # -- round 8, point 6: the mutants' own cases -----------------------------
    def test_one_act_does_not_clear_another_written_key(self):
        # k2: two comments deleted on one ticket; one act settles one key
        import remote_writes
        for key in ("bvh:rw-1", "bvh:rw-2"):
            self.writer().send(
                self.adapter(), lambda gated, k: gated.comment(
                    "P-1", remote_writes.body_with_key("x", k), k),
                kind="comment", target="P-1", body="x", key=key,
                ticket_key="P-1")
        self.post(AT)
        self.drill()
        self.restore()
        self.accept()
        commands = self.commands(writer=self.writer(), adapter=self.adapter())
        self.tracker.comments = [one for one in self.tracker.comments
                                 if one[0] != "P-1"]
        first = self.ask(commands, self.put(rid="Q1", verb="reconcile",
                                            tickets=["P-1", ISSUE]))
        self.assertFalse(first.payload["complete"], first.payload)
        writer = self.writer()
        writer.set_aside(self.adapter(), "bvh:rw-1", "o", "r", witness=ISSUE)
        again = self.ask(commands, self.put(rid="Q2", verb="reconcile",
                                            tickets=["P-1"]))
        self.assertFalse(again.payload["complete"], again.payload)
        refused = self.ask(commands, self.put(rid="R1", tickets=["P-1"]))
        self.assertEqual(refused.code, "policy_refused")
        writer.set_aside(self.adapter(), "bvh:rw-2", "o", "r", witness=ISSUE)
        self.ask(commands, self.put(rid="Q3", verb="reconcile",
                                    tickets=["P-1"]))
        handed = self.ask(commands, self.put(rid="R2", tickets=["P-1"]))
        self.assertTrue(handed.ok, handed.code)


def _raising(key):
    raise OSError("the tracker is down")


if __name__ == "__main__":
    unittest.main()
