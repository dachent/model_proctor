#!/usr/bin/env python3
"""P01: the resume pack and the one next action (LED-2, AUT-1, R3, R7, R9).

The restore items (`led-1-restore-drill`, `led-1-restore-older-than-remote-write`)
belong to `core/backup.py`, which is PR #167 and not merged; they are NOT_DONE in
the lane report and no test stands in for them here.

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
import resume  # noqa: E402

# The 24-hour grant of plan row 5 #60, in the shape the B fixture carries: a
# scope, an owner source comment id, and an expiry a day out.
GRANT_FIXTURE = {
    "grant_id": "G-24H",
    "scope": "merge",
    "source_kind": "owner_comment",
    "source_id": "C-24",
    "expires_at": "2026-12-23T10:00:00",
}
TEN_MINUTES = 600.0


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


class Resume(_Base):
    def test_a_24h_grant_is_loaded_from_the_fixture(self):
        grant = self.grant()
        pack = resume.build(self.conn, register=self.register,
                            leases=self.leases, at="2026-12-22T10:00:00")
        self.assertEqual(pack.unreadable, ())
        grants = [one for one in pack.entries if one.kind == "grant"]
        self.assertEqual(len(grants), 1)
        self.assertEqual(grants[0].id, grant.grant_id)
        self.assertEqual(grants[0].source, "owner_comment:C-24")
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
        self.register.revoke_grant("G-24H", "stop", "C-7")
        after = resume.build(self.conn, register=self.register,
                             leases=self.leases, at="2026-12-22T10:00:00")
        self.assertNotEqual(first.sha256, after.sha256)

    def test_a_cold_start_finishes_inside_ten_minutes(self):
        for index in range(60):
            self.grant(grant_id="G-%03d" % index,
                       source_id="C-%d" % (100 + index))
        for index in range(60):
            self.ledger.create_ticket(self.conn, "PROJ-%03d" % index, "t",
                                      at="2026-12-22T10:00:00")
        for index in range(300):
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
        self.assertGreaterEqual(self.kinds(pack).count("grant"), 60)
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
        self.grant(grant_id="G-1", source_id="C-1", scope="merge")
        self.grant(grant_id="G-2", source_id="C-2", scope="review")
        self.conn.execute("UPDATE grants SET expires_at='2031-01-01T00:00:00' "
                          "WHERE id='G-2'")
        pack = resume.build(self.conn, register=self.register,
                            leases=self.leases, at="2026-12-22T10:00:00")
        errors = [one for one in pack.unreadable if one["kind"] == "grants"]
        self.assertGreaterEqual(len(errors), 1)
        self.assertIn("G-2", " ".join(one["why"] for one in errors))
        self.assertEqual([one.id for one in pack.entries
                          if one.kind == "grant"], [])

    def test_directives_carry_their_full_text(self):
        text = "the owner said so"
        self.register.record_ruling(ifc.Ruling(
            ruling_id="RU-1", kind="directive", text=text,
            text_hash=ledger_module.text_hash(text), source_id="C-9",
            author_kind="owner", verbatim=True))
        self.register.record_directive("RU-1", text)
        pack = resume.build(self.conn, register=self.register,
                            leases=self.leases, at="2026-12-22T10:00:00")
        directives = [one for one in pack.entries if one.kind == "directive"]
        self.assertEqual(len(directives), 1)
        self.assertIn(text, directives[0].line())

    def test_a_hold_carries_its_reason_and_predicates(self):
        self.register.place_hold(
            "s1/a", "the owner is away", "C-1",
            (ifc.HoldPredicate("at_green", at_id="AT-1"),))
        pack = resume.build(self.conn, register=self.register,
                            leases=self.leases, at="2026-12-22T10:00:00")
        holds = [one for one in pack.entries if one.kind == "hold"]
        self.assertEqual(len(holds), 1)
        self.assertIn("the owner is away", holds[0].line())
        self.assertIn("predicates=", holds[0].line())


class Hold(_Base):
    """AUT-1: the hold gates its scope; work outside it goes on."""

    def test_lead_owned_work_is_dispatched_during_a_hold(self):
        hold = self.register.place_hold(
            "merge", "the owner is away", "C-1",
            (ifc.HoldPredicate("at_green", at_id="AT-1"),))
        pack = resume.build(self.conn, register=self.register,
                            leases=self.leases, at="2026-12-22T10:00:00")
        holds = [one for one in pack.entries if one.kind == "hold"]
        self.assertEqual(holds[0].state, "held")
        during = resume.plan_next(self.conn, holds=[hold],
                                  items=[{"id": "gated-1", "gated": True},
                                         {"id": "lead-1", "gated": False}])
        self.assertEqual(during["action"]["id"], "lead-1")
        self.assertFalse(during["gated"])
        self.assertEqual(during["hold"], hold.hold_id)

    def test_a_hold_with_no_lead_owned_item_names_why(self):
        hold = self.register.place_hold(
            "merge", "the owner is away", "C-1",
            (ifc.HoldPredicate("at_green", at_id="AT-1"),))
        answer = resume.plan_next(self.conn, holds=[hold],
                                  items=[{"id": "gated-1", "gated": True}])
        self.assertIsNone(answer["action"])
        self.assertEqual(answer["reason"], "hold_active:no_lead_owned_item")

    def test_no_item_names_why_there_is_none(self):
        answer = resume.plan_next(self.conn, items=[])
        self.assertIsNone(answer["action"])
        self.assertEqual(answer["reason"], "no_ready_item")


if __name__ == "__main__":
    unittest.main()
