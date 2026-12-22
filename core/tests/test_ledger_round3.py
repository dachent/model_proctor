#!/usr/bin/env python3
"""test_ledger_round3 — blockers R1, R3, R4 and the should-fix list, round 3.

Each class names one finding from the round-3 review of PR #153 (`d243e41`) and
the rule that closes it. Everything here was written and run against `d243e41`
first; the red reasons are in the pull request.

  * `Commit`    — R1: a failed COMMIT is a refusal, never a success, for every
                  writer;
  * `Manifest3` — R3: the first import pins repo, sha and content; a later
                  revision with other content cannot replace it;
  * `Plan3`     — R4: PLN-2's cases as a table — the council round must be PASS
                  for exactly this artifact hash, the latest round decides, and
                  an owner-authored plan needs its recorded owner source;
  * `Busy`      — should-fix: a busy store is not "stale, retry"; the detail
                  says what does (begin again; not writable), and the row
                  writers map raw store errors as `append` does;
  * `Ab3`       — should-fix: running -> incomplete is legal; NO OUTPUT CHANGE
                  after a FAIL on the same trees, and a PASS whose repeat A has
                  not finished, are refused;
  * `Writing`   — what P03 and P07 need: append before the row, and how a grant
                  becomes active;
  * `Text`      — a lone surrogate is a refusal;
  * `Plans3`    — a plan recorded VERIFIED carries its published_at;
  * `Chain3`    — the prev_hash link is checked, not only the hash;
  * `Contention`— three processes writing rows never see a raw store error (the
                  L6 mutant);
  * `Cas3`      — a duplicate id at the same revision is `duplicate_event` (L2).

Run: python -m unittest discover -s core/tests -v
"""
import json
import msvcrt
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "core"))
_HERE = Path(__file__).resolve().parent
if str(_HERE) not in sys.path:
    sys.path.insert(0, _HERE)

import contract_suite as suite  # noqa: E402
import interfaces as ifc  # noqa: E402
import ledger  # noqa: E402
import state_schema as schema  # noqa: E402

NOW = "2026-12-21T00:00:00"
MANIFEST = "docs/g0/manifest.json"


def _event(event_id="EV-1", **overrides):
    values = {"event_id": event_id, "kind": "note", "entity_type": "ticket",
              "entity_id": "PROJ-1", "at": NOW}
    values.update(overrides)
    return ifc.Event(**values)


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="bvh-ledger3-"))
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
# R1: a failed commit is a refusal, for every writer.
# ---------------------------------------------------------------------------

def writers(store):
    """Each writer with the prerequisites it needs, all inside one store."""
    conn = store.connection()
    return {
        "ticket": lambda: store.create_ticket(conn, "W-1", "a ticket"),
        "mission": lambda: store.create_mission(conn, "W-2", "a mission"),
        "run": lambda: store.open_run(conn, "W-3", "PROJ-1"),
        "attempt": lambda: (store.open_run(conn, "W-4", "PROJ-1"),
                            store.record_attempt(conn, "W-5", "W-4", 1, "OPEN"))[1],
        "plan": lambda: store.record_plan(conn, "W-6", "PROJ-1", "l", "d" * 64),
        "round": lambda: (store.record_plan(conn, "W-7", "PROJ-1", "l", "e" * 64),
                          store.record_plan_round(conn, "W-8", "W-7", 1,
                                                  "e" * 64, "PASS", 2))[1],
        "ab run": lambda: store.record_ab_run(conn, "W-9", "A", "t", "m" * 64),
        "verdict": lambda: (store.record_ab_run(conn, "W-A", "A", "t", "m" * 64,
                                               status="complete"),
                            store.record_ab_run(conn, "W-B", "B", "t2", "m" * 64,
                                                status="complete"),
                            store.record_verdict(conn, "W-C", "s", "W-A", "t",
                                                 "INCOMPLETE", ["p"],
                                                 b_run="W-B", b_tree_sha="t2"))[2],
        "waiver": lambda: (store.record_ab_run(conn, "W-D", "A", "t", "m" * 64,
                                              status="complete"),
                           store.record_ab_run(conn, "W-E", "B", "t2", "m" * 64,
                                               status="complete"),
                           store.record_verdict(conn, "W-F", "s", "W-D", "t",
                                                "INCOMPLETE", ["p"],
                                                b_run="W-E", b_tree_sha="t2",
                                                items=[("W-G", "p", "changed")]),
                           store.waiver(conn, "W-H", "W-F", "p", "C-1",
                                        "text"))[3],
    }


