#!/usr/bin/env python3
"""P01: the resume pack and the one next action (LED-2, AUT-1).

The restore items (`led-1-restore-drill`, `led-1-restore-older-than-remote-write`)
belong to `core/backup.py`, which is PR #167 and not merged; they are NOT_DONE in
the lane report and no test stands in for them here.

Run: python -m unittest discover -s core/tests -v
"""
import shutil
import sys
import tempfile
import time
import unittest
import uuid
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "core"))

import grant_register  # noqa: E402
import interfaces as ifc  # noqa: E402
import ledger as ledger_module  # noqa: E402
import resume  # noqa: E402

# The 24-hour grant of plan row 5 #60, in the shape the B fixture carries: a
# scope, an owner source comment id, and an expiry a day out.
GRANT_FIXTURE = {
    "id": "G-24H",
    "scope": "merge",
    "source_kind": "owner_comment",
    "source_id": "C-24H",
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

    def record_grant(self, **values):
        grant = dict(GRANT_FIXTURE, **values)
        self.conn.execute(
            "INSERT INTO grants(id, scope, state, source_id, source_kind, "
            "expires_at, created_at) VALUES(?, ?, 'pending', ?, ?, ?, "
            "'2026-12-22T10:00:00')",
            (grant["id"], grant["scope"], grant["source_id"],
             grant["source_kind"], grant["expires_at"]))
        self.ledger.append(self.conn, ifc.Event(
            event_id="E-" + uuid.uuid4().hex[:8], kind="grant",
            entity_type="grant", entity_id=grant["id"],
            at="2026-12-22T10:00:00", actor="owner", actor_role="owner",
            state_to="pending", payload={"scope": grant["scope"]}), 0)
        return grant


class Resume(_Base):
    def test_a_24h_grant_is_loaded_from_the_fixture(self):
        grant = self.record_grant()
        pack = resume.build(self.conn, register=self.register)
        self.assertEqual(pack.unreadable, ())
        grants = [one for one in pack.entries if one.kind == "grant"]
        self.assertEqual(len(grants), 1)
        self.assertEqual(grants[0].id, grant["id"])
        self.assertEqual(grants[0].source, "owner_comment:C-24H")
        self.assertIn("expires=2026-12-23T10:00:00", grants[0].line())
        self.assertGreater(grants[0].revision, 0)
        self.assertIn(grants[0].line(), pack.text)
        self.assertEqual(len(pack.sha256), 64)

    def test_a_cold_start_finishes_inside_ten_minutes(self):
        # a store of realistic size: two thousand ledger events and three
        # hundred grants, read end to end
        self.conn.execute("BEGIN IMMEDIATE")
        for index in range(300):
            self.record_grant(id="G-%03d" % index,
                              source_id="C-%03d" % index)
        for index in range(1700):
            self.ledger.append(self.conn, ifc.Event(
                event_id="E-%05d" % index, kind="note",
                entity_type="ticket", entity_id="PROJ-%05d" % index,
                at="2026-12-22T10:00:00", actor="lead", actor_role="owner",
                payload={"n": index}), 0)
        self.conn.execute("COMMIT")
        started = time.perf_counter()
        pack = resume.build(self.conn, register=self.register)
        seconds = time.perf_counter() - started
        self.assertLess(seconds, TEN_MINUTES,
                        "a cold start took %.1fs" % seconds)
        self.assertGreaterEqual(len(pack.entries), 300)
        self.assertIn("grant", [one.kind for one in pack.entries])

    def test_an_unreadable_row_is_named_and_never_dropped(self):
        class Broken:
            def holds(self):
                raise OSError("the register cannot be read")

        pack = resume.build(self.conn, register=Broken())
        kinds = [one["kind"] for one in pack.unreadable]
        self.assertIn("holds", kinds)
        self.assertIn("UNREADABLE", pack.text)


class Hold(_Base):
    def test_lead_owned_work_is_dispatched_during_a_hold(self):
        hold = ifc.Hold(hold_id="H-1", scope="merge", reason="the owner is away",
                        source_id="C-1", state="active")
        items = [{"id": "gated-1", "gated": True},
                 {"id": "lead-1", "owner": "lead"}]
        during = resume.plan_next(self.conn, holds=[hold], items=items)
        self.assertEqual(during["action"]["id"], "lead-1")
        self.assertFalse(during["gated"])
        self.assertEqual(during["hold"], "H-1")
        after = resume.plan_next(self.conn, holds=[], items=items)
        self.assertEqual(after["action"]["id"], "gated-1")
        self.assertTrue(after["gated"])

    def test_a_hold_with_no_lead_owned_item_names_why(self):
        hold = ifc.Hold(hold_id="H-1", scope="merge", reason="the owner is away",
                        source_id="C-1", state="active")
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
