#!/usr/bin/env python3
"""P01: the resume pack and the one next action (LED-2, AUT-1, R3, R7, R9).

`Restore` carries the two items that need `core/backup.py` (4.3 S2 R11): the drill
restores a backup older than a remote write, the resume finds the remote object by
its key, no duplicate is made, and a grant used after the backup is held.

Run: python -m unittest discover -s core/tests -v
"""
import json
import shutil
import sys
import tempfile
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "core"))

import grant_register  # noqa: E402
import incidents_migrate  # noqa: E402
import interfaces as ifc  # noqa: E402
import lease_store  # noqa: E402
import ledger as ledger_module  # noqa: E402
import remote_writes  # noqa: E402
import resume  # noqa: E402

# The 24-hour grant of plan row 5 #60, in the shape the B fixture carries: a
# scope, an owner source comment id, and an expiry a day out.
GRANT_FIXTURE = {
    "grant_id": "G-24H",
    "scope": "merge",
    "source_kind": "owner_comment",
    "source_id": "github:comment:24",
    "expires_at": "2026-12-23T10:00:00",
}
AT = "2026-12-22T10:00:00"
LATER = "2026-12-22T15:00:00"
TEN_MINUTES = 600.0
ISSUE = "ISSUE-1"
#: the anchor's own issue: `drift` reads intent keys per issue, and an anchor
#: comment is not a remote write of this ticket
ANCHOR_ISSUE = "ISSUE-99"
POLICY = {"scan": "secret-engine/v1", "fail_closed": True}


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


class _Base(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="bvh-p01-resume-"))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.db = self.tmp / "state" / "control.db"
        self.db.parent.mkdir(parents=True)
        self.ledger = ledger_module.Ledger.create(self.db)
        self.addCleanup(self.ledger.close)
        self.conn = self.ledger.connection()
        self.register = grant_register.AuthorityRegister(self.ledger)
        self.leases = lease_store.LeaseStore(self.db)
        self.addCleanup(self.leases.close)
        (self.db.parent / "incidents.json").write_text(
            '{"schema": "bvh.incidents/v1", "incidents": []}',
            encoding="utf-8")
        incidents_migrate.import_json(self.conn)

    def grant(self, **values):
        grant = dict(GRANT_FIXTURE, **values)
        return self.register.record_grant(ifc.Grant(
            grant_id=grant["grant_id"], scope=grant["scope"], state="active",
            source_id=grant["source_id"], source_kind=grant["source_kind"],
            expires_at=grant["expires_at"]))

    def kinds(self, pack):
        return [one.kind for one in pack.entries]


class _BrokenConflicts:
    """The register, with one reader that fails."""

    def __init__(self, inner):
        self.inner = inner

    def __getattr__(self, name):
        return getattr(self.inner, name)

    def conflicts(self, open_only=True):
        raise OSError("the conflict table cannot be read")


