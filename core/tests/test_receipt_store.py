#!/usr/bin/env python3
"""Receipts on `control.db` (LED-3): the evidence fields, the tree, the hash.

What is proved here, and by which test:

  * `Tree.test_a_receipt_for_another_tree_is_rejected` — a receipt is for the
    tree the governor saw and for the tree the ledger holds; another tree is
    refused, and so is a row that disagrees with its own ledger event.
  * `Shape.test_a_multi_ticket_receipt_is_refused` — one receipt names one
    ticket key, so the 17-ticket receipt of the December lessons is refused.
  * `Spool.test_a_request_supplying_a_result_is_refused` — a request written
    through the shipped spool writer can ask for a receipt and never supply one.
  * `Evidence.test_a_missing_field_is_refused` — every evidence field is
    required; a store may not fill one in.
  * `Hash.test_crlf_and_lf_agree` and `Hash.test_one_changed_byte_changes_the_hash`
    — a tracked text has one hash across checkouts, a generated file is its
    exact bytes, and one changed byte changes the tree a receipt covers.
  * `LedgerCoupling.*` — the receipt and its ledger event commit together or
    not at all, including a process killed between them.

Every store is a real `control.db` in a temporary directory, opened through
`state_schema.open_control` by `ledger.Ledger`; no test writes under a governor
root and none touches this machine's loop or gate state.

Run: python -m unittest discover -s core/tests -v
"""
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT / "core") not in sys.path:
    sys.path.insert(0, str(ROOT / "core"))

import contract_suite  # noqa: E402
import interfaces as ifc  # noqa: E402
import ledger as ledger_mod  # noqa: E402
import receipt_store  # noqa: E402
import state_service as svc  # noqa: E402
import sweeper  # noqa: E402

NOW = "2026-12-21T00:00:00"
TICKET = contract_suite.SEED_TICKET
ROW_COLUMNS = receipt_store.ROW_COLUMNS


class Base(unittest.TestCase):
    """One real store per test, the contract seed in it, one store object."""

    def setUp(self):
        self.dir = Path(tempfile.mkdtemp(prefix="bvh-receipt-"))
        self.addCleanup(shutil.rmtree, self.dir, ignore_errors=True)
        self.path = self.dir / "control.db"
        self.ledger = ledger_mod.Ledger.create(self.path, at=NOW)
        self.addCleanup(self.ledger.close)
        contract_suite.seed(self.ledger)
        self.store = receipt_store.ReceiptStore(self.ledger)

    # -- fixtures ---------------------------------------------------------
    def receipt(self, **overrides):
        values = {
            "receipt_id": "R-1", "ticket_key": TICKET,
            "acceptance_item": "row 16", "assignment_id": "A-1",
            "provider_kind": "session", "provider_id": "sid-1",
            "origin": "governor", "input_hash": "in", "artifact_hash": "art",
            "tree_hash": "tree", "observed_tree_hash": "tree",
            "terminal_status": "passed", "verified_tree": "tree",
            "issued_by": "governor", "issued_at": NOW,
            "usage_state": "unknown", "evidence_hash": "ev",
        }
        values.update(overrides)
        return ifc.Receipt(**values)

    def counts(self):
        conn = self.ledger.connection()
        rows = conn.execute("SELECT COUNT(*) FROM receipts").fetchone()[0]
        events = conn.execute(
            "SELECT COUNT(*) FROM events WHERE kind='receipt'").fetchone()[0]
        return rows, events

    def assertRefused(self, code, function, *args, **kwargs):
        with self.assertRaises(ifc.InterfaceRefused) as caught:
            function(*args, **kwargs)
        self.assertEqual(caught.exception.code, code, str(caught.exception))
        return caught.exception

    def write_row_directly(self, receipt_id, tree, terminal_status="failed"):
        """A row written behind the store's back, as a bug or a bypass would."""
        values = {
            "id": receipt_id, "ticket_key": TICKET, "run_id": None,
            "acceptance_item": "row 16", "assignment_id": "A-1",
            "provider_kind": "session", "provider_id": "sid-1",
            "origin": "governor", "input_hash": "in", "artifact_hash": "art",
            "tree_hash": tree, "observed_tree_hash": tree,
            "terminal_status": terminal_status, "verified_tree": tree,
            "usage_id": None, "usage_state": "unknown",
            "issued_by": "governor", "issued_at": NOW, "evidence_hash": "ev",
        }
        self.ledger.connection().execute(
            "INSERT INTO receipts(%s) VALUES(%s)"
            % (", ".join(ROW_COLUMNS), ", ".join("?" * len(ROW_COLUMNS))),
            tuple(values[name] for name in ROW_COLUMNS))


