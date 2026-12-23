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

import grant_register  # noqa: E402
import interfaces as ifc  # noqa: E402
import lease_store  # noqa: E402
import ledger as ledger_module  # noqa: E402
import remote_writes  # noqa: E402
import resume  # noqa: E402

from test_resume import (  # noqa: E402
    ANCHOR_ISSUE, AT, ISSUE, LATER, POLICY, _Base)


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


class Restore(_Base):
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

    def restore(self):
        """Close what holds the file, restore, and reopen on the copy.

        `backup.restore` replaces the file, so every handle on the old one is
        closed first; the register and the leases are rebuilt on the new file
        because a restored store is a different store.
        """
        import backup
        for handle in (self.leases, self.ledger):
            handle.close()
        backup.restore(self.backup_path, self.db, at=LATER, replace=True)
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
        self.assertEqual(caught.exception.code, ifc.POLICY_REFUSED)
        self.assertIn(marker["drill"], str(caught.exception))
        with self.assertRaises(ifc.InterfaceRefused) as caught:
            self.register.require_grant("merge")
        self.assertEqual(caught.exception.code, ifc.POLICY_REFUSED)
        self.assertIn(marker["drill"], str(caught.exception))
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
    def post(self, at=LATER):
        import anchor
        return anchor.post(self.ledger, self.tracker, ANCHOR_ISSUE, at=at,
                           author="governor-bot")

    def accept(self, at=LATER):
        import anchor
        post = self.post(at)
        anchor.accept_restored(self.ledger, post, "the-owner",
                               "the drill restored an older copy")
        return post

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

    def test_B_next_needs_a_reconcile_since_the_restore(self):
        self.grant(expires_at="2099-01-01T00:00:00")
        self.post(AT)
        self.drill()
        self.restore()
        self.accept()
        commands = self.commands(writer=self.writer(), adapter=self.adapter())
        refused = self.ask(commands, self.put(rid="R1", tickets=["P-1"]))
        self.assertEqual(refused.code, "policy_refused")
        self.assertIn("no reconcile has run since the restore",
                      refused.payload["detail"])
        self.assertIn("not read since the restore: P-1",
                      refused.payload["detail"])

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
        refused = self.ask(commands, self.put(rid="R1", tickets=["P-1"]))
        self.assertEqual(refused.code, "policy_refused")
        self.assertIn("bvh:rw-drill", refused.payload["detail"])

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
        self.assertEqual(caught.exception.code, ifc.POLICY_REFUSED)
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
        self.assertEqual(caught.exception.code, ifc.POLICY_REFUSED)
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
        # b2 / b4: a 404 or a deleted object would hold `next` for ever
        import remote_writes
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
        self.tracker.comments = [one for one in self.tracker.comments
                                 if one[0] != ISSUE]

        def gone(key):
            raise ifc.InterfaceRefused("TrackerAdapter", "read_comments",
                                       ifc.ARGUMENT_MISSING, "404")
        self.tracker.read_comments = gone
        writer = self.writer()
        writer.set_aside(self.adapter(), "bvh:rw-drill", "the-owner",
                         "the comment was deleted")
        self.tracker.read_comments = _Double.read_comments.__get__(self.tracker)
        again = self.ask(commands, self.put(rid="R2", verb="reconcile",
                                            tickets=["P-1"]))
        self.assertEqual(again.payload["unaccounted"], [])
        handed = self.ask(commands, self.put(rid="R3", tickets=["P-1"]))
        self.assertTrue(handed.ok, handed.code)

    def test_set_aside_refuses_what_can_still_be_read(self):
        import remote_writes
        self.write_comment()
        writer = self.writer()
        with self.assertRaises(remote_writes.RemoteWriteRefused) as caught:
            writer.set_aside(self.adapter(), "bvh:rw-drill", "o", "r")
        self.assertEqual(caught.exception.code, ifc.POLICY_REFUSED)
        self.assertIn("adopt it", str(caught.exception))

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

    # -- round 4: an approval through its ruling, and one aggregation ---------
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

    def test_g7_an_old_comment_rerecorded_as_a_ruling_is_not_a_new_approval(self):
        self.post(AT)
        self.drill()
        self.mk("G7")
        self.register.consume_grant("G7", "act", "use:7")
        self.restore()
        self.accept()
        with self.assertRaises(ifc.InterfaceRefused) as caught:
            self.mk("G7")
        self.assertEqual(caught.exception.code, ifc.POLICY_REFUSED)
        # recording the old ruling again stores it (as before) — it is its time
        # that decides, and this one is not later than the restore
        self.register.record_ruling(self.ruling(created_at=AT))
        with self.assertRaises(ifc.InterfaceRefused) as caught:
            self.mk("G7")
        self.assertEqual(caught.exception.code, ifc.POLICY_REFUSED)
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

    def test_a_ruling_without_its_own_time_is_refused_after_a_restore(self):
        self.post(AT)
        self.drill()
        self.restore()
        self.accept()
        with self.assertRaises(ifc.InterfaceRefused) as caught:
            self.register.record_ruling(self.ruling("R-NOTIME"))
        self.assertEqual(caught.exception.code, ifc.ARGUMENT_MISSING)
        self.assertIn("created_at", str(caught.exception))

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
        self.assertEqual(caught.exception.code, ifc.POLICY_REFUSED)
        self.assertIn("new comment of the owner", str(caught.exception))

    def test_a_second_scope_from_the_same_old_source_is_refused(self):
        self.post(AT)
        self.drill()
        self.restore()
        self.accept()
        with self.assertRaises(ifc.InterfaceRefused) as caught:
            self.mk("G-OTHER", scope="review")
        self.assertEqual(caught.exception.code, ifc.POLICY_REFUSED)

    def test_a_reconcile_before_the_restore_does_not_count(self):
        # point 3: the events carry what each request saw, and `since_restore`
        # is the only place they are added up — over the events after the restore
        self.post(AT)
        self.drill()
        writer = self.writer()
        commands = self.commands(writer=writer, adapter=self.adapter())
        read = self.ask(commands, self.put(rid="Q0", verb="reconcile",
                                           tickets=["P-1"]))
        self.assertEqual(read.payload["read"], ["P-1"])
        commands.close()
        writer.close()
        self.restore()
        self.accept()
        commands = self.commands(writer=self.writer(), adapter=self.adapter())
        refused = self.ask(commands, self.put(rid="R1", tickets=["P-1"]))
        self.assertEqual(refused.code, "policy_refused")
        self.assertIn("no reconcile has run since the restore",
                      refused.payload["detail"])

    def test_a_reconcile_with_a_ticket_key_is_refused_while_unaccepted(self):
        # mutant 5: the gate is on the ticket as well as on `next`
        self.post(AT)
        self.drill()
        self.restore()
        commands = self.commands(writer=self.writer(), adapter=self.adapter())
        refused = self.ask(commands, self.put(rid="Q1", verb="reconcile",
                                              ticket="P-1",
                                              tickets=["P-1"]))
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

    def write_comment(self, key="bvh:rw-drill"):
        """One comment on ISSUE through the writer, which is closed afterwards."""
        import remote_writes
        writer = self.writer()
        try:
            return writer.send(
                self.adapter(), lambda gated, intent: gated.comment(
                    ISSUE, remote_writes.body_with_key("x", intent), intent),
                kind="comment", target=ISSUE, body="x", key=key,
                ticket_key=ISSUE)
        finally:
            writer.close()

    def writer(self):
        import remote_writes
        # the writer's own lease store would keep the file open; the store this
        # test already holds is the one it uses, and the restore closes it
        made = remote_writes.RemoteWriter(self.db, lane="s1/a", policy=POLICY,
                                          repo="example/repo",
                                          lease_store=self.leases)
        self.addCleanup(made.close)
        return made

    def adapter(self):
        import outbound_gate
        gate = outbound_gate.OutboundGate(conn=self.conn, lane="s1/a",
                                          policy=POLICY)
        return gate.gated_tracker(self.tracker)


if __name__ == "__main__":
    unittest.main()
