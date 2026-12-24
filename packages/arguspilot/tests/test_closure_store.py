#!/usr/bin/env python3
"""The closure record and its findings as ledger events (S2-2; CLO-1, CLO-3).

What is proved here, and by which test:

  * `Record.test_a_record_is_issued_and_read_back` — the ordinary way: one record
    per ticket, its three hashes, its items with their own text hashes, and a
    record hash that recomputes.
  * `Record.test_a_stale_revision_writes_nothing` — the CAS: a record issued on a
    revision that has moved is refused and the log has one more event, not two.
  * `Record.test_the_same_content_is_the_same_record_hash` — the hash covers
    what the record was issued for, not when it was written.
  * `Items.test_an_amended_item_is_another_record` — an amended acceptance item
    is another text hash and another record hash, so a record cannot be
    "current" for text it was not issued for.
  * `Items.test_a_caller_hash_that_disagrees_is_refused` — one hash rule.
  * `Incomplete.*` — a record with no items, no landed commit, no verdict and no
    waiver is refused: it would bind nothing.
  * `Clear.test_clearing_and_reissuing` — a cleared record is no current record,
    and a second clear is refused.
  * `Counts.*` — a read counts found/read/failed, and an event whose payload
    cannot be decoded is `failed`, never "no record" (CTL-2).
  * `Findings.*` — open, closed with a reason, a second close, a duplicate id,
    and the finding that stays open holding the ticket.
  * `Cli.*` — the same library through the shipped entry point.

Every store is a real `control.db` in a temporary directory, opened through
`state_schema.open_control` by `ledger.Ledger`. No test writes under a governor
root.

Run: python -m unittest discover -s packages/arguspilot/tests -v
"""
import atexit
import json
import os
import shutil
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
if str(ROOT / "core") not in sys.path:
    sys.path.insert(0, str(ROOT / "core"))
if str(ROOT / "packages" / "arguspilot") not in sys.path:
    sys.path.insert(0, str(ROOT / "packages" / "arguspilot"))

import closure_store  # noqa: E402
import contract_suite  # noqa: E402
import ledger as ledger_mod  # noqa: E402

NOW = "2026-12-24T10:00:00"
TICKET = contract_suite.SEED_TICKET
LANDED = "1" * 40
_SEEDED = {}


def seeded_store():
    """One migrated `control.db` with the contract seed, built once per process."""
    if "path" not in _SEEDED:
        directory = Path(tempfile.mkdtemp(prefix="bvh-closure-tpl-"))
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


def items(*texts):
    return [("row-%d" % number, text, "R-%d" % number, "observed")
            for number, text in enumerate(texts, 1)]


class Base(unittest.TestCase):
    """One real store per test, one store object."""

    def setUp(self):
        self.dir = Path(tempfile.mkdtemp(prefix="bvh-closure-"))
        self.addCleanup(shutil.rmtree, self.dir, ignore_errors=True)
        self.path = self.dir / "control.db"
        shutil.copyfile(seeded_store(), self.path)
        self.ledger = ledger_mod.Ledger.open(self.path)
        self.addCleanup(self.ledger.close)
        self.store = closure_store.ClosureStore(self.ledger)
        self.conn = self.ledger.connection()

    def issue(self, **overrides):
        values = dict(ticket_key=TICKET, acceptance_text="the owner's rule",
                      landed_commit=LANDED, expected_revision=0,
                      verdict_id="V-1", items=items("row one", "row two"),
                      at=NOW)
        values.update(overrides)
        return self.store.issue_record(self.conn, **values)

    def assertRefused(self, code, function, *args, **kwargs):
        with self.assertRaises(closure_store.ClosureRefused) as caught:
            function(*args, **kwargs)
        self.assertEqual(caught.exception.code, code, str(caught.exception))
        return caught.exception

    def events(self, entity_type=closure_store.RECORD_ENTITY, entity_id=TICKET):
        return self.conn.execute(
            "SELECT COUNT(*) FROM events WHERE entity_type=? AND entity_id=?",
            (entity_type, entity_id)).fetchone()[0]

    def write_undecodable_event(self, entity_type, entity_id, revision):
        """One event whose payload is not JSON, written behind the store's back."""
        self.conn.execute(
            "INSERT INTO events(id, seq, at, kind, entity_type, entity_id, "
            "revision_before, revision_after, payload) VALUES(?, "
            "(SELECT COALESCE(MAX(seq), 0) + 1 FROM events), ?, ?, ?, ?, 0, ?, "
            "'not a payload')",
            ("broken:%s:%d" % (entity_id, revision), NOW, "decision",
             entity_type, entity_id, revision))