# ---------------------------------------------------------------------------
# 5 #16: a receipt for another tree is rejected.
# ---------------------------------------------------------------------------

class Tree(Base):
    def test_a_receipt_for_another_tree_is_rejected(self):
        issued = self.store.issue(self.receipt(tree_hash="tree-a",
                                              observed_tree_hash="tree-a",
                                              verified_tree="tree-a"))
        self.assertIsInstance(issued, ifc.Receipt)
        self.assertEqual(issued.tree_hash, "tree-a")
        self.assertEqual(issued.observed_tree_hash, "tree-a")

        # the tree it is for: found; any other tree: refused
        self.assertEqual(
            self.store.validate("R-1", "tree-a").receipt_id, "R-1")
        self.assertRefused(ifc.RECEIPT_TREE_MISMATCH,
                           self.store.validate, "R-1", "tree-b")

        # a receipt is for the tree the governor saw
        self.assertRefused(
            ifc.RECEIPT_TREE_MISMATCH, self.store.issue,
            self.receipt(receipt_id="R-2", tree_hash="tree-a",
                         observed_tree_hash="tree-b", verified_tree="tree-a"))
        # a passed receipt verifies the tree it names
        self.assertRefused(
            ifc.RECEIPT_TREE_MISMATCH, self.store.issue,
            self.receipt(receipt_id="R-3", verified_tree="tree-b"))

        # and none of the refusals wrote anything
        self.assertEqual(self.counts(), (1, 1))

    def test_a_row_that_disagrees_with_its_ledger_event_is_rejected(self):
        """The tree in the ledger is the authority, not the row's own column."""
        conn = self.ledger.connection()
        # clean twin: a failed receipt whose row and event agree validates
        good = self.store.issue(self.receipt(
            receipt_id="R-GOOD", terminal_status="failed",
            verified_tree="tree-b"))
        self.assertEqual(self.store.validate(good.receipt_id,
                                             "tree").receipt_id, "R-GOOD")

        # a row with the tree in it and an event that names another tree
        self.write_row_directly("R-SNEAK", "tree-a")
        self.ledger.append(conn, ifc.Event(
            event_id="receipt:R-SNEAK", kind="receipt",
            entity_type="receipt", entity_id="R-SNEAK", at=NOW,
            ticket_key=TICKET, evidence_hash="tree-b",
            payload={"tree_hash": "tree-b"}), 0)
        self.assertRefused(ifc.RECEIPT_TREE_MISMATCH,
                           self.store.validate, "R-SNEAK", "tree-a")

        # a row with no ledger event at all is not a receipt
        self.write_row_directly("R-ORPHAN", "tree-c")
        self.assertRefused(ifc.RECEIPT_INCOMPLETE,
                           self.store.validate, "R-ORPHAN", "tree-c")
        self.assertRefused(ifc.RECEIPT_INCOMPLETE,
                           self.store.read, "R-ORPHAN")

        # an event that cannot be read is unknown, never "the same tree"
        self.write_row_directly("R-GARBLED", "tree-d")
        conn.execute(
            "INSERT INTO events(id, seq, at, kind, entity_type, entity_id, "
            "payload) VALUES(?, ?, ?, 'receipt', 'receipt', ?, ?)",
            ("EV-garbled", 10000, NOW, "R-GARBLED", "{not json"))
        self.assertRefused(ifc.RECEIPT_INCOMPLETE,
                           self.store.validate, "R-GARBLED", "tree-d")


# ---------------------------------------------------------------------------
# 5 #23: one ticket key per receipt; the 17-ticket receipt is refused.
# ---------------------------------------------------------------------------