class Commit(Base):
    """R1: the writer reports success only after COMMIT returned."""

    def lock_wal(self, store):
        """Hold a Windows lock over the WAL region, so COMMIT cannot write."""
        database = store.connection().execute(
            "PRAGMA database_list").fetchone()[2]
        handle = open(str(database) + "-wal", "r+b")
        handle.seek(0)
        msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 2 ** 30)

        state = {"open": True}

        def unlock():
            if not state["open"]:
                return
            state["open"] = False
            try:
                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 2 ** 30)
            finally:
                handle.close()

        self.addCleanup(unlock)
        return unlock

    def test_a_failed_commit_is_a_refusal_not_a_success(self):
        for name in writers_probe():
            with self.subTest(writer=name):
                file_name = "commit-%s.db" % name.replace(" ", "-")
                store = self.make(name=file_name)
                writer = writers(store)[name]
                unlock = self.lock_wal(store)
                try:
                    with self.assertRaises(ifc.InterfaceRefused) as caught:
                        writer()
                finally:
                    unlock()
                self.assertIn(caught.exception.code,
                              (ifc.LOCK_HELD, ifc.SCHEMA_REFUSED),
                              "a failed commit is a lock or a store refusal")
                self.assertFalse(store.connection().in_transaction,
                                 f"{name} left the connection in a transaction")
                other = ledger.Ledger.open(self.tmp / "state" / file_name)
                self.addCleanup(other.close)
                self.assertEqual(other.connection().execute(
                    "SELECT COUNT(*) FROM events WHERE id LIKE ?",
                    (name_title(name) + "%",)).fetchone()[0], 0,
                    f"{name} reported success and its event was lost")


def writers_probe():
    return ("ticket", "mission", "run", "attempt", "plan", "round", "ab run",
            "verdict", "waiver")


def name_title(name):
    return {"ticket": "ticket:W-1", "mission": "mission:W-2",
            "run": "run:W-3", "attempt": "attempt:W-5", "plan": "plan:W-6",
            "round": "plan_round:W-8", "ab run": "ab_run:W-9",
            "verdict": "ab_verdict:W-C", "waiver": "waiver:W-H"}[name]


# ---------------------------------------------------------------------------
# R3: the first import pins, and a later revision cannot replace it.
# ---------------------------------------------------------------------------

class ReplyHost:
    def __init__(self, rev, blobs):
        self.rev = rev
        self.blobs = blobs
        self.reads = []

    def read_blob(self, rev, path):
        if rev != self.rev:
            raise ifc.InterfaceRefused("CodeHost", "read_blob",
                                       ifc.ADAPTER_UNKNOWN,
                                       f"no revision {rev!r} recorded")
        if path not in self.blobs:
            raise ifc.InterfaceRefused("CodeHost", "read_blob",
                                       ifc.KEY_LOOKUP_MISSING,
                                       f"no blob {path!r}")
        self.reads.append(path)
        return self.blobs[path]


def repo_blobs(scope=None):
    manifest = (ROOT / MANIFEST).read_bytes()
    parsed = json.loads(manifest.decode("utf-8"))
    blobs = {MANIFEST: manifest}
    for entry in parsed["scopes"]:
        blobs[entry["file"]] = (ROOT / entry["file"]).read_bytes()
    if scope is not None:
        blobs = scope(blobs)
    return blobs


def other_content():
    blobs = repo_blobs()
    manifest = json.loads(blobs[MANIFEST].decode("utf-8"))
    entry = [item for item in manifest["scopes"] if item["id"] == "S2"][0]
    blobs[entry["file"]] = b"# a changed scope\n"
    entry["sha256"] = ledger.text_hash(b"# a changed scope\n")
    blobs[MANIFEST] = json.dumps(manifest).encode("utf-8")
    return blobs


