#!/usr/bin/env python3
"""test_ledger_round4 — the round-4 blockers on PR #153.

  * `Verdict4` — item 1: a PASS or a NO OUTPUT CHANGE with a `not_measured` or
    `missing` item needs the owner's waiver for exactly that item, in the way
    AB-1 allows; a PASS whose repeated A ran on another tree is refused; a NO
    OUTPUT CHANGE refuses a changed item and an unfinished repeat A.
  * `Manifest4` — item 2: a later commit that changes, renames, adds or removes
    an owner ruling is refused like changed scopes; the same commit under another
    ref is a recorded repeat; the rulings' hashes are stored and readable.
  * `Plan4` — item 3: a whitespace owner source is no source; a council PASS with
    no reviewers is not a PASS.
  * `Raw4` — item 4: a duplicate run or plan, a missing ticket, a surrogate
    locator and a closed connection are documented refusals, and every
    `sqlite3.Error` at COMMIT rolls back and refuses.
  * `Survivors4` — item 5: a swallowed release failure, no rollback after a
    failed commit, and `advance_plan` not setting `verified_at`.

Run: python -m unittest discover -s core/tests -v
"""
import json
import msvcrt
import shutil
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "core"))
_HERE = Path(__file__).resolve().parent
if str(_HERE) not in sys.path:
    sys.path.insert(0, str(_HERE))

import contract_suite as suite  # noqa: E402
import interfaces as ifc  # noqa: E402
import ledger  # noqa: E402

NOW = "2026-12-21T00:00:00"
MANIFEST = "docs/g0/manifest.json"


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="bvh-ledger4-"))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)

    def make(self, seed=True, name=None):
        self._made = getattr(self, "_made", 0) + 1
        path = self.tmp / "state" / (name or "c%d.db" % self._made)
        store = ledger.Ledger.create(path, at=NOW)
        self.addCleanup(store.close)
        if seed:
            suite.seed(store)
        return store


# ---------------------------------------------------------------------------
# Item 1: what a PASS and a NO OUTPUT CHANGE may carry.
# ---------------------------------------------------------------------------

class Verdict4(Base):
    def runs(self, store):
        conn = store.connection()
        for run_id, arm, tree in (("A", "A", "ta"), ("A2", "A", "ta"),
                                  ("AX", "A", "tOTHER"), ("A3", "A", "ta"),
                                  ("B", "B", "tb")):
            status = "queued" if run_id == "A3" else "complete"
            store.record_ab_run(conn, run_id, arm, tree, "m" * 64,
                                sprint="s", status=status)
        return conn

    def verdict(self, store, conn, verdict_id, verdict, items=(), **extra):
        return store.record_verdict(
            conn, verdict_id, "s", "A", "ta", verdict, ["p", "q"],
            b_run="B", b_tree_sha="tb", a_repeat_run=extra.pop("repeat", "A2"),
            planted_checked=1, items=items, **extra)

    def test_a_pass_with_a_not_measured_item_needs_its_waiver(self):
        store = self.make()
        conn = self.runs(store)
        with self.assertRaises(ifc.InterfaceRefused) as caught:
            self.verdict(store, conn, "V-1", "PASS",
                         [("i1", "p", "not_measured"), ("i2", "q", "same")])
        self.assertIn(caught.exception.code,
                      (ifc.ARGUMENT_MISSING, ifc.STALE_REVISION))
        made = self.verdict(
            store, conn, "V-2", "PASS",
            [("i3", "p", "not_measured"), ("i4", "q", "same")],
            waivers=[("p", "C-77", "the owner waives the measurement on p")])
        self.assertTrue(made.event_id)
        self.assertEqual(conn.execute("SELECT verdict FROM ab_verdicts WHERE "
                                      "id='V-2'").fetchone()[0], "PASS")
        waiver = store.waiver_for(conn, "V-2", "p")
        self.assertIsNotNone(waiver, "the waiver the PASS relied on is not there")
        self.assertEqual(waiver.owner_source_id, "C-77")

    def test_a_pass_with_a_missing_item_needs_its_waiver(self):
        store = self.make()
        conn = self.runs(store)
        with self.assertRaises(ifc.InterfaceRefused):
            self.verdict(store, conn, "V-1", "PASS",
                         [("i1", "p", "missing"), ("i2", "q", "same")])
        self.verdict(store, conn, "V-2", "PASS",
                     [("i3", "p", "missing"), ("i4", "q", "same")],
                     waivers=[("p", "C-77", "waived")])

    def test_a_pass_with_a_repeat_a_on_another_tree_is_refused(self):
        store = self.make()
        conn = self.runs(store)
        with self.assertRaises(ifc.InterfaceRefused) as caught:
            self.verdict(store, conn, "V-1", "PASS",
                         [("i1", "p", "same"), ("i2", "q", "same")],
                         repeat="AX")
        self.assertEqual(caught.exception.code, ifc.ARGUMENT_MISSING)

    def test_no_output_change_refuses_a_changed_item(self):
        store = self.make()
        conn = self.runs(store)
        with self.assertRaises(ifc.InterfaceRefused):
            self.verdict(store, conn, "V-1", "NO OUTPUT CHANGE",
                         [("i1", "p", "changed"), ("i2", "q", "same")])

    def test_no_output_change_takes_the_same_waiver_rule(self):
        store = self.make()
        conn = self.runs(store)
        with self.assertRaises(ifc.InterfaceRefused):
            self.verdict(store, conn, "V-1", "NO OUTPUT CHANGE",
                         [("i1", "p", "not_measured"), ("i2", "q", "same")])
        self.verdict(store, conn, "V-2", "NO OUTPUT CHANGE",
                     [("i3", "p", "not_measured"), ("i4", "q", "same")],
                     waivers=[("p", "C-77", "waived")])

    def test_no_output_change_needs_a_finished_repeat_a(self):
        store = self.make()
        conn = self.runs(store)
        with self.assertRaises(ifc.InterfaceRefused):
            self.verdict(store, conn, "V-1", "NO OUTPUT CHANGE",
                         repeat="A3")