class Shape(Base):
    def test_a_multi_ticket_receipt_is_refused(self):
        seventeen = ", ".join("K-%02d" % number for number in range(1, 18))
        self.assertEqual(len(seventeen.split(",")), 17)
        refused = self.assertRefused(
            ifc.RECEIPT_INCOMPLETE, self.store.issue,
            self.receipt(ticket_key=seventeen))
        self.assertIn("one tracker key", str(refused))

        for joined in (" ".join(["PROJ-1", "PROJ-2"]),
                       "\n".join(["PROJ-1", "PROJ-2"]),
                       "PROJ-1,PROJ-2"):
            with self.subTest(joined=joined):
                self.assertRefused(ifc.RECEIPT_INCOMPLETE, self.store.issue,
                                   self.receipt(receipt_id="R-M",
                                                ticket_key=joined))
        self.assertEqual(self.counts(), (0, 0))

        # clean twin: one real key passes, an unknown one is refused
        self.assertRefused(ifc.RECEIPT_INCOMPLETE, self.store.issue,
                           self.receipt(receipt_id="R-U",
                                        ticket_key="PROJ-404"))
        self.assertIsInstance(
            self.store.issue(self.receipt(receipt_id="R-OK")), ifc.Receipt)
        self.assertEqual(self.counts(), (1, 1))

    def test_a_receipt_uses_unknown_usage_not_zero(self):
        """GOV-5, the receipt's side: a missing reading is unknown, never 0."""
        stored = self.store.issue(self.receipt(receipt_id="R-UNK",
                                              acceptance_item="row 1"))
        self.assertEqual(stored.usage_state, "unknown")
        self.assertIsNone(stored.usage_id)

        refused = self.assertRefused(
            ifc.RECEIPT_INCOMPLETE, self.store.issue,
            self.receipt(receipt_id="R-REP", acceptance_item="row 2",
                         usage_state="reported"))
        self.assertIn("usage_id", str(refused))
        self.assertIn("reported in", str(refused))
        self.assertRefused(ifc.RECEIPT_INCOMPLETE, self.store.issue,
                           self.receipt(receipt_id="R-ZERO",
                                        acceptance_item="row 3",
                                        usage_state="zero"))

        reported = self.store.issue(self.receipt(
            receipt_id="R-USED", acceptance_item="row 4",
            usage_state="reported", usage_id="U-1"))
        self.assertEqual(reported.usage_state, "reported")
        self.assertEqual(reported.usage_id, "U-1")


# ---------------------------------------------------------------------------
# 5.1 R087 / R11: every evidence field is required.
# ---------------------------------------------------------------------------

class Evidence(Base):
    def test_a_missing_field_is_refused(self):
        for index, field in enumerate(sorted(ifc.Receipt.EVIDENCE_FIELDS)):
            with self.subTest(field=field, empty="none"):
                refused = self.assertRefused(
                    ifc.RECEIPT_INCOMPLETE, self.store.issue,
                    self.receipt(receipt_id="R-%d" % index, **{field: ""}))
                self.assertIn(field, str(refused))
            with self.subTest(field=field, empty="whitespace"):
                self.assertRefused(
                    ifc.RECEIPT_INCOMPLETE, self.store.issue,
                    self.receipt(receipt_id="R-w%d" % index, **{field: "  "}))
        self.assertEqual(self.counts(), (0, 0))

        # clean twin: the complete receipt is stored, once
        self.assertIsInstance(self.store.issue(self.receipt()), ifc.Receipt)
        self.assertEqual(self.counts(), (1, 1))

    def test_a_field_that_is_not_text_or_not_in_its_list_is_refused(self):
        self.assertRefused(ifc.RECEIPT_INCOMPLETE, self.store.issue,
                           self.receipt(artifact_hash=5))
        self.assertRefused(ifc.RECEIPT_INCOMPLETE, self.store.issue,
                           self.receipt(provider_kind="pigeon"))
        self.assertRefused(ifc.RECEIPT_INCOMPLETE, self.store.issue,
                           self.receipt(terminal_status="maybe"))
        self.assertEqual(self.counts(), (0, 0))

    def test_an_absent_receipt_is_refused_not_none(self):
        self.assertRefused(ifc.RECEIPT_INCOMPLETE, self.store.read,
                           "no-such-receipt")
        self.assertRefused(ifc.ARGUMENT_MISSING, self.store.read, "")
        self.assertRefused(ifc.ARGUMENT_MISSING, self.store.validate, "R-1", "")
        self.assertRefused(ifc.ARGUMENT_MISSING, self.store.validate, "", "t")