class Manifest3(Base):
    def import_from(self, store, sha, blobs, repo="dachent/model_proctor"):
        return store.import_manifest(store.connection(), ReplyHost(sha, blobs),
                                    repo, "main", sha, at=NOW)

    def test_a_later_revision_with_other_content_is_refused(self):
        store = self.make()
        first = self.import_from(store, "a" * 40, repo_blobs())
        approved = store.manifest_scopes(store.connection())["S2"]
        with self.assertRaises(ifc.InterfaceRefused) as caught:
            self.import_from(store, "c" * 40, other_content())
        self.assertIn("pin", str(caught.exception).lower())
        self.assertEqual(store.manifest_scopes(store.connection())["S2"],
                         approved, "the approved scope was replaced")
        self.assertEqual(store.manifest_scopes(store.connection(),
                                               first.manifest_id)["S2"],
                         approved)

    def test_another_repo_with_the_same_content_is_refused(self):
        store = self.make()
        self.import_from(store, "a" * 40, repo_blobs())
        with self.assertRaises(ifc.InterfaceRefused):
            self.import_from(store, "d" * 40, repo_blobs(), repo="evil/fork")

    def test_another_sha_with_identical_content_is_recorded_but_not_pinned(self):
        store = self.make()
        first = self.import_from(store, "a" * 40, repo_blobs())
        again = self.import_from(store, "A" * 40, repo_blobs())
        self.assertTrue(again.created)
        self.assertEqual(store.connection().execute(
            "SELECT COUNT(*) FROM g0_manifest").fetchone()[0], 2)
        self.assertEqual(len(store.manifest_scopes(store.connection())), 12,
                         "the default reader names the pinned scopes")
        self.assertEqual(store.manifest_scopes(store.connection()),
                         store.manifest_scopes(store.connection(),
                                               first.manifest_id))

    def test_the_default_reader_returns_the_pinned_import(self):
        store = self.make()
        first = self.import_from(store, "a" * 40, repo_blobs())
        self.import_from(store, "A" * 40, repo_blobs())
        self.assertEqual(store.manifest_scopes(store.connection()),
                         store.manifest_scopes(store.connection(),
                                               first.manifest_id))


# ---------------------------------------------------------------------------
# R4: PLN-2's cases, one row each.
# ---------------------------------------------------------------------------

class Plan3(Base):
    """design/HARNESS_V3_PLAN.md:189 (PLN-2) as a table of cases."""

    def plan(self, store, plan_id, digest, state="VERIFIED",
             source="read_back", owner=None):
        conn = store.connection()
        store.record_plan(conn, plan_id, "PROJ-1", "loc", digest, state=state,
                          digest_source=source, owner_source_id=owner)
        return conn

    def round(self, store, plan_id, number, digest, verdict):
        store.record_plan_round(store.connection(), "r-%s-%d" % (plan_id, number),
                                plan_id, number, digest, verdict, 2)

    def test_an_owner_authored_plan_needs_no_council_but_its_source(self):
        store = self.make()
        conn = self.plan(store, "P-OWNER", "d1" * 32, source="owner_comment",
                         owner="C-77")
        self.assertEqual(store.plan_digest(conn, "PROJ-1"), "d1" * 32)
        with self.assertRaises(ifc.InterfaceRefused) as caught:
            self.plan(store, "P-NOSRC", "d2" * 32, source="owner_comment")
        self.assertEqual(caught.exception.code, ifc.ARGUMENT_MISSING)

    def test_a_harness_plan_needs_a_council_pass_for_this_artifact(self):
        store = self.make()
        conn = self.plan(store, "P-1", "d1" * 32)
        self.assertIsNone(store.plan_digest(conn, "PROJ-1"),
                          "a verified plan with no round is not approved")
        self.round(store, "P-1", 1, "e" * 64, "PASS")
        self.assertIsNone(store.plan_digest(conn, "PROJ-1"),
                          "a PASS for another artifact approved this one")
        self.round(store, "P-1", 2, "d1" * 32, "PASS")
        self.assertEqual(store.plan_digest(conn, "PROJ-1"), "d1" * 32)

    def test_the_latest_round_for_the_artifact_decides(self):
        store = self.make()
        conn = self.plan(store, "P-1", "d1" * 32)
        self.round(store, "P-1", 1, "d1" * 32, "PASS")
        self.assertEqual(store.plan_digest(conn, "PROJ-1"), "d1" * 32)
        self.round(store, "P-1", 2, "d1" * 32, "FAIL")
        self.assertIsNone(store.plan_digest(conn, "PROJ-1"),
                          "a later FAIL did not withdraw the approval")
        self.round(store, "P-1", 3, "d1" * 32, "PASS")
        self.assertEqual(store.plan_digest(conn, "PROJ-1"), "d1" * 32,
                         "the latest round must decide both ways")

    def test_a_newer_draft_beside_an_approved_plan(self):
        store = self.make()
        conn = self.plan(store, "P-1", "d1" * 32)
        self.round(store, "P-1", 1, "d1" * 32, "PASS")
        self.plan(store, "P-2", "d2" * 32, state="DRAFT")
        self.assertEqual(store.plan_digest(conn, "PROJ-1"), "d1" * 32)
        store.advance_plan(conn, "P-2", "PUBLISHED", 1)
        self.assertEqual(store.plan_digest(conn, "PROJ-1"), "d1" * 32,
                         "a published plan that never passed replaced it")
        store.advance_plan(conn, "P-2", "VERIFIED", 2)
        self.assertIsNone(store.plan_digest(conn, "PROJ-1"),
                          "a newer unapproved VERIFIED plan is not approved "
                          "either, and the older one is not current")

    def test_a_plan_reopened_to_draft_is_not_approved(self):
        store = self.make()
        conn = self.plan(store, "P-1", "d1" * 32)
        self.round(store, "P-1", 1, "d1" * 32, "PASS")
        store.advance_plan(conn, "P-1", "DRAFT", 3)
        self.assertIsNone(store.plan_digest(conn, "PROJ-1"))


