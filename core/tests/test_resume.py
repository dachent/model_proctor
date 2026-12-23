#!/usr/bin/env python3
"""P01: the resume pack and the one next action (LED-2, AUT-1, R3, R7, R9).

The two items that need `core/backup.py` (4.3 S2 R11) live in `test_restore.py`
now: the drill restores a backup older than a remote write, the resume finds the
remote object by its key, no duplicate is made, and a grant used after the backup
is held.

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


if __name__ == "__main__":
    unittest.main()