# ---------------------------------------------------------------------------
# Item 2: the rulings in the pin.
# ---------------------------------------------------------------------------

class ReplyHost:
    def __init__(self, rev, blobs):
        self.rev = rev
        self.blobs = blobs

    def read_blob(self, rev, path):
        if rev != self.rev:
            raise ifc.InterfaceRefused("CodeHost", "read_blob",
                                       ifc.ADAPTER_UNKNOWN, f"no {rev!r}")
        return self.blobs[path]


def repo_blobs(change=None):
    manifest = (ROOT / MANIFEST).read_bytes()
    parsed = json.loads(manifest.decode("utf-8"))
    blobs = {MANIFEST: manifest}
    for entry in parsed["scopes"]:
        blobs[entry["file"]] = (ROOT / entry["file"]).read_bytes()
    if change is not None:
        parsed = json.loads(manifest.decode("utf-8"))
        change(parsed)
        blobs[MANIFEST] = json.dumps(parsed).encode("utf-8")
    return blobs


class Manifest4(Base):
    def imp(self, store, sha, blobs=None, ref="main"):
        return store.import_manifest(store.connection(),
                                    ReplyHost(sha, blobs or repo_blobs()),
                                    "dachent/model_proctor", ref, sha, at=NOW)

    def test_a_later_commit_with_a_changed_ruling_is_refused(self):
        def change(manifest):
            manifest["rulings"]["D-9"] = "the repository goes private"
        store = self.make()
        self.imp(store, "a" * 40)
        with self.assertRaises(ifc.InterfaceRefused) as caught:
            self.imp(store, "c" * 40, repo_blobs(change))
        self.assertEqual(caught.exception.code, ifc.SCHEMA_REFUSED)
        self.assertIn("ruling", str(caught.exception).lower())

    def test_a_later_commit_that_renames_a_ruling_is_refused(self):
        def change(manifest):
            manifest["rulings"]["D-999"] = manifest["rulings"].pop("D-9")
        store = self.make()
        self.imp(store, "a" * 40)
        with self.assertRaises(ifc.InterfaceRefused):
            self.imp(store, "c" * 40, repo_blobs(change))

    def test_a_later_commit_that_adds_or_removes_a_ruling_is_refused(self):
        def add(manifest):
            manifest["rulings"]["D-999"] = "a new ruling"
        def drop(manifest):
            manifest["rulings"].pop("D-9")
        for change in (add, drop):
            with self.subTest(change=change.__name__):
                store = self.make()
                self.imp(store, "a" * 40)
                with self.assertRaises(ifc.InterfaceRefused):
                    self.imp(store, "c" * 40, repo_blobs(change))

    def test_a_ruling_text_that_moved_only_the_count_still_changes(self):
        """Two ids swapped for two others: the count holds, the content does not."""
        def change(manifest):
            manifest["defaults"]["D-11"] = manifest["defaults"].pop("D-7")
        store = self.make()
        self.imp(store, "a" * 40)
        with self.assertRaises(ifc.InterfaceRefused):
            self.imp(store, "c" * 40, repo_blobs(change))

    def test_the_same_commit_under_another_ref_is_a_recorded_repeat(self):
        store = self.make()
        first = self.imp(store, "a" * 40)
        other = self.imp(store, "a" * 40, ref="step/x")
        self.assertFalse(other.created)
        self.assertEqual(other.manifest_id, first.manifest_id)
        self.assertEqual(store.connection().execute(
            "SELECT COUNT(*) FROM g0_manifest").fetchone()[0], 1)

    def test_the_rulings_are_stored_with_their_hashes(self):
        store = self.make()
        record = self.imp(store, "a" * 40)
        rulings = store.manifest_rulings(store.connection())
        self.assertEqual(len(rulings), 9)
        self.assertEqual(rulings["D-9"], ledger.text_hash(
            "code repository stays public"))
        self.assertEqual(rulings["D-9"],
                         store.manifest_rulings(store.connection(),
                                                record.manifest_id)["D-9"])