class Resume(_Base):
    def test_a_24h_grant_is_loaded_from_the_fixture(self):
        grant = self.grant()
        pack = resume.build(self.conn, register=self.register,
                            leases=self.leases, at="2026-12-22T10:00:00")
        self.assertEqual(pack.unreadable, ())
        grants = [one for one in pack.entries if one.kind == "grant"]
        self.assertEqual(len(grants), 1)
        self.assertEqual(grants[0].id, grant.grant_id)
        self.assertEqual(grants[0].source, "owner_comment:github:comment:24")
        self.assertIn("expires=2026-12-23T10:00:00", grants[0].line())
        self.assertEqual(grants[0].state, "active")
        self.assertGreater(grants[0].revision, 0)
        self.assertIn(grants[0].line(), pack.text)
        self.assertEqual(len(pack.sha256), 64)
        self.assertIn("REGISTER | revision=%d" % self.register.revision(None),
                      pack.text)

    def test_an_expired_grant_reads_expired(self):
        self.grant()
        pack = resume.build(self.conn, register=self.register,
                            leases=self.leases, at="2030-01-01T00:00:00")
        self.assertIn("state=expired", pack.text)

    def test_the_text_is_stable_and_moves_with_the_register(self):
        self.grant()
        first = resume.build(self.conn, register=self.register,
                             leases=self.leases, at="2026-12-22T10:00:00")
        again = resume.build(self.conn, register=self.register,
                             leases=self.leases, at="2026-12-22T10:00:00")
        self.assertEqual(first.sha256, again.sha256)
        self.register.revoke_grant("G-24H", "stop", "github:comment:7")
        after = resume.build(self.conn, register=self.register,
                             leases=self.leases, at="2026-12-22T10:00:00")
        self.assertNotEqual(first.sha256, after.sha256)

    def test_a_cold_start_finishes_inside_ten_minutes(self):
        for index in range(40):
            self.grant(grant_id="G-%03d" % index,
                       source_id="github:comment:%d" % (100 + index))
        for index in range(60):
            self.ledger.create_ticket(self.conn, "PROJ-%03d" % index, "t",
                                      at="2026-12-22T10:00:00")
        for index in range(150):
            self.ledger.append(self.conn, ifc.Event(
                event_id="E-%05d" % index, kind="note",
                entity_type="ticket", entity_id="PROJ-%03d" % (index % 60),
                at="2026-12-22T10:00:00", actor="lead", actor_role="owner",
                payload={"n": index}),
                self.ledger.current_revision(self.conn, "ticket",
                                             "PROJ-%03d" % (index % 60)))
        started = time.perf_counter()
        pack = resume.build(self.conn, register=self.register,
                            leases=self.leases, at="2026-12-22T10:00:00")
        seconds = time.perf_counter() - started
        self.assertLess(seconds, TEN_MINUTES,
                        "a cold start took %.1fs" % seconds)
        self.assertGreaterEqual(self.kinds(pack).count("grant"), 40)
        self.assertGreaterEqual(self.kinds(pack).count("commitment"), 60)

    def test_an_unreadable_part_is_named_and_never_dropped(self):
        class Broken:
            def grants(self, scope, at=None):
                raise OSError("the register cannot be read")

            def holds(self):
                raise OSError("the register cannot be read")

            def conflicts(self, open_only=True):
                raise OSError("the register cannot be read")

            def revision(self, ticket_key=None):
                return 0

        self.grant()
        pack = resume.build(self.conn, register=Broken(),
                            leases=self.leases, at="2026-12-22T10:00:00")
        kinds = [one["kind"] for one in pack.unreadable]
        self.assertIn("grants", kinds)
        self.assertIn("holds", kinds)
        self.assertIn("UNREADABLE", pack.text)

    def test_an_unreadable_register_is_not_a_missing_one(self):
        pack = resume.build(self.conn, at="2026-12-22T10:00:00")
        self.assertIn({"kind": "register", "why": "not_given"},
                      [dict(one) for one in pack.unreadable])
        self.assertIn("UNREADABLE | register | not_given", pack.text)

    def test_a_damaged_grant_row_is_named_and_no_row_is_read_beside(self):
        # the register verifies every grant before it answers, so one damaged
        # row makes the whole part unreadable; the pack names it and shows no
        # grant, because rows are never read beside the register (R7)
        self.grant(grant_id="G-1", source_id="github:comment:1", scope="merge")
        self.grant(grant_id="G-2", source_id="github:comment:2", scope="review")
        self.conn.execute("UPDATE grants SET expires_at='2031-01-01T00:00:00' "
                          "WHERE id='G-2'")
        pack = resume.build(self.conn, register=self.register,
                            leases=self.leases, at="2026-12-22T10:00:00")
        # every grant is read by id through the register: the damaged one is
        # named with its code, the other is shown (R7)
        errors = [one for one in pack.unreadable if one["kind"] == "grants"]
        self.assertGreaterEqual(len(errors), 1)
        self.assertIn("G-2", " ".join(one["why"] for one in errors))
        self.assertEqual([one.id for one in pack.entries
                          if one.kind == "grant"], ["G-1"])

    def test_a_pack_for_an_unknown_session_is_refused_by_name(self):
        with self.assertRaises(resume.ResumeRefused) as caught:
            resume.build(self.conn, register=self.register,
                         session_sid="S-77")
        self.assertIn("S-77", str(caught.exception))

    def test_directives_carry_their_full_text(self):
        text = "the owner said so"
        self.register.record_ruling(ifc.Ruling(
            ruling_id="RU-1", kind="directive", text=text,
            text_hash=ledger_module.text_hash(text), source_id="github:comment:9",
            author_kind="owner", verbatim=True))
        self.register.record_directive("RU-1", text)
        pack = resume.build(self.conn, register=self.register,
                            leases=self.leases, at="2026-12-22T10:00:00")
        directives = [one for one in pack.entries if one.kind == "directive"]
        self.assertEqual(len(directives), 1)
        self.assertIn(text, directives[0].line())

    def test_each_ticket_line_carries_its_own_revision(self):
        import uuid
        for key, steps in (("P-1", ("PLAN_PUBLISHED", "PLAN_VERIFIED",
                                    "CODING")),
                           ("P-2", ("PLAN_PUBLISHED",)),
                           ("P-3", ())):
            self.ledger.create_ticket(self.conn, key, "t", at=AT)
            for step in steps:
                self.ledger.advance_ticket(
                    self.conn, key, step,
                    self.ledger.current_revision(self.conn, "ticket", key),
                    at=AT)
        pack = resume.build(self.conn, register=self.register,
                            leases=self.leases, at=AT)
        lines = {one.id: one.revision for one in pack.entries
                 if one.kind == "commitment"}
        for key in ("P-1", "P-2", "P-3"):
            self.assertEqual(lines[key], self.register.revision(key))
            # the first request after the resume carries exactly that number
            self.assertIn("rev=%d" % self.register.revision(key),
                          pack.text.splitlines()[
                              [one.id for one in pack.entries
                               if one.kind == "commitment"].index(key)
                              + 1])
        self.assertIn("REGISTER | revision=%d" % self.register.revision(None),
                      pack.text)

    def test_the_pack_names_leases_and_remote_writes(self):
        import lease_store
        leases = lease_store.LeaseStore(self.db)
        self.addCleanup(leases.close)
        leases.acquire("session", "x/y", "S-1",
                       (ifc.ProcessIdentity.current(),), 60)
        self.conn.execute(
            "INSERT INTO remote_write_intents(intent_id, key, kind, state, "
            "target, key_placement, body_hash, created_by, created_at) VALUES"
            "('rw-1', 'bvh:rw-1', 'comment', 'WRITTEN', 'P-1', "
            "'comment:last-line', 'h', 'governor', '2026-12-22T10:00:00')")
        pack = resume.build(self.conn, register=self.register,
                            leases=leases, at="2026-12-22T10:00:00")
        kinds = [one.kind for one in pack.entries]
        self.assertIn("lease", kinds)
        self.assertIn("remote_write", kinds)

    def test_a_register_that_cannot_read_conflicts_is_named(self):
        self.grant()
        broken = _BrokenConflicts(self.register)
        pack = resume.build(self.conn, register=broken,
                            leases=self.leases, at="2026-12-22T10:00:00")
        self.assertIn("relay_conflicts",
                      [one["kind"] for one in pack.unreadable])

    def test_a_hold_carries_its_reason_and_predicates(self):
        self.register.place_hold(
            "s1/a", "the owner is away", "github:comment:1",
            (ifc.HoldPredicate("at_green", at_id="AT-1"),))
        pack = resume.build(self.conn, register=self.register,
                            leases=self.leases, at="2026-12-22T10:00:00")
        holds = [one for one in pack.entries if one.kind == "hold"]
        self.assertEqual(len(holds), 1)
        self.assertIn("the owner is away", holds[0].line())
        self.assertIn("predicates=", holds[0].line())