class Record(Base):
    def test_a_record_is_issued_and_read_back(self):
        record = self.issue()
        self.assertEqual(record.ticket_key, TICKET)
        self.assertTrue(record.current)
        self.assertEqual(record.action, "issued")
        self.assertEqual(record.landed_commit, LANDED)
        self.assertEqual(record.verdict_id, "V-1")
        self.assertEqual(len(record.items), 2)
        self.assertEqual(
            record.items[0]["text_hash"],
            closure_store.item_text_hash("row one"))
        # the hash covers what the record was issued for, and it recomputes
        expected = closure_store.record_hash({
            "ticket_key": TICKET,
            "acceptance_text_hash": closure_store.item_text_hash(
                "the owner's rule"),
            "landed_commit": LANDED, "verdict_id": "V-1", "waiver_ids": [],
            "items": [{"item": one["item"], "text_hash": one["text_hash"]}
                      for one in record.items]})
        self.assertEqual(record.record_hash, expected)
        read = self.store.read_record(self.conn, TICKET)
        self.assertTrue(read.ok)
        self.assertEqual(read.counts, {"found": 1, "read": 1, "failed": 0})
        self.assertEqual(read.rows[0].record_hash, expected)

    def test_a_second_record_needs_the_moved_revision(self):
        self.issue()
        self.assertRefused("record_stale", self.issue)
        self.assertEqual(self.events(), 1)

    def test_a_stale_revision_writes_nothing(self):
        # a reader saw revision 0, somebody else issued a record, then this
        # writer's own issue is refused and writes no second event
        self.issue()
        with self.assertRaises(closure_store.ClosureRefused) as caught:
            self.issue(expected_revision=0, landed_commit="2" * 40)
        self.assertEqual(caught.exception.code, "record_stale")
        self.assertIn("revision 1", str(caught.exception))
        self.assertEqual(self.events(), 1)
        # the clean twin: the same write at the revision that is current lands
        second = self.issue(expected_revision=1, landed_commit="2" * 40)
        self.assertEqual(second.landed_commit, "2" * 40)
        self.assertEqual(self.store.revision(self.conn, TICKET), 2)

    def test_the_same_content_is_the_same_record_hash(self):
        first = self.issue(at=NOW)
        second = self.issue(expected_revision=1, at="2026-12-24T11:00:00")
        self.assertEqual(first.record_hash, second.record_hash)
        self.assertEqual(second.issued_at, "2026-12-24T11:00:00")

    def test_waivers_stand_where_a_verdict_would(self):
        record = self.issue(verdict_id=None, waiver_ids=("W-1",))
        self.assertIsNone(record.verdict_id)
        self.assertEqual(record.waiver_ids, ("W-1",))
        first = record.record_hash
        other = self.issue(expected_revision=1, verdict_id=None,
                           waiver_ids=("W-2",))
        self.assertNotEqual(first, other.record_hash)


class Items(Base):
    def test_an_amended_item_is_another_record(self):
        first = self.issue()
        second = self.issue(
            expected_revision=1,
            items=[("row-1", "row one, amended", "R-1", "observed"),
                   ("row-2", "row two", "R-2", "observed")])
        self.assertNotEqual(first.record_hash, second.record_hash)
        self.assertNotEqual(first.items[0]["text_hash"],
                            second.items[0]["text_hash"])
        self.assertEqual(first.items[1]["text_hash"],
                         second.items[1]["text_hash"])

    def test_crlf_and_lf_texts_are_one_hash(self):
        self.issue(items=[("row-1", "one\r\ntwo", "R-1", "seen")])
        record = self.issue(expected_revision=1,
                            items=[("row-1", "one\ntwo", "R-1", "seen")])
        self.assertEqual(record.items[0]["text_hash"],
                         closure_store.item_text_hash("one\ntwo"))

    def test_a_caller_hash_that_disagrees_is_refused(self):
        self.assertRefused(
            "record_incomplete", self.issue,
            items=[{"item": "row-1", "text": "one", "text_hash": "0" * 64}])
        self.assertEqual(self.events(), 0)

    def test_two_items_with_one_id_are_refused(self):
        self.assertRefused(
            "record_incomplete", self.issue,
            items=[("row-1", "one", "R-1", "seen"),
                   ("row-1", "two", "R-2", "seen")])

    def test_an_empty_acceptance_text_or_commit_is_refused(self):
        self.assertRefused("record_incomplete", self.issue,
                           items=[("row-1", "one")], landed_commit="")
        self.assertRefused("record_incomplete", self.issue,
                           acceptance_text="   ", landed_commit=LANDED)