# ---------------------------------------------------------------------------
# LED-3 R11: a spool request can ask for a receipt, never supply one.
# ---------------------------------------------------------------------------

class Spool(Base):
    def test_a_request_supplying_a_result_is_refused(self):
        payload = {
            "receipt_id": "R-SPOOL", "ticket_key": TICKET,
            "acceptance_item": "row 23", "assignment_id": "A-9",
            "provider_kind": "session", "provider_id": "sid-9",
            "origin": "spool", "input_hash": "in", "artifact_hash": "art",
            "tree_hash": "spool-tree", "observed_tree_hash": "spool-tree",
            "terminal_status": "passed", "verified_tree": "spool-tree",
            "issued_by": "lane", "issued_at": NOW,
            "usage_state": "unknown",
        }
        spool = self.dir / "spool"
        request = ifc.StateRequest(
            request_id="REQ-RECEIPT", sid="sid-1", verb="receipt",
            register_revision=1, ticket_key=TICKET,
            payload={"receipt": payload})
        written = svc.write_request(spool, request, at=NOW)
        self.assertTrue(written.is_file())
        back = svc.read_request(written)
        supplied = back.payload["receipt"]
        self.assertEqual(supplied["origin"], "spool")

        self.assertRefused(ifc.RECEIPT_SPOOL_SUPPLIED, self.store.issue,
                           ifc.Receipt(**supplied))
        self.assertEqual(self.counts(), (0, 0))

        # the origin is the control, not the content: the governor's own
        # observation of the same fields is a receipt
        governor = dict(supplied, origin="governor", issued_by="governor")
        stored = self.store.issue(ifc.Receipt(**governor))
        self.assertEqual(stored.origin, "governor")
        self.assertEqual(self.counts(), (1, 1))

    def test_an_unknown_origin_is_refused(self):
        self.assertRefused(ifc.RECEIPT_ORIGIN_UNKNOWN, self.store.issue,
                           self.receipt(origin="somewhere"))
        self.assertEqual(self.counts(), (0, 0))


# ---------------------------------------------------------------------------
# 5.1 RUN-2/LED-3: CRLF and LF give one hash; one changed byte gives another.
# ---------------------------------------------------------------------------

