#!/usr/bin/env python3
"""LED-3#2 on the shipped paths and store: the agent cannot write a receipt.

The audit (recut rc-1) found the named tests covering the spool-origin check and
the agent-role resolver separately, and the spool test itself storing the same
payload after relabelling its origin. So both are asked here as the agent would
ask them:

* the store a receipt lives in (`state/control.db`) is resolved for the **agent**
  role, for every write the agent could attempt, and refused by name -- while the
  governor's own resolve returns the very path (the twin);
* a request that arrives through the shipped spool writer and supplies a receipt
  is refused by the store, and nothing is written; the governor's own receipt on
  the same store is stored.

Red when an agent's write under a governor-owned root resolves, or when a spool
request's supplied result is stored.

What is NOT shown here is the agent's own OS permissions on the store (3.1's
identity record): under one login the platform cannot tell the caller apart, so
that reading belongs to a live leg.
"""
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
_CORE = ROOT / "core"
if str(_CORE) not in sys.path:
    sys.path.insert(0, str(_CORE))

import contract_suite  # noqa: E402
import interfaces as ifc  # noqa: E402
import ledger as ledger_mod  # noqa: E402
import paths  # noqa: E402
import receipt_store  # noqa: E402
import state_service as svc  # noqa: E402

NOW = "2026-12-21T00:00:00"
TICKET = contract_suite.SEED_TICKET
TREE = "the-tree-the-governor-saw"


class Store(unittest.TestCase):
    """A seeded control.db of the test's own, and the register's tickets."""

    def setUp(self):
        self.dir = Path(tempfile.mkdtemp(prefix="proof-receipt-"))
        self.addCleanup(__import__("shutil").rmtree, self.dir, ignore_errors=True)
        self.db = self.dir / "control.db"
        bootstrap = ledger_mod.Ledger.create(self.db, at=NOW)
        try:
            contract_suite.seed(bootstrap)
        finally:
            bootstrap.close()
        self.ledger = ledger_mod.Ledger.open(self.db)
        self.addCleanup(self.ledger.close)
        self.store = receipt_store.ReceiptStore(self.ledger)
        self.conn = self.ledger.connection()

    def counts(self):
        return (self.conn.execute("SELECT COUNT(*) FROM receipts").fetchone()[0],
                self.conn.execute(
                    "SELECT COUNT(*) FROM events WHERE entity_type='receipt'"
                ).fetchone()[0])

    def receipt(self, **over):
        body = dict(
            receipt_id="R-PROOF-1", ticket_key=TICKET,
            acceptance_item="row 23", assignment_id="A-9",
            provider_kind="code_host_run", provider_id="run-1",
            origin="code_host_run", input_hash="in-1", artifact_hash="art-1",
            tree_hash=TREE, observed_tree_hash=TREE,
            terminal_status="passed", verified_tree=TREE,
            issued_by="governor", issued_at=NOW, usage_state="unknown",
            evidence_hash="ev-1")
        body.update(over)
        return ifc.Receipt(**body)

    def payload(self, **over):
        body = dict(
            receipt_id="R-SPOOL", ticket_key=TICKET, acceptance_item="row 23",
            assignment_id="A-9", provider_kind="session", provider_id="sid-9",
            origin="spool", input_hash="in", artifact_hash="art",
            tree_hash=TREE, observed_tree_hash=TREE, terminal_status="passed",
            verified_tree=TREE, issued_by="governor", issued_at=NOW,
            usage_state="unknown")
        body.update(over)
        return body


class Write(Store):
    """The write the agent would make, at the path the shipped resolver judges."""

    def test_every_agent_write_under_the_store_s_root_is_refused_by_name(self):
        """Red: an agent's write into `state/` resolves and the store is open to it."""
        state = paths.default_roots()["state"]
        target = state / "control.db"
        for op in ("write", "append", "overwrite", "delete"):
            with self.subTest(op):
                with self.assertRaises(paths.PathRefused) as caught:
                    paths.resolve(op, target, role="agent")
                self.assertEqual(caught.exception.reason, "gov_only")
                self.assertEqual(caught.exception.root, "state")
        # the same write, by the governor's own role, is the same path
        self.assertEqual(paths.resolve("write", target, role="governor"), target)
        # the custody and gov roots hold a receipt's evidence; an agent writes none
        for key in ("custody", "gov"):
            with self.subTest(key):
                one = paths.default_roots()[key] / "evidence.json"
                with self.assertRaises(paths.PathRefused) as caught:
                    paths.resolve("write", one, role="agent")
                self.assertEqual(caught.exception.reason, "gov_only")


class Supplied(Store):
    """A spool request asks for a receipt; it never supplies one."""

    def test_a_request_that_supplies_a_result_is_refused_and_writes_nothing(self):
        """Red: a lane's payload relabelled is a receipt the store accepts."""
        spool = self.dir / "spool"
        request = ifc.StateRequest(
            request_id="REQ-RECEIPT", sid="sid-1", verb="receipt",
            register_revision=1, ticket_key=TICKET,
            payload={"receipt": self.payload()})
        written = svc.write_request(spool, request, at=NOW)
        self.assertTrue(written.is_file(), "the spool writer wrote no request")
        supplied = svc.read_request(written).payload["receipt"]
        self.assertEqual(supplied["origin"], "spool")
        with self.assertRaises(ifc.InterfaceRefused) as caught:
            self.store.issue(ifc.Receipt(**supplied))
        self.assertEqual(caught.exception.code, ifc.RECEIPT_SPOOL_SUPPLIED)
        self.assertEqual(self.counts(), (0, 0),
                         "the refused receipt left a row or an event behind")

    def test_the_governor_s_own_receipt_on_the_same_store_is_stored(self):
        """The twin: the store is open to the governor, so the refusal is the rule."""
        stored = self.store.issue(self.receipt())
        self.assertEqual(stored.receipt_id, "R-PROOF-1")
        self.assertEqual(stored.verified_tree, TREE)
        self.assertEqual(self.counts(), (1, 1))


if __name__ == "__main__":
    unittest.main()