class Incomplete(Base):
    def test_a_record_without_items_is_refused(self):
        self.assertRefused("record_incomplete", self.issue, items=[])
        self.assertEqual(self.events(), 0)

    def test_a_record_without_a_verdict_or_waiver_is_refused(self):
        exc = self.assertRefused("record_incomplete", self.issue,
                                 verdict_id=None, waiver_ids=())
        self.assertIn("AB-1", exc.detail)
        self.assertEqual(self.events(), 0)

    def test_a_record_without_landed_commit_is_refused(self):
        self.assertRefused("record_incomplete", self.issue, landed_commit=None)


class Clear(Base):
    def test_clearing_and_reissuing(self):
        self.issue()
        cleared = self.store.clear_record(self.conn, TICKET, "an item was "
                                          "amended", expected_revision=1, at=NOW)
        self.assertIsNone(cleared)
        none = self.store.read_record(self.conn, TICKET)
        self.assertTrue(none.ok)
        self.assertEqual(none.rows, ())
        self.assertEqual(none.counts, {"found": 2, "read": 2, "failed": 0})
        again = self.issue(expected_revision=2)
        self.assertTrue(again.current)

    def test_a_second_clear_is_refused(self):
        self.issue()
        self.store.clear_record(self.conn, TICKET, "amended", expected_revision=1)
        self.assertRefused("record_unissued", self.store.clear_record, self.conn,
                           TICKET, "amended again", expected_revision=2)

    def test_a_clear_of_a_ticket_without_a_record_is_refused(self):
        self.assertRefused("record_unissued", self.store.clear_record, self.conn,
                           "PROJ-9", "nothing to clear", expected_revision=0)

    def test_a_clear_on_a_moved_revision_writes_nothing(self):
        self.issue()
        self.assertRefused("record_stale", self.store.clear_record, self.conn,
                           TICKET, "amended", expected_revision=0)
        self.assertEqual(self.events(), 1)


class Counts(Base):
    def test_an_undecodable_record_event_is_failed_not_absent(self):
        self.issue()
        self.write_undecodable_event(closure_store.RECORD_ENTITY, TICKET, 2)
        exc = self.assertRefused("record_undecodable",
                                 self.store.current, self.conn, TICKET)
        self.assertEqual(exc.counts, {"found": 2, "read": 1, "failed": 1})
        self.assertIn("found 2, read 1, failed 1", str(exc))

    def test_a_ticket_with_no_record_reads_empty_and_legitimate(self):
        read = self.store.read_record(self.conn, TICKET)
        self.assertTrue(read.ok)
        self.assertEqual(read.rows, ())
        self.assertEqual(read.counts, {"found": 0, "read": 0, "failed": 0})

    def test_an_unknown_action_is_undecodable(self):
        self.conn.execute(
            "INSERT INTO events(id, seq, at, kind, entity_type, entity_id, "
            "revision_before, revision_after, payload) VALUES('x-1', "
            "(SELECT COALESCE(MAX(seq), 0) + 1 FROM events), ?, 'decision', ?, "
            "?, 0, 1, ?)",
            (NOW, closure_store.RECORD_ENTITY, TICKET,
             json.dumps({"ticket_key": TICKET, "action": "guessed"})))
        self.assertRefused("record_undecodable", self.store.current, self.conn,
                           TICKET)

    def test_an_undecodable_finding_is_failed_not_absent(self):
        self.store.record_finding(self.conn, "F-1", TICKET, "runner",
                                  "the check failed", owner_ticket="PROJ-2")
        self.write_undecodable_event(closure_store.FINDING_ENTITY, "F-1", 2)
        exc = self.assertRefused("record_undecodable", self.store.open_findings,
                                 self.conn, TICKET)
        self.assertEqual(exc.counts["failed"], 1)