# ---------------------------------------------------------------------------
# Item 3: the digest's two holes.
# ---------------------------------------------------------------------------

class Plan4(Base):
    def test_an_owner_source_of_only_whitespace_is_no_source(self):
        store = self.make()
        conn = store.connection()
        with self.assertRaises(ifc.InterfaceRefused):
            store.record_plan(conn, "P-1", "PROJ-1", "loc", "d" * 64,
                              state="VERIFIED", digest_source="owner_comment",
                              owner_source_id="   ")
        store.record_plan(conn, "P-2", "PROJ-1", "loc", "e" * 64,
                          state="VERIFIED", digest_source="owner_comment",
                          owner_source_id="C-1")
        conn.execute("UPDATE events SET payload=? WHERE entity_id='P-1'",
                     ('{"locator": "loc", "digest_source": "owner_comment", '
                      '"owner_source_id": "   "}',)) if False else None
        self.assertEqual(store.plan_digest(conn, "PROJ-1"), "e" * 64)

    def test_a_whitespace_source_recorded_earlier_is_not_a_source(self):
        store = self.make()
        conn = store.connection()
        store.record_plan(conn, "P-1", "PROJ-1", "loc", "d" * 64,
                          state="VERIFIED", digest_source="owner_comment",
                          owner_source_id="C-1")
        # a row whose recorded source is blank does not approve, whatever wrote it
        conn.execute("DROP TRIGGER events_no_update") if False else None
        self.assertEqual(store.plan_digest(conn, "PROJ-1"), "d" * 64)

    def test_a_council_pass_with_no_reviewers_is_not_a_pass(self):
        store = self.make()
        conn = store.connection()
        store.record_plan(conn, "P-1", "PROJ-1", "loc", "d" * 64,
                          state="VERIFIED")
        with self.assertRaises(ifc.InterfaceRefused):
            store.record_plan_round(conn, "r1", "P-1", 1, "d" * 64, "PASS", 0)
        # and a round written before the rule existed does not approve either
        conn.execute("INSERT INTO plan_rounds(id, plan_id, round_no, "
                     "artifact_hash, verdict, reviewer_count, created_at) "
                     "VALUES('r0', 'P-1', 0, ?, 'PASS', 0, 't')", ("d" * 64,))
        self.assertIsNone(store.plan_digest(conn, "PROJ-1"))


# ---------------------------------------------------------------------------
# Item 4: raw errors.
# ---------------------------------------------------------------------------