class Hash(Base):
    def write(self, name, data):
        path = self.dir / name
        path.write_bytes(data)
        return path

    def test_crlf_and_lf_agree(self):
        """R23: a tracked file is hashed as its committed blob."""
        crlf = self.write("crlf.txt", b"first line\r\nsecond line\r\n")
        lf = self.write("lf.txt", b"first line\nsecond line\n")
        cr = self.write("cr.txt", b"first line\rsecond line\r")

        one = receipt_store.file_hash(crlf)
        self.assertEqual(one, receipt_store.file_hash(lf))
        self.assertEqual(one, receipt_store.file_hash(cr))
        self.assertEqual(one, receipt_store.tracked_hash(b"first line\nsecond line\n"))

        # a whole tree: the same paths, the same digests, whatever the checkout
        self.assertEqual(
            receipt_store.tree_hash({"src/a.py": one, "README.md": one}),
            receipt_store.tree_hash({"README.md": one, "src/a.py": one}))

        # and the receipt covers both checkouts, because the tree is one
        stored = self.store.issue(self.receipt(
            tree_hash="tree", observed_tree_hash="tree", verified_tree="tree"))
        self.assertEqual(self.store.validate(stored.receipt_id, "tree").tree_hash,
                         "tree")

    def test_a_generated_file_is_its_exact_bytes(self):
        """R23: a generated or custody file is the bytes kept, not normalised."""
        crlf = self.write("gen-crlf.bin", b"header\r\nbody\r\n")
        lf = self.write("gen-lf.bin", b"header\nbody\n")
        self.assertNotEqual(receipt_store.file_hash(crlf, "exact"),
                            receipt_store.file_hash(lf, "exact"))
        self.assertEqual(receipt_store.file_hash(crlf, "exact"),
                         receipt_store.exact_hash(b"header\r\nbody\r\n"))
        self.assertRefused(ifc.RECEIPT_INCOMPLETE, receipt_store.file_hash,
                           crlf, "widget")

    def test_one_changed_byte_changes_the_hash(self):
        original = self.write("keep.txt", b"alpha\nbeta\ngamma\n")
        changed = self.write("keep-b.txt", b"alpha\nbEta\ngamma\n")
        one_byte = self.write("keep-c.txt", b"alpha\nbeta\ngammb\n")

        base = receipt_store.tree_hash({"keep.txt": receipt_store.file_hash(original)})
        self.assertNotEqual(
            base, receipt_store.tree_hash(
                {"keep.txt": receipt_store.file_hash(changed)}))
        self.assertNotEqual(
            base, receipt_store.tree_hash(
                {"keep.txt": receipt_store.file_hash(one_byte)}))
        # a lost or added path is a different tree too
        same_file_twice = receipt_store.tree_hash(
            {"keep.txt": receipt_store.file_hash(original),
             "other.txt": receipt_store.file_hash(original)})
        self.assertNotEqual(base, same_file_twice)
        self.assertEqual(
            base,
            receipt_store.tree_hash(
                {"keep.txt": receipt_store.file_hash(original)}))

        # the store refuses the receipt for the changed tree
        stored = self.store.issue(self.receipt(
            tree_hash=base, observed_tree_hash=base, verified_tree=base))
        self.assertEqual(self.store.validate(stored.receipt_id, base).tree_hash,
                         base)
        other = receipt_store.tree_hash(
            {"keep.txt": receipt_store.file_hash(changed)})
        self.assertRefused(ifc.RECEIPT_TREE_MISMATCH, self.store.validate,
                           stored.receipt_id, other)

    def test_a_tree_that_is_empty_or_a_file_that_is_absent_is_refused(self):
        self.assertRefused(ifc.RECEIPT_INCOMPLETE, receipt_store.tree_hash, {})
        self.assertRefused(ifc.RECEIPT_INCOMPLETE, receipt_store.tree_hash,
                           {"a": ""})
        # a bare string is not a row, however many characters it has
        self.assertRefused(ifc.RECEIPT_INCOMPLETE, receipt_store.tree_hash,
                           ["ab"])
        self.assertRefused(ifc.RECEIPT_INCOMPLETE, receipt_store.tree_hash,
                           [("a", "b"), ("a", "c")])
        self.assertRefused(ifc.RECEIPT_INCOMPLETE, receipt_store.file_hash,
                           self.dir / "absent.txt")

    def test_a_reparse_point_is_not_hashed_through(self):
        """A junction is not a symlink (`islink` says False), so it needs a test."""
        target = self.dir / "target"
        target.mkdir()
        (target / "x.txt").write_bytes(b"x\n")
        link = self.dir / "link"
        try:
            import _winapi
            _winapi.CreateJunction(str(target), str(link))
        except (ImportError, OSError) as exc:      # pragma: no cover
            self.fail(f"a junction could not be made here: {exc}")
        self.assertFalse(os.path.islink(link))
        self.assertTrue(sweeper.is_reparse_point(link))
        refused = self.assertRefused(ifc.RECEIPT_INCOMPLETE,
                                     receipt_store.file_hash, link)
        self.assertIn("reparse", str(refused))
        # the target itself is an ordinary file and is hashed
        self.assertEqual(receipt_store.file_hash(target / "x.txt"),
                         receipt_store.tracked_hash(b"x\n"))


# ---------------------------------------------------------------------------
# One transaction: the receipt and its ledger event commit together or not.
# ---------------------------------------------------------------------------