# ---------------------------------------------------------------------------
# Should-fix: a busy store, and raw errors from the row writers.
# ---------------------------------------------------------------------------

class Busy(Base):
    def test_a_stale_deferred_transaction_says_begin_again(self):
        store = self.make()
        other = ledger.Ledger.open(self.tmp / "state" / "c1.db")
        self.addCleanup(other.close)
        conn = store.connection()
        conn.execute("BEGIN")
        conn.execute("SELECT * FROM missions").fetchall()
        other.append(other.connection(), _event("OTHER", kind="note"), 0)
        with self.assertRaises(ifc.InterfaceRefused) as caught:
            store.append(conn, _event("MINE", kind="note"), 0)
        self.assertEqual(caught.exception.code, ifc.LOCK_HELD)
        detail = str(caught.exception).lower()
        self.assertTrue("begin" in detail and "again" in detail,
                        f"the detail does not say what helps: {detail}")
        conn.execute("ROLLBACK")

    def test_a_readonly_store_says_it_is_not_writable(self):
        store = self.make()
        conn = store.connection()
        conn.execute("PRAGMA query_only=ON")
        with self.assertRaises(ifc.InterfaceRefused) as caught:
            store.append(conn, _event("EV-1"), 0)
        self.assertIn(caught.exception.code, (ifc.LOCK_HELD,
                                              ifc.SCHEMA_REFUSED))
        detail = str(caught.exception).lower()
        self.assertIn("not writable", detail)
        conn.execute("PRAGMA query_only=OFF")

    def test_a_row_writer_maps_a_raw_store_error(self):
        store = self.make()
        other = ledger.Ledger.open(self.tmp / "state" / "c1.db")
        self.addCleanup(other.close)
        conn = store.connection()
        conn.execute("BEGIN")
        conn.execute("SELECT * FROM missions").fetchall()
        other.append(other.connection(), _event("OTHER", kind="note"), 0)
        with self.assertRaises(ifc.InterfaceRefused):
            store.create_mission(conn, "M-1", "a mission")
        self.assertTrue(conn.in_transaction,
                        "the caller's transaction was closed by the writer")
        conn.execute("ROLLBACK")


# ---------------------------------------------------------------------------
# Should-fix: the A/B rules.
# ---------------------------------------------------------------------------

class Ab3(Base):
    def runs(self, store, repeat_status="complete"):
        conn = store.connection()
        store.record_ab_run(conn, "A-1", "A", "t", "m" * 64, status="complete")
        store.record_ab_run(conn, "A-2", "A", "t", "m" * 64,
                            status=repeat_status)
        store.record_ab_run(conn, "B-1", "B", "t2", "m" * 64, status="complete")
        return conn

    def test_running_to_incomplete_is_legal(self):
        store = self.make()
        conn = store.connection()
        store.record_ab_run(conn, "A-1", "A", "t", "m" * 64)
        store.advance_ab_run(conn, "A-1", "running", 1)
        store.advance_ab_run(conn, "A-1", "incomplete", 2)
        self.assertEqual(conn.execute("SELECT status FROM ab_runs WHERE "
                                      "id='A-1'").fetchone()[0], "incomplete")

    def test_no_output_change_after_a_fail_on_the_same_trees(self):
        store = self.make()
        conn = self.runs(store)
        store.record_verdict(conn, "V-1", "s", "A-1", "t", "FAIL", ["p"],
                             b_run="B-1", b_tree_sha="t2")
        with self.assertRaises(ifc.InterfaceRefused) as caught:
            store.record_verdict(conn, "V-2", "s", "A-1", "t",
                                 "NO OUTPUT CHANGE", ["p"], b_run="B-1",
                                 b_tree_sha="t2", planted_checked=1,
                                 a_repeat_run="A-2", items=[("i", "p", "same")])
        self.assertEqual(caught.exception.code, ifc.STALE_REVISION)

    def test_a_pass_needs_a_finished_repeat_a(self):
        store = self.make()
        conn = self.runs(store, repeat_status="queued")
        with self.assertRaises(ifc.InterfaceRefused) as caught:
            store.record_verdict(conn, "V-1", "s", "A-1", "t", "PASS", ["p"],
                                 b_run="B-1", b_tree_sha="t2",
                                 a_repeat_run="A-2", planted_checked=1)
        self.assertEqual(caught.exception.code, ifc.STALE_REVISION)

    def test_the_repeat_a_must_share_a_manifest(self):
        store = self.make()
        conn = self.runs(store)
        conn.execute("UPDATE ab_runs SET manifest_hash=? WHERE id='A-2'",
                     ("n" * 64,))
        with self.assertRaises(ifc.InterfaceRefused):
            store.record_verdict(conn, "V-1", "s", "A-1", "t", "PASS", ["p"],
                                 b_run="B-1", b_tree_sha="t2",
                                 a_repeat_run="A-2", planted_checked=1)