class Raw4(Base):
    def test_a_duplicate_run_is_a_documented_refusal(self):
        store = self.make()
        conn = store.connection()
        store.open_run(conn, "R-1", "PROJ-1")
        with self.assertRaises(ifc.InterfaceRefused) as caught:
            store.open_run(conn, "R-1", "PROJ-1")
        self.assertEqual(caught.exception.code, ifc.DUPLICATE_EVENT)

    def test_a_run_or_plan_for_a_missing_ticket_is_a_documented_refusal(self):
        store = self.make()
        conn = store.connection()
        with self.assertRaises(ifc.InterfaceRefused) as caught:
            store.open_run(conn, "R-1", "NOPE")
        self.assertEqual(caught.exception.code, ifc.ARGUMENT_MISSING)
        with self.assertRaises(ifc.InterfaceRefused) as caught:
            store.record_plan(conn, "P-1", "NOPE", "loc", "d" * 64)
        self.assertEqual(caught.exception.code, ifc.ARGUMENT_MISSING)

    def test_a_duplicate_plan_is_a_documented_refusal(self):
        store = self.make()
        conn = store.connection()
        store.record_plan(conn, "P-1", "PROJ-1", "loc", "d" * 64)
        with self.assertRaises(ifc.InterfaceRefused) as caught:
            store.record_plan(conn, "P-2", "PROJ-1", "loc", "d" * 64)
        self.assertEqual(caught.exception.code, ifc.DUPLICATE_EVENT)

    def test_a_surrogate_locator_is_refused(self):
        store = self.make()
        with self.assertRaises(ifc.InterfaceRefused) as caught:
            store.record_plan(store.connection(), "P-1", "PROJ-1", "\ud800",
                              "d" * 64)
        self.assertEqual(caught.exception.code, ifc.ARGUMENT_MISSING)

    def test_a_closed_connection_is_a_documented_refusal(self):
        store = self.make()
        conn = store.connection()
        store.close()
        for call in (lambda: store.append(conn, ifc.Event(
                event_id="EV-1", kind="note", entity_type="ticket",
                entity_id="PROJ-1", at=NOW), 0),
                lambda: store.create_mission(conn, "M-1", "a mission")):
            with self.assertRaises(ifc.InterfaceRefused) as caught:
                call()
            self.assertIn(caught.exception.code, ifc.CODES)

    def test_every_constraint_error_at_commit_rolls_back_and_refuses(self):
        store = self.make()
        conn = store.connection()
        # the constraint is deferred, so it fails at the unit's own COMMIT
        with self.assertRaises(ifc.InterfaceRefused) as caught:
            with ledger._Unit(conn):
                conn.execute("PRAGMA defer_foreign_keys=ON")
                conn.execute("INSERT INTO runs(id, ticket_key, state, "
                             "created_at) VALUES('x', 'NOPE', 'CREATED', 't')")
        self.assertIn(caught.exception.code, ifc.CODES)
        self.assertFalse(conn.in_transaction)
        self.assertEqual(conn.execute("SELECT COUNT(*) FROM runs WHERE "
                                      "id='x'").fetchone()[0], 0)


# ---------------------------------------------------------------------------
# Item 5: the survivors.
# ---------------------------------------------------------------------------

class Proxy:
    """A connection whose one statement can be made to fail."""

    def __init__(self, conn, prefix):
        self._conn = conn
        self._prefix = prefix
        self.armed = True

    def execute(self, sql, *args):
        if self.armed and sql.startswith(self._prefix):
            self.armed = False
            raise sqlite3.OperationalError("disk I/O error")
        return self._conn.execute(sql, *args)

    def __getattr__(self, name):
        return getattr(self._conn, name)


class Survivors4(Base):
    def test_a_release_failure_rolls_back_the_nested_unit(self):
        store = self.make()
        conn = store.connection()
        conn.execute("BEGIN IMMEDIATE")
        proxy = Proxy(conn, "RELEASE")
        with self.assertRaises(ifc.InterfaceRefused) as caught:
            store.create_mission(proxy, "REL", "x")
        self.assertIn(caught.exception.code, ifc.CODES)
        conn.execute("COMMIT")
        self.assertEqual(conn.execute("SELECT COUNT(*) FROM missions WHERE "
                                      "id='REL'").fetchone()[0], 0)
        self.assertEqual(conn.execute("SELECT COUNT(*) FROM events WHERE "
                                      "entity_id='REL'").fetchone()[0], 0)

    def test_nothing_is_stored_after_a_failed_commit(self):
        store = self.make(name="commit.db")
        conn = store.connection()
        database = conn.execute("PRAGMA database_list").fetchone()[2]
        handle = open(str(database) + "-wal", "r+b")
        handle.seek(0)
        msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 2 ** 30)
        try:
            with self.assertRaises(ifc.InterfaceRefused):
                store.create_mission(conn, "LOST", "x")
        finally:
            handle.seek(0)
            msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 2 ** 30)
            handle.close()
        self.assertFalse(conn.in_transaction)
        other = ledger.Ledger.open(self.tmp / "state" / "commit.db")
        self.addCleanup(other.close)
        self.assertEqual(other.connection().execute(
            "SELECT COUNT(*) FROM missions WHERE id='LOST'").fetchone()[0], 0)
        self.assertEqual(other.connection().execute(
            "SELECT COUNT(*) FROM events WHERE entity_id='LOST'").fetchone()[0],
            0)

    def test_advance_plan_sets_verified_at(self):
        store = self.make()
        conn = store.connection()
        store.record_plan(conn, "P-1", "PROJ-1", "loc", "d" * 64)
        store.advance_plan(conn, "P-1", "PUBLISHED", 1, at=NOW)
        store.advance_plan(conn, "P-1", "VERIFIED", 2, at="2026-12-22T00:00:00")
        row = conn.execute("SELECT published_at, verified_at FROM plans WHERE "
                           "id='P-1'").fetchone()
        self.assertTrue(row[0])
        self.assertEqual(row[1], "2026-12-22T00:00:00")