class Hold(_Base):
    """AUT-1 through `next`: a hold gates its scope, the rest goes on (S7)."""

    def test_lead_owned_work_is_dispatched_during_a_hold(self):
        import uuid
        import session_import
        import state_commands
        import state_service as service
        names = {"S-1": ">> s1/a", "S-2": ">> s1/b"}
        session_import.import_bootstrap(
            self.conn, [{"name": name, "host_session_id": sid}
                        for sid, name in names.items()],
            lambda i: {"session_id": i, "name": names[i]})
        registry = grant_register.AuthorityRegister(self.ledger)
        hold = registry.place_hold(
            "s1/a", "the owner is away", "github:comment:1",
            (ifc.HoldPredicate("at_green", at_id="AT-1"),))
        spool = self.tmp / "spool"
        spool.mkdir()
        root = self.tmp / "sr"
        root.mkdir()
        ledger = ledger_module.Ledger.open(self.db)
        self.addCleanup(ledger.close)
        self.ledger.create_ticket(self.conn, "P-1", "a", at=AT)
        for step in ("PLAN_PUBLISHED", "PLAN_VERIFIED", "CODING"):
            self.ledger.advance_ticket(
                self.conn, "P-1", step,
                self.ledger.current_revision(self.conn, "ticket", "P-1"),
                at=AT)
        self.ledger.create_ticket(self.conn, "P-2", "b", at=AT)
        for step in ("PLAN_PUBLISHED", "PLAN_VERIFIED", "CODING"):
            self.ledger.advance_ticket(
                self.conn, "P-2", step,
                self.ledger.current_revision(self.conn, "ticket", "P-2"),
                at=AT)
        commands = state_commands.StateCommands(self.db, spool, root,
                                                ledger=ledger,
                                                register=registry)
        self.addCleanup(commands.close)
        for sid, ticket in (("S-1", "P-1"), ("S-2", "P-2")):
            request = ifc.StateRequest(
                "R-" + uuid.uuid4().hex[:8], sid, "next",
                registry.revision(ticket), ticket, {"tickets": [ticket]}, AT)
            service.write_request(spool, request)
            commands.take()
            answer = service.read_answer(spool, sid, request.request_id)
            if sid == "S-1":
                self.assertIsNone(answer.payload["action"])
                self.assertIn("gated_by_hold:", answer.payload["named"][0]["why"])
            else:
                self.assertEqual(answer.payload["action"]["ticket"], "P-2")
                self.assertFalse(answer.payload["action"]["gated"])
        self.assertEqual(hold.state, "held")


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
                              leases=self.leases, at=AT, session_sid="S-1")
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
                             leases=self.leases, at=LATER, session_sid="S-1")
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

    def test_adopt_refuses_an_object_whose_hash_was_not_read(self):
        import remote_writes

        class NoHash(_Double):
            def lookup_by_key(self, intent_key):
                return ifc.Found(intent_key, "c1", "comment")

        self.tracker = NoHash()
        self.tracker.comment(ISSUE, "x", "bvh:rw-nohash")
        writer = self.writer()
        with self.assertRaises(remote_writes.RemoteWriteRefused) as caught:
            writer.adopt(self.adapter(), "bvh:rw-nohash", ISSUE, "o", "r")
        self.assertEqual(caught.exception.code, ifc.ADAPTER_UNKNOWN)
        self.assertIn("content hash was not read", str(caught.exception))
        self.assertIsNone(writer.intent_by_key("bvh:rw-nohash"))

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