# ---------------------------------------------------------------------------
# What P03 and P07 need: the order, and how a grant becomes active.
# ---------------------------------------------------------------------------

class Writing(Base):
    def test_a_row_updated_before_its_event_is_refused(self):
        """P07's shape: update the row, then append the step — refused."""
        store = self.make()
        conn = store.connection()
        conn.execute("BEGIN IMMEDIATE")
        conn.execute("INSERT INTO remote_write_intents(intent_id, key, kind, "
                     "target, key_placement, body_hash, created_by, created_at) "
                     "VALUES('i', 'bvh:i', 'comment', 't', 'k', 'b', 'g', 't')")
        store.append(conn, _event("w1", kind="write", entity_type="remote_write",
                                  entity_id="i", state_to="INTENDED"), 0)
        conn.execute("UPDATE remote_write_intents SET state='WRITTEN' "
                     "WHERE intent_id='i'")
        with self.assertRaises(ifc.InterfaceRefused):
            store.append(conn, _event("w2", kind="write",
                                      entity_type="remote_write",
                                      entity_id="i", state_from="INTENDED",
                                      state_to="WRITTEN"), 1)
        conn.execute("ROLLBACK")

    def test_the_order_that_works_is_event_then_row(self):
        store = self.make()
        conn = store.connection()
        conn.execute("BEGIN IMMEDIATE")
        conn.execute("INSERT INTO remote_write_intents(intent_id, key, kind, "
                     "target, key_placement, body_hash, created_by, created_at) "
                     "VALUES('i', 'bvh:i', 'comment', 't', 'k', 'b', 'g', 't')")
        store.append(conn, _event("w1", kind="write", entity_type="remote_write",
                                  entity_id="i", state_to="INTENDED"), 0)
        store.append(conn, _event("w2", kind="write", entity_type="remote_write",
                                  entity_id="i", state_from="INTENDED",
                                  state_to="WRITTEN"), 1)
        conn.execute("UPDATE remote_write_intents SET state='WRITTEN' "
                     "WHERE intent_id='i'")
        conn.execute("COMMIT")
        self.assertEqual(conn.execute("SELECT state FROM remote_write_intents "
                                      "WHERE intent_id='i'").fetchone()[0],
                         "WRITTEN")

    def test_a_grant_is_created_pending_and_becomes_active_by_a_step(self):
        store = self.make()
        conn = store.connection()
        with self.assertRaises(ifc.InterfaceRefused):
            store.append(conn, _event("g0", kind="grant", entity_type="grant",
                                      entity_id="G-1", state_to="active"), 0)
        store.append(conn, _event("g1", kind="grant", entity_type="grant",
                                  entity_id="G-1", state_to="pending"), 0)
        conn.execute("INSERT INTO grants(id, scope, state, source_id, "
                     "source_kind, created_at) VALUES('G-1', 'merge', 'pending', "
                     "'C-1', 'owner_comment', 't')")
        store.append(conn, _event("g2", kind="grant", entity_type="grant",
                                  entity_id="G-1", state_from="pending",
                                  state_to="active"), 1)
        conn.execute("UPDATE grants SET state='active' WHERE id='G-1'")
        self.assertEqual(conn.execute("SELECT state FROM grants WHERE "
                                      "id='G-1'").fetchone()[0], "active")


