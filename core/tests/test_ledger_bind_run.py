#!/usr/bin/env python3
"""`Ledger.bind_run`: the two facts a close reads, written by the one producer.

Round 2's lead decision (S6-A B4): `runs.session_id` and `tickets.branch` had no
production writer, so every honest close refused for want of a lane. `bind_run`
is that writer; the dispatch of S7a-B calls it when it binds a session.

What is proved here:

  * `Bind.test_a_run_is_bound_to_its_session_and_branch` — the normal way, and
    the event that carries it.
  * `Bind.test_the_same_binding_twice_is_the_same_fact` — an idempotent repeat
    writes no second event.
  * `Bind.test_another_session_on_a_bound_run_is_refused` — and another branch.
  * `Bind.test_the_session_is_compared_without_case` — the lease store's rule.
  * `Bind.test_a_moved_revision_writes_nothing` — the CAS is inside the unit.
  * `Bind.test_an_unknown_run_or_empty_branch_is_refused` — typed, not a
    traceback.

Run: python -m unittest discover -s core/tests -v
"""
import atexit
import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT / "core") not in sys.path:
    sys.path.insert(0, str(ROOT / "core"))

import contract_suite  # noqa: E402
import interfaces as ifc  # noqa: E402
import ledger as ledger_mod  # noqa: E402

NOW = "2026-12-24T12:00:00"
TICKET = contract_suite.SEED_TICKET
_SEEDED = {}


def seeded_store():
    if "path" not in _SEEDED:
        directory = Path(tempfile.mkdtemp(prefix="bvh-bind-tpl-"))
        _SEEDED["directory"] = directory
        atexit.register(shutil.rmtree, directory, ignore_errors=True)
        path = directory / "control.db"
        bootstrap = ledger_mod.Ledger.create(path, at=NOW)
        try:
            contract_suite.seed(bootstrap)
        finally:
            bootstrap.close()
        _SEEDED["path"] = path
    return _SEEDED["path"]


class Base(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp(prefix="bvh-bind-"))
        self.addCleanup(shutil.rmtree, self.dir, ignore_errors=True)
        self.path = self.dir / "control.db"
        shutil.copyfile(seeded_store(), self.path)
        self.ledger = ledger_mod.Ledger.open(self.path)
        self.addCleanup(self.ledger.close)
        self.conn = self.ledger.connection()
        self.ledger.open_run(self.conn, "RUN-1", TICKET, at=NOW)

    def bind(self, **overrides):
        values = dict(run_id="RUN-1", session_id="S-1", branch="step/S6-A",
                      expected_revision=1, at=NOW)
        values.update(overrides)
        return self.ledger.bind_run(self.conn, **values)

    def run_row(self):
        return self.conn.execute("SELECT * FROM runs WHERE id='RUN-1'").fetchone()

    def ticket_row(self):
        return self.conn.execute("SELECT * FROM tickets WHERE key=?",
                                 (TICKET,)).fetchone()

    def events(self):
        return self.conn.execute(
            "SELECT COUNT(*) FROM events WHERE entity_type='run' AND "
            "entity_id='RUN-1' AND kind='note'").fetchone()[0]

    def assertRefused(self, code, function, *args, **kwargs):
        with self.assertRaises(ifc.InterfaceRefused) as caught:
            function(*args, **kwargs)
        self.assertEqual(caught.exception.code, code, str(caught.exception))
        return caught.exception


class Bind(Base):
    def test_a_run_is_bound_to_its_session_and_branch(self):
        row = self.bind()
        self.assertEqual(row["session_id"], "S-1")
        self.assertEqual(self.ticket_row()["branch"], "step/S6-A")
        self.assertEqual(self.events(), 1)
        event = self.conn.execute(
            "SELECT payload FROM events WHERE entity_type='run' AND "
            "entity_id='RUN-1' AND kind='note'").fetchone()
        self.assertIn("S-1", event["payload"])
        self.assertIn("step/S6-A", event["payload"])

    def test_the_same_binding_twice_is_the_same_fact(self):
        self.bind()
        self.bind(expected_revision=2)
        self.assertEqual(self.events(), 1)
        self.assertEqual(self.run_row()["session_id"], "S-1")

    def test_the_session_is_compared_without_case(self):
        self.bind()
        self.bind(session_id="  s-1  ", expected_revision=2)
        self.assertEqual(self.events(), 1)
        self.assertEqual(self.run_row()["session_id"], "S-1")

    def test_another_session_on_a_bound_run_is_refused(self):
        self.bind()
        self.assertRefused("illegal_transition", self.bind,
                           session_id="S-9", expected_revision=2)
        self.assertEqual(self.run_row()["session_id"], "S-1")

    def test_another_branch_on_a_bound_run_is_refused(self):
        self.bind()
        self.assertRefused("illegal_transition", self.bind,
                           branch="step/other", expected_revision=2)
        self.assertEqual(self.ticket_row()["branch"], "step/S6-A")

    def test_the_branch_is_compared_exactly(self):
        self.bind()
        self.assertRefused("illegal_transition", self.bind,
                           branch="Step/S6-A", expected_revision=2)

    def test_a_moved_revision_writes_nothing(self):
        self.assertRefused("stale_revision", self.bind, expected_revision=0)
        self.assertIsNone(self.run_row()["session_id"])
        self.assertIsNone(self.ticket_row()["branch"])
        self.assertEqual(self.events(), 0)

    def test_an_unknown_run_is_refused(self):
        self.assertRefused("argument_missing", self.bind, run_id="RUN-9")

    def test_an_empty_branch_is_refused(self):
        self.assertRefused("argument_missing", self.bind, branch="   ")
        self.assertIsNone(self.run_row()["session_id"])

    def test_a_number_is_not_a_session(self):
        self.assertRefused("argument_missing", self.bind, session_id=7)


if __name__ == "__main__":
    unittest.main()