class Findings(Base):
    def test_a_finding_is_opened_and_closed_with_a_reason(self):
        finding = self.store.record_finding(
            self.conn, "F-1", TICKET, "runner", "the suite is red",
            owner_ticket="PROJ-2", at=NOW)
        self.assertTrue(finding.open)
        self.assertEqual(finding.owner_ticket, "PROJ-2")
        self.assertEqual([one.finding_id for one in
                          self.store.open_findings(self.conn, TICKET)], ["F-1"])
        closed = self.store.close_finding(self.conn, "F-1", "lead",
                                         "not a defect", expected_revision=1)
        self.assertEqual(closed.state, "closed")
        self.assertEqual(closed.close_reason, "not a defect")
        self.assertEqual(self.store.open_findings(self.conn, TICKET), [])
        # a closed finding does not hold the ticket and is still listed
        everything = self.store.findings(self.conn, TICKET).require("findings")
        self.assertEqual([one.state for one in everything], ["closed"])

    def test_a_second_finding_id_is_refused(self):
        self.store.record_finding(self.conn, "F-1", TICKET, "runner", "red")
        self.assertRefused("finding_exists", self.store.record_finding,
                           self.conn, "F-1", TICKET, "runner", "red again")
        self.assertEqual(self.events(closure_store.FINDING_ENTITY, "F-1"), 1)

    def test_a_second_close_is_refused(self):
        self.store.record_finding(self.conn, "F-1", TICKET, "runner", "red")
        self.store.close_finding(self.conn, "F-1", "lead", "accepted",
                                 expected_revision=1)
        self.assertRefused("finding_closed", self.store.close_finding, self.conn,
                           "F-1", "lead", "accepted again", expected_revision=2)

    def test_a_close_without_a_reason_is_refused(self):
        self.store.record_finding(self.conn, "F-1", TICKET, "runner", "red")
        self.assertRefused("finding_reason_missing", self.store.close_finding,
                           self.conn, "F-1", "lead", "  ", expected_revision=1)

    def test_a_close_of_an_unknown_finding_is_refused(self):
        self.assertRefused("finding_unknown", self.store.close_finding, self.conn,
                           "F-9", "lead", "not a defect", expected_revision=0)

    def test_findings_of_one_ticket_only(self):
        self.store.record_finding(self.conn, "F-1", TICKET, "runner", "red")
        self.store.record_finding(self.conn, "F-2", "PROJ-2", "governor", "red")
        self.assertEqual([one.finding_id for one in
                          self.store.findings(self.conn, TICKET).rows], ["F-1"])
        self.assertEqual([one.finding_id for one in
                          self.store.findings(self.conn).rows], ["F-1", "F-2"])


class Cli(Base):
    def run_store(self, *args):
        from _support import run_module
        return run_module("closure_store.py", "--db", str(self.path), *args)

    def test_the_cli_reads_a_record(self):
        self.issue()
        done = self.run_store("--ticket", TICKET)
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        body = json.loads(done.stdout)
        self.assertTrue(body["ok"])
        self.assertEqual(body["record"]["landed_commit"], LANDED)
        self.assertEqual(body["counts"], {"found": 1, "read": 1, "failed": 0})

    def test_the_cli_reports_an_undecodable_record_with_its_counts(self):
        self.issue()
        self.write_undecodable_event(closure_store.RECORD_ENTITY, TICKET, 2)
        done = self.run_store("--ticket", TICKET)
        self.assertEqual(done.returncode, 1, done.stdout + done.stderr)
        body = json.loads(done.stdout)
        self.assertEqual(body["code"], "record_undecodable")
        self.assertEqual(body["counts"]["failed"], 1)

    def test_the_cli_refuses_a_store_that_is_not_a_database(self):
        broken = self.dir / "broken.db"
        broken.write_text("this is not a control.db", encoding="utf-8")
        from _support import run_module
        done = run_module("closure_store.py", "--db", str(broken),
                          "--ticket", TICKET)
        self.assertEqual(done.returncode, 2, done.stdout + done.stderr)
        self.assertFalse(json.loads(done.stdout)["ok"])

    def test_the_cli_lists_findings(self):
        self.store.record_finding(self.conn, "F-1", TICKET, "runner", "red")
        done = self.run_store("--ticket", TICKET, "--findings")
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        body = json.loads(done.stdout)
        self.assertEqual([one["finding_id"] for one in body["findings"]], ["F-1"])


class Ordinary(Base):
    """The whole normal way, with the real store: issue, read, clear, re-issue."""

    def test_the_normal_way(self):
        issued = self.issue()
        self.assertEqual(self.store.revision(self.conn, TICKET), 1)
        reading = self.store.read_record(self.conn, TICKET)
        self.assertEqual(reading.rows[0].record_hash, issued.record_hash)
        self.store.clear_record(self.conn, TICKET, "the owner amended row one",
                                expected_revision=1)
        self.assertIsNone(self.store.current(self.conn, TICKET))
        again = self.issue(
            expected_revision=2,
            items=[("row-1", "row one, amended", "R-1", "observed"),
                   ("row-2", "row two", "R-2", "observed")])
        self.assertNotEqual(again.record_hash, issued.record_hash)
        self.assertEqual(self.store.revision(self.conn, TICKET), 3)
        self.assertEqual(self.store.read_record(self.conn, TICKET).counts,
                         {"found": 3, "read": 3, "failed": 0})


if __name__ == "__main__":
    unittest.main()