# ---------------------------------------------------------------------------
# Text, plans, the chain, contention and the duplicate code.
# ---------------------------------------------------------------------------

class Text(Base):
    def test_a_lone_surrogate_is_refused(self):
        store = self.make()
        conn = store.connection()
        for overrides in ({"actor": "\ud800"}, {"entity_id": "X\udc00"},
                          {"payload": {"a": "\ud800"}},
                          {"payload": {"\ud800": 1}}):
            with self.subTest(field=list(overrides)):
                with self.assertRaises(ifc.InterfaceRefused) as caught:
                    store.append(conn, _event("EV-1", **overrides), 0)
                self.assertEqual(caught.exception.code, ifc.ARGUMENT_MISSING)
        self.assertEqual(conn.execute("SELECT COUNT(*) FROM events"
                                      ).fetchone()[0], 0)


class Plans3(Base):
    def test_a_plan_recorded_verified_carries_its_published_at(self):
        store = self.make()
        conn = store.connection()
        store.record_plan(conn, "P-1", "PROJ-1", "loc", "d" * 64,
                          state="VERIFIED")
        row = conn.execute("SELECT published_at, verified_at FROM plans WHERE "
                           "id='P-1'").fetchone()
        self.assertTrue(row[0], "a VERIFIED plan was never published")
        self.assertTrue(row[1], "a VERIFIED plan has no verified_at")


class Chain3(Base):
    def test_a_broken_link_is_refused(self):
        store = self.make()
        conn = store.connection()
        store.append(conn, _event("EV-1"), 0)
        store.append(conn, _event("EV-2"), 1)
        for name in ("events_no_update", "events_guard_upd"):
            conn.execute("DROP TRIGGER " + name)
        row = conn.execute("SELECT * FROM events WHERE id='EV-2'").fetchone()
        values = {name: row[name] for name in ledger.INSERT_COLUMNS}
        values["prev_hash"] = "a" * 64
        conn.execute("UPDATE events SET prev_hash=?, chain_hash=? WHERE id='EV-2'",
                     ("a" * 64, ledger.chain_hash("a" * 64, values)))
        with self.assertRaises(ifc.InterfaceRefused) as caught:
            store.verify_chain(conn)
        self.assertIn("link", str(caught.exception).lower())


WORKER = r'''
import os
import sys

sys.path.insert(0, sys.argv[1])
import ledger

path, tag = sys.argv[2:4]
store = ledger.Ledger.open(path)
conn = store.connection()
out = []
for number in range(40):
    try:
        store.create_mission(conn, "%s%d" % (tag, number), "x")
    except BaseException as exc:
        out.append("%s: %s" % (type(exc).__name__, str(exc)[:80]))
open(sys.argv[4], "w", encoding="utf-8").write("\n".join(out))
'''


class Contention(Base):
    """The L6 mutant: a raw `database is locked` must never reach a caller."""

    def test_three_processes_writing_rows_never_see_a_raw_error(self):
        store = self.make()
        worker = self.tmp / "writer.py"
        worker.write_text(WORKER, encoding="utf-8")
        processes = []
        for tag in ("a", "b", "c"):
            out = self.tmp / ("out-%s" % tag)
            processes.append((subprocess.Popen(
                [sys.executable, str(worker), str(ROOT / "core"),
                 str(self.tmp / "state" / "c1.db"), tag, str(out)],
                stdout=subprocess.PIPE, stderr=subprocess.PIPE), out))
        for process, out in processes:
            process.wait(timeout=180)
            errors = out.read_text(encoding="utf-8").splitlines() if \
                out.exists() else []
            raw = [line for line in errors if not line.startswith(
                "InterfaceRefused")]
            self.assertEqual(raw, [], f"a raw error reached a caller: {raw}")
        self.assertTrue(store.verify_chain(store.connection()))


class Cas3(Base):
    def test_a_duplicate_id_at_the_same_revision_is_a_duplicate(self):
        """The L2 mutant: the code must not depend on the revision passed."""
        store = self.make()
        conn = store.connection()
        store.append(conn, _event("E1"), 0)
        with self.assertRaises(ifc.InterfaceRefused) as caught:
            store.append(conn, _event("E1"), 0)
        self.assertEqual(caught.exception.code, ifc.DUPLICATE_EVENT)
        with self.assertRaises(ifc.InterfaceRefused) as caught:
            store.append(conn, _event("E1"), 1)
        self.assertEqual(caught.exception.code, ifc.DUPLICATE_EVENT)