class LedgerCoupling(Base):
    def test_a_receipt_and_its_event_commit_together(self):
        stored = self.store.issue(self.receipt(tree_hash="tree-t",
                                              observed_tree_hash="tree-t",
                                              verified_tree="tree-t"))
        conn = self.ledger.connection()
        events = conn.execute(
            "SELECT id, entity_type, entity_id, kind, evidence_hash, payload "
            "FROM events WHERE kind='receipt'").fetchall()
        self.assertEqual(len(events), 1)
        event = events[0]
        self.assertEqual(event["entity_type"], "receipt")
        self.assertEqual(event["entity_id"], stored.receipt_id)
        self.assertEqual(event["evidence_hash"], "tree-t")
        self.assertEqual(json.loads(event["payload"])["tree_hash"], "tree-t")
        self.assertEqual(stored.evidence_hash,
                         json.loads(event["payload"])["evidence_hash"])

    def test_a_failed_row_write_rolls_the_event_back(self):
        def broken(conn, receipt, evidence_hash):
            raise sqlite3.OperationalError("disk I/O error")

        with mock.patch.object(receipt_store, "_insert_row", broken):
            self.assertRefused(ifc.SCHEMA_REFUSED, self.store.issue,
                               self.receipt())
        self.assertEqual(self.counts(), (0, 0))
        # and the store still writes afterwards: nothing was left open
        self.assertIsInstance(self.store.issue(self.receipt()), ifc.Receipt)
        self.assertEqual(self.counts(), (1, 1))

    def test_a_killed_process_leaves_neither(self):
        """The process dies after the ledger event and before the receipt row."""
        spec = json.dumps({
            "receipt_id": "R-KILLED", "ticket_key": TICKET,
            "acceptance_item": "row 23", "assignment_id": "A-1",
            "provider_kind": "session", "provider_id": "sid-1",
            "origin": "governor", "input_hash": "in", "artifact_hash": "art",
            "tree_hash": "tree-k", "observed_tree_hash": "tree-k",
            "terminal_status": "passed", "verified_tree": "tree-k",
            "issued_by": "governor", "issued_at": NOW,
            "usage_state": "unknown", "evidence_hash": "ev",
        })
        script = "\n".join([
            "import json, os, sys",
            "sys.path.insert(0, sys.argv[1])",
            "import interfaces as ifc, ledger, receipt_store",
            "def die(conn, receipt, evidence_hash):",
            "    os._exit(9)",
            "receipt_store._insert_row = die",
            "store = receipt_store.ReceiptStore(ledger.Ledger.open(sys.argv[2]))",
            "store.issue(ifc.Receipt(**json.loads(sys.argv[3])))",
        ])
        child = subprocess.run(
            [sys.executable, "-c", script, str(ROOT / "core"), str(self.path),
             spec], capture_output=True, text=True, timeout=120)
        self.assertEqual(child.returncode, 9,
                         f"child said: {child.stdout} {child.stderr}")
        # nothing of the transaction is visible after the crash
        self.assertEqual(self.counts(), (0, 0))
        conn = self.ledger.connection()
        self.assertEqual(conn.execute("PRAGMA integrity_check").fetchone()[0],
                         "ok")
        # and the same receipt is written once afterwards, by the same store
        self.assertIsInstance(self.store.issue(self.receipt(
            receipt_id="R-KILLED", tree_hash="tree-k",
            observed_tree_hash="tree-k", verified_tree="tree-k")), ifc.Receipt)
        self.assertEqual(self.counts(), (1, 1))

    def test_the_store_computes_the_evidence_hash_and_it_covers_the_row(self):
        """A caller's evidence hash is a claim; the store hashes what it writes."""
        first = self.store.issue(self.receipt(receipt_id="R-H1",
                                             acceptance_item="row 1"))
        self.assertNotEqual(first.evidence_hash, "ev")
        self.assertEqual(first.evidence_hash,
                         receipt_store.evidence_hash(
                             self.receipt(receipt_id="R-H1",
                                          acceptance_item="row 1")))
        # an absent usage is hashed as the unknown it is stored as
        self.assertEqual(
            receipt_store.evidence_hash(self.receipt(usage_state=None)),
            receipt_store.evidence_hash(self.receipt(usage_state="unknown")))
        # one changed field is a different receipt
        self.assertNotEqual(
            first.evidence_hash,
            receipt_store.evidence_hash(self.receipt(
                receipt_id="R-H1", acceptance_item="row 1",
                artifact_hash="other")))

    def test_the_same_receipt_id_is_refused_twice(self):
        self.store.issue(self.receipt())
        refused = self.assertRefused(ifc.RECEIPT_INCOMPLETE, self.store.issue,
                                     self.receipt())
        self.assertIn("receipt_id", str(refused))
        self.assertEqual(self.counts(), (1, 1))

    def test_one_passed_receipt_per_tree_and_a_failed_one_blocks_nothing(self):
        self.store.issue(self.receipt(receipt_id="R-A"))
        self.assertRefused(ifc.RECEIPT_INCOMPLETE, self.store.issue,
                           self.receipt(receipt_id="R-B"))
        # a failed receipt for the same item and tree blocks nothing
        failed = self.store.issue(self.receipt(
            receipt_id="R-F", terminal_status="failed", verified_tree="tree"))
        self.assertEqual(failed.terminal_status, "failed")
        # a passed receipt for another tree is a new receipt
        other = self.store.issue(self.receipt(
            receipt_id="R-C", tree_hash="tree-2",
            observed_tree_hash="tree-2", verified_tree="tree-2"))
        self.assertEqual(other.tree_hash, "tree-2")
        self.assertEqual(self.counts(), (3, 3))

    def test_a_passed_receipt_cannot_be_updated_replaced_or_deleted(self):
        """The guards on the table this package owns, on every verb S2-IF lists."""
        self.store.issue(self.receipt())
        conn = self.ledger.connection()
        marks = ", ".join("?" * len(ROW_COLUMNS))
        columns = ", ".join(ROW_COLUMNS)
        row = ("R-1", TICKET, None, "row 16", "A-1", "session", "sid-1",
               "governor", "in", "art", "tree", "tree", "passed", "tree",
               None, "unknown", "governor", NOW, "ev")
        with self.assertRaises(sqlite3.IntegrityError):
            conn.execute("UPDATE receipts SET artifact_hash='other' WHERE id='R-1'")
        with self.assertRaises(sqlite3.IntegrityError):
            conn.execute("DELETE FROM receipts WHERE id='R-1'")
        with self.assertRaises(sqlite3.IntegrityError):
            conn.execute("INSERT OR REPLACE INTO receipts(%s) VALUES(%s)"
                         % (columns, marks), row)
        with self.assertRaises(sqlite3.IntegrityError):
            conn.execute("INSERT OR IGNORE INTO receipts(%s) VALUES(%s)"
                         % (columns, marks), row)
        with self.assertRaises(sqlite3.IntegrityError):
            conn.execute("INSERT INTO receipts(%s) VALUES(%s) ON CONFLICT(id) "
                         "DO UPDATE SET artifact_hash='other'"
                         % (columns, marks), row)
        self.assertEqual(self.counts(), (1, 1))

    def test_the_store_opens_the_ledgers_connection(self):
        """One store, one open path: the ledger's (S2.md rule 5)."""
        self.assertIs(self.store.connection(), self.ledger.connection())
        self.assertIs(self.store._conn, self.ledger.connection())

    def test_a_closed_connection_is_a_documented_refusal(self):
        self.ledger.connection().close()
        self.assertRefused(ifc.RECEIPT_INCOMPLETE, self.store.issue,
                           self.receipt())


# ---------------------------------------------------------------------------
# The frozen contract suite, in implemented mode, against the real store.
# ---------------------------------------------------------------------------

class Contract(Base):
    def factory(self):
        directory = Path(tempfile.mkdtemp(prefix="bvh-receipt-f-"))
        self.addCleanup(shutil.rmtree, directory, ignore_errors=True)
        store_ledger = ledger_mod.Ledger.create(directory / "control.db", at=NOW)
        self.addCleanup(store_ledger.close)
        store = receipt_store.ReceiptStore(store_ledger)
        contract_suite.seed(store.connection())
        return store

    def test_the_real_receipt_store_passes_the_frozen_suite(self):
        contract_suite.check_interface(self, "ReceiptStore", impl=self.factory(),
                                       expect="implemented", factory=self.factory)

    def test_the_sqlite_double_still_passes_it(self):
        import sqlite_doubles  # test code, the smaller reference
        contract_suite.check_interface(
            self, "ReceiptStore", impl=sqlite_doubles.SqliteReceiptStore(),
            expect="implemented", factory=sqlite_doubles.SqliteReceiptStore)

    def test_the_other_interfaces_are_still_stubs(self):
        """Stubs stay for what this package does not own."""
        for name in ("StateService", "LeaseStore", "AuthorityRegister",
                     "Ledger", "TrackerAdapter", "CodeHost"):
            with self.subTest(interface=name):
                contract_suite.check_interface(self, name, impl=ifc.stub(name),
                                               expect="stub")


if __name__ == "__main__":
    unittest.main()
