#!/usr/bin/env python3
"""core/incidents.py: a secret hit opens an incident on `control.db` (STO-4).

S1b kept the incidents in `incidents.json`; the outbound gate, the state
commands and the resume pack read `control.db`, so a hit recorded by
`scan_transcript` was invisible to them once the store had been imported.
`state_dir/control.db` is the store in force now, and one store is in force at
any moment:

  * marker `control.db`: every read and write goes to the store, and
    `incidents.json` is never read or written again, whatever it holds;
  * marker `unmigrated`: the gates refuse, and a writer still records its hit in
    `incidents.json` — while it holds `control.db`'s write lock, with the marker
    read inside that lock, so an import running at the same moment either
    carries the row or the row goes to `control.db`;
  * no `control.db` at all: the gates refuse (a deleted store must not release a
    lane), a writer records in `incidents.json`, and looks again afterwards;
  * a store that cannot be read, is busy past the busy timeout, or is of another
    schema: the gates refuse and a writer raises a typed refusal and writes
    nothing to the JSON.

Every test runs against a temporary state directory: no real incident is opened,
no real lane is blocked, and the owner's close is simulated by a test record.
Synthetic keys are assembled at run time.

Run: python -m unittest discover -s core/tests -v
"""
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
import uuid
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
CORE = ROOT / "core"
sys.path.insert(0, str(CORE))

import incidents  # noqa: E402
import incidents_migrate  # noqa: E402
import incidents_store  # noqa: E402
import outbound_gate  # noqa: E402
import state_commands  # noqa: E402
import state_schema  # noqa: E402

POLICY = {"scan": "secret-engine/v1", "fail_closed": True}


def synthetic(kind="openai"):
    tail = uuid.uuid4().hex + uuid.uuid4().hex[:8]
    if kind == "openai":
        return "".join(["s", "k", "-", "live", "-"]) + tail
    if kind == "github":
        return "".join(["gh", "p", "_"]) + uuid.uuid4().hex + uuid.uuid4().hex
    raise AssertionError(kind)


def remove_store(db):
    """Remove a store and its WAL, so no marker survives from an earlier state."""
    for suffix in ("", "-wal", "-shm"):
        path = Path(str(db) + suffix)
        if path.exists():
            path.unlink()


def migrate_store(db):
    """A migrated empty store: `control.db`, marker `control.db`, no rows."""
    remove_store(db)
    conn = incidents_store.open_store(db, create=True)
    try:
        incidents_migrate.import_no_source(conn, role="owner", actor="lead",
                                           source_id="C-1")
    finally:
        conn.close()


def unmigrated_store(db):
    """A store that exists and has not been imported: marker `unmigrated`."""
    remove_store(db)
    incidents_store.open_store(db, create=True).close()


def migrate_from_json(db):
    """Migrate a store by importing the `incidents.json` beside it."""
    conn = incidents_store.open_store(db, create=True)
    try:
        return incidents_migrate.import_json(conn)
    finally:
        conn.close()


class IncidentCase(unittest.TestCase):
    migrated = True

    def setUp(self):
        self.mod = incidents
        self.state = Path(tempfile.mkdtemp(prefix="incidents-state-")).resolve()
        self.tmp = Path(tempfile.mkdtemp(prefix="incidents-work-")).resolve()
        self.db = self.state / "control.db"
        if self.migrated:
            migrate_store(self.db)

    def tearDown(self):
        shutil.rmtree(self.state, ignore_errors=True)
        shutil.rmtree(self.tmp, ignore_errors=True)

    def transcript(self, name, text):
        path = self.tmp / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
        return path

    def tainted(self, lane="s1/ledger", name="wire.jsonl"):
        path = self.transcript(name,
                               '{"role":"assistant","text":"key ' + synthetic() + '"}\n')
        return path, self.mod.scan_transcript(self.state, path, lane=lane,
                                             session="sid-1")

    # -- reading the store the way a different process would ----
    def read(self, sql, args=(), db=None):
        conn = incidents_store.open_store(db or self.db)
        try:
            return [dict(row) for row in conn.execute(sql, args)]
        finally:
            conn.close()

    def incident_rows(self, db=None):
        return self.read("SELECT * FROM incidents ORDER BY opened_at, id",
                         db=db)

    def incident_events(self, db=None):
        return self.read("SELECT * FROM events WHERE entity_type='incident' "
                         "ORDER BY seq", db=db)

    def json_rows(self):
        path = self.state / "incidents.json"
        if not path.exists():
            return []
        return json.loads(path.read_text(encoding="utf-8"))["incidents"]


class IncidentLifecycleTest(IncidentCase):
    def test_a_key_in_a_transcript_opens_an_incident(self):
        path, incident = self.tainted()
        self.assertIsNotNone(incident)
        self.assertEqual(incident["status"], "open")
        self.assertEqual(incident["lane"], "s1/ledger")
        self.assertEqual(incident["session"], "sid-1")
        self.assertEqual(incident["target"], str(path))
        self.assertTrue(incident["rules"])
        self.assertTrue(self.db.is_file())
        self.assertEqual([row["id"] for row in self.incident_rows()],
                         [incident["id"]])
        self.assertFalse((self.state / "incidents.json").exists())

    def test_the_record_holds_no_secret_text(self):
        path, _incident = self.tainted()
        blobs = ""
        for name in ("control.db", "control.db-wal", "control.db-shm"):
            candidate = self.state / name
            if candidate.exists():
                blobs += candidate.read_bytes().decode("latin-1")
        key = json.loads(path.read_text(encoding="utf-8"))["text"].split()[-1]
        self.assertNotIn(key, blobs)
        self.assertNotIn(key[4:], blobs)

    def test_the_lane_holding_it_is_blocked(self):
        self.tainted()
        self.assertTrue(self.mod.lane_blocked(self.state, "s1/ledger"))
        with self.assertRaises(self.mod.LaneBlocked) as ctx:
            self.mod.require_lane(self.state, "s1/ledger")
        self.assertIn("s1/ledger", str(ctx.exception))

    def test_a_sibling_lane_is_not_blocked(self):
        """R24: only the lane whose output holds the hit, not the whole session."""
        self.tainted(lane="s1/ledger")
        self.assertFalse(self.mod.lane_blocked(self.state, "s1/scanner"))
        self.mod.require_lane(self.state, "s1/scanner")
        self.assertEqual(self.mod.open_incidents(self.state, lane="s1/scanner"), [])

    def test_custody_for_the_blocked_lane_is_refused(self):
        path, _incident = self.tainted()
        with self.assertRaises(self.mod.CustodyRefused):
            self.mod.require_custody(self.state, lane="s1/ledger",
                                     target=self.tmp / "custody" / "item")
        # The tainted artifact itself is refused for any lane.
        with self.assertRaises(self.mod.CustodyRefused):
            self.mod.require_custody(self.state, lane="s1/other", target=path)
        # An unrelated artifact of an untainted lane is placed.
        self.mod.require_custody(self.state, lane="s1/other",
                                 target=self.tmp / "clean.txt")

    def test_still_blocked_until_the_owner_record(self):
        _path, incident = self.tainted()
        # A governor or agent close is not a close.
        for role in ("agent", "governor"):
            with self.subTest(role=role):
                with self.assertRaises(self.mod.OwnerOnly):
                    self.mod.close(self.state, incident["id"],
                                   record="looks fine to me", source_id="x", role=role)
                self.assertTrue(self.mod.lane_blocked(self.state, "s1/ledger"))
        # An owner close without a record is not a record either.
        with self.assertRaises(self.mod.RecordRequired):
            self.mod.close(self.state, incident["id"], record="",
                           source_id="", role="owner")
        self.assertTrue(self.mod.lane_blocked(self.state, "s1/ledger"))

    def test_an_owner_record_closes_it_and_the_lane_runs_again(self):
        _path, incident = self.tainted()
        closed = self.mod.close(
            self.state, incident["id"],
            record=f"rotated the credential, ticket OPS-1, {incident['id']}",
            source_id="owner-comment-4700112233", role="owner")
        self.assertEqual(closed["status"], "closed")
        self.assertEqual(closed["closed"]["source_id"], "owner-comment-4700112233")
        self.assertIn(incident["id"], closed["closed"]["record"])
        self.assertTrue(closed["closed"]["at"])
        # One login: the role is a string the caller supplies, so the channel
        # is recorded as possible, never as a refusal (plan 3.1).
        self.assertEqual(closed["closed"]["channel"], "possible")
        self.assertEqual(self.mod.OWNER_CHANNEL_ASSURANCE, "possible")
        self.assertFalse(self.mod.lane_blocked(self.state, "s1/ledger"))
        self.mod.require_lane(self.state, "s1/ledger")
        self.mod.require_custody(self.state, lane="s1/ledger", target=_path)

    def test_a_record_that_does_not_name_the_incident_is_refused(self):
        _path, incident = self.tainted()
        with self.assertRaises(self.mod.RecordNotBound):
            self.mod.close(self.state, incident["id"], record="looks fine",
                           source_id="owner-1", role="owner")
        self.assertTrue(self.mod.lane_blocked(self.state, "s1/ledger"))

    def test_the_source_id_cannot_be_the_incident_id(self):
        _path, incident = self.tainted()
        with self.assertRaises(self.mod.RecordRequired):
            self.mod.close(self.state, incident["id"],
                           record=f"closed {incident['id']}",
                           source_id=incident["id"], role="owner")

    def test_a_second_close_is_refused(self):
        _path, incident = self.tainted()
        self.mod.close(self.state, incident["id"],
                       record=f"done {incident['id']}",
                       source_id="owner-1", role="owner")
        with self.assertRaises(ValueError):
            self.mod.close(self.state, incident["id"],
                           record=f"again {incident['id']}",
                           source_id="owner-1", role="owner")

    def test_an_unknown_incident_is_a_loud_error(self):
        with self.assertRaises(KeyError):
            self.mod.close(self.state, "INC-does-not-exist",
                           record="closed INC-does-not-exist",
                           source_id="owner-1", role="owner")

    def test_the_store_is_one_file_and_reloads(self):
        _path, incident = self.tainted()
        reloaded = self.mod.open_incidents(self.state)
        self.assertEqual([i["id"] for i in reloaded], [incident["id"]])
        self.assertEqual(self.mod.store_path(self.state),
                         self.state / "incidents.json")
        self.assertTrue(self.db.is_file())


class FalsePatternTest(IncidentCase):
    """5.1 Neon R24: known false patterns open no incident."""

    def _scan(self, text, lane="s1/ledger", policy=None):
        path = self.tmp / ("wire-%s.jsonl" % uuid.uuid4().hex[:8])
        path.write_text(text, encoding="utf-8")
        return self.mod.scan_transcript(self.state, path, lane=lane,
                                        policy=policy)

    def test_a_ticket_key_opens_no_incident(self):
        self.assertIsNone(self._scan('{"text":"closed OPS-1234 and ABC-7"}\n'))
        self.assertEqual(self.mod.open_incidents(self.state), [])
        self.assertFalse(self.mod.lane_blocked(self.state, "s1/ledger"))

    def test_the_cited_sample_matches_no_rule_even_with_the_allow_rules_off(self):
        """J-c's finding: the sample above is clean because no secret rule
        matches it at all, not because of the allow list. The same scan under an
        engine copy with `ALLOW_RULES` switched off answers the same."""
        import importlib.util
        spec = importlib.util.spec_from_file_location(
            "_scan_engine_no_allow",
            str(Path(__file__).resolve().parents[2] / "core" / "scan_engine.py"))
        engine = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(engine)
        engine._ALLOW_COMPILED = ()
        path = self.tmp / "no-rule.jsonl"
        path.write_text('{"text":"closed OPS-1234 and ABC-7"}\n',
                        encoding="utf-8")
        self.assertEqual(engine.scan_file(path).findings, [],
                         "a rule fires on the plain ticket key after all")
        self.assertIsNone(self._scan('{"text":"closed OPS-1234 and ABC-7"}\n',
                                     lane="s1/other"))

    def test_a_ticket_key_inside_a_secret_shaped_value_is_an_incident_unless_the_allow_covers_it(self):
        """The allow rule's real side (STO-4#4, J-c's second refusal).

        A ticket key written where a secret rule fires: the provider-key
        assignment carries the key. Without an allow covering the finding's
        whole span the incident opens; with the policy's allow naming exactly
        that assignment the same text is clean. The built-in `issue-key` rule
        cannot do this -- no secret rule's span is a ticket key (a key is at
        most 17 characters; the token rules need 20 and no hyphen) -- so the
        allow here is the policy's own entry, as the plan's "reviewed false
        pattern" reads.

        The key and the assignment are assembled at run time, so no
        provider-shaped string sits in the tree (`gitleaks` and the outbound
        scan read this file too).
        """
        key = "".join(["OPS", "-1234"]) * 3
        assignment = "".join(["api", "_key", " = "]) + key
        text = '{"text":"' + assignment + '"}\n'
        opened = self._scan(text, lane="s1/ledger")
        self.assertIsNotNone(opened, "the secret-shaped value opened no incident")
        self.assertIn("provider-key-assignment", opened.get("rules") or [],
                      opened)
        policy = {"scan": "secret-engine/v1", "fail_closed": True,
                  "allow": [assignment]}
        self.assertIsNone(self._scan(text, lane="s1/other", policy=policy),
                          "the allow naming the assignment did not let it pass")

    def test_a_sha256_and_a_uuid_open_no_incident(self):
        digest = uuid.uuid4().hex + uuid.uuid4().hex
        self.assertIsNone(self._scan(f'{{"text":"sha256 {digest} id {uuid.uuid4()}"}}\n'))
        self.assertEqual(self.mod.open_incidents(self.state), [])

    def test_a_clean_transcript_opens_nothing(self):
        self.assertIsNone(self._scan('{"role":"user","text":"run the tests"}\n'))
        self.assertEqual(self.incident_rows(), [])
        self.assertFalse((self.state / "incidents.json").exists())


class CustodyScanTest(IncidentCase):
    def test_an_unreadable_transcript_blocks_custody_without_an_incident(self):
        missing = self.tmp / "absent.jsonl"
        with self.assertRaises(self.mod.ScanRefused):
            self.mod.scan_transcript(self.state, missing, lane="s1/ledger")
        self.assertEqual(self.mod.open_incidents(self.state), [])

    def test_two_hits_in_one_file_are_one_incident_with_both_rules(self):
        text = ('{"text":"' + synthetic("openai") + '"}\n'
                '{"text":"' + synthetic("github") + '"}\n')
        path = self.tmp / "wire.jsonl"
        path.write_text(text, encoding="utf-8")
        incident = self.mod.scan_transcript(self.state, path, lane="s1/ledger")
        self.assertEqual(len(self.mod.open_incidents(self.state)), 1)
        self.assertIn("openai-style-key", incident["rules"])
        self.assertIn("github-token", incident["rules"])

    def test_a_second_scan_of_the_same_file_does_not_duplicate(self):
        path = self.tmp / "wire.jsonl"
        path.write_text(synthetic(), encoding="utf-8")
        first = self.mod.scan_transcript(self.state, path, lane="s1/ledger")
        second = self.mod.scan_transcript(self.state, path, lane="s1/ledger")
        self.assertEqual(first["id"], second["id"])
        self.assertEqual(len(self.mod.open_incidents(self.state)), 1)


class StoreFailClosedTest(IncidentCase):
    """A store that cannot be read is not "no incidents" (blocker, round 3)."""

    def _open(self):
        wire = self.tmp / "wire.jsonl"
        wire.write_text(synthetic(), encoding="utf-8")
        return self.mod.scan_transcript(self.state, wire, lane="s1/ledger")

    def test_a_missing_store_blocks_and_refuses(self):
        """`sto-4-missing-store-not-no-incidents`: a deleted store releases nothing."""
        self._open()
        self.assertTrue(self.mod.lane_blocked(self.state, "s1/ledger"))
        self.db.unlink()
        for suffix in ("-wal", "-shm"):
            leftover = Path(str(self.db) + suffix)
            if leftover.exists():
                leftover.unlink()
        self.assertTrue(self.mod.lane_blocked(self.state, "s1/ledger"))
        self.assertTrue(self.mod.lane_blocked(self.state, "any/other/lane"))
        with self.assertRaises(self.mod.StoreUnreadable) as caught:
            self.mod.open_incidents(self.state)
        self.assertIn("control.db", str(caught.exception))
        with self.assertRaises(self.mod.LaneBlocked):
            self.mod.require_lane(self.state, "s1/ledger")
        with self.assertRaises(self.mod.CustodyRefused):
            self.mod.require_custody(self.state, lane="s1/ledger",
                                     target=self.tmp / "x")
        self.assertFalse(self.db.exists(), "the store is never created here")

    def test_a_corrupt_store_keeps_the_lane_blocked(self):
        incident = self._open()
        self.assertTrue(self.mod.lane_blocked(self.state, "s1/ledger"))
        for suffix in ("", "-wal", "-shm"):
            leftover = Path(str(self.db) + suffix)
            if leftover.exists():
                leftover.unlink()
        self.db.write_bytes(b"not a database" * 20)
        # Blocked, not released: the block cannot be read away.
        self.assertTrue(self.mod.lane_blocked(self.state, "s1/ledger"))
        self.assertTrue(self.mod.lane_blocked(self.state, "any/other/lane"))
        with self.assertRaises(self.mod.LaneBlocked) as ctx:
            self.mod.require_lane(self.state, "s1/ledger")
        self.assertIn("store_unreadable", str(ctx.exception))
        with self.assertRaises(self.mod.CustodyRefused) as ctx:
            self.mod.require_custody(self.state, lane="s1/ledger",
                                     target=self.tmp / "x")
        self.assertIn("store_unreadable", str(ctx.exception))
        with self.assertRaises(self.mod.StoreUnreadable):
            self.mod.open_incidents(self.state)
        with self.assertRaises(self.mod.StoreUnreadable):
            self.mod.close(self.state, incident["id"], record=incident["id"],
                           source_id="owner-1", role="owner")
        # And the original bytes are intact: the block was real, not a guess.
        self.assertIn(b"not a database", self.db.read_bytes())

    def test_a_wrong_shape_store_keeps_the_lane_blocked(self):
        self._open()
        for suffix in ("", "-wal", "-shm"):
            leftover = Path(str(self.db) + suffix)
            if leftover.exists():
                leftover.unlink()
        other = sqlite3.connect(str(self.db))
        try:
            other.execute("CREATE TABLE something (a TEXT)")
            other.commit()
        finally:
            other.close()
        self.assertTrue(self.mod.lane_blocked(self.state, "s1/ledger"))
        with self.assertRaises(self.mod.StoreUnreadable):
            self.mod.open_incidents(self.state)


class PolicyInScanTest(IncidentCase):
    """scan_transcript validates the policy it is given (round-3 nit)."""

    def test_an_unwired_policy_is_refused(self):
        wire = self.tmp / "wire.jsonl"
        wire.write_text("clean\n", encoding="utf-8")
        with self.assertRaises(Exception) as ctx:
            self.mod.scan_transcript(self.state, wire, lane="s1/x",
                                     policy={"scan": "allow"})
        self.assertIn("unwired_scan", str(ctx.exception))

    def test_a_valid_policy_is_used(self):
        key = synthetic()
        wire = self.tmp / "wire.jsonl"
        wire.write_text(key, encoding="utf-8")
        policy = {"scan": "secret-engine/v1", "fail_closed": True}
        self.assertIsNotNone(self.mod.scan_transcript(self.state, wire,
                                                      lane="s1/x", policy=policy))


class OneStoreTest(IncidentCase):
    """Rule 2: once the marker says `control.db`, the JSON file is dead."""

    def test_the_json_store_changed_after_the_import_changes_nothing(self):
        """A row the store holds is the store's; an unknown open row is an orphan."""
        _path, incident = self.tainted()
        (self.state / "incidents.json").write_text(
            json.dumps({"schema": "bvh.incidents/v1", "incidents": [
                {"id": "INC-other", "lane": "s1/other", "target": "x",
                 "rules": [], "status": "open",
                 "opened_at": "2026-12-21T00:00:00"}]}), encoding="utf-8")
        self.assertEqual([row["id"] for row in self.mod.open_incidents(self.state)],
                         [incident["id"], "INC-other"])
        # the unknown open row is an orphan: it blocks its own lane, and no other
        self.assertTrue(self.mod.lane_blocked(self.state, "s1/other"))
        with self.assertRaises(self.mod.LaneBlocked) as caught:
            self.mod.require_lane(self.state, "s1/other")
        self.assertIn("INC-other", str(caught.exception))
        self.assertFalse(self.mod.lane_blocked(self.state, "s1/clean"))
        # a row whose id the store holds changes nothing, and a closed unknown row
        # is not an incident at all
        (self.state / "incidents.json").write_text(
            json.dumps({"schema": "bvh.incidents/v1", "incidents": [
                {"id": incident["id"], "lane": "s1/ledger", "target": "x",
                 "rules": [], "status": "closed",
                 "opened_at": "2026-12-21T00:00:00", "closed": {
                     "at": "t", "record": "r", "source_id": "s",
                     "role": "owner", "channel": "possible"}},
                {"id": "INC-closed", "lane": "s1/gone", "target": "x",
                 "rules": [], "status": "closed",
                 "opened_at": "2026-12-21T00:00:00", "closed": {
                     "at": "t", "record": "r", "source_id": "s",
                     "role": "owner", "channel": "possible"}}]}),
            encoding="utf-8")
        self.assertEqual([row["id"] for row in self.mod.open_incidents(self.state)],
                         [incident["id"]])
        self.assertFalse(self.mod.lane_blocked(self.state, "s1/gone"))

    def test_the_json_store_deleted_after_the_import_changes_nothing(self):
        _path, incident = self.tainted()
        write = self.tmp / "wire2.jsonl"
        write.write_text(synthetic(), encoding="utf-8")
        self.mod.scan_transcript(self.state, write, lane="s1/ledger")
        (self.state / "incidents.json").unlink(missing_ok=True)
        self.assertEqual(len(self.mod.open_incidents(self.state)), 2)
        self.assertTrue(self.mod.lane_blocked(self.state, "s1/ledger"))
        closed = self.mod.close(self.state, incident["id"],
                                record=f"done {incident['id']}",
                                source_id="owner-1", role="owner")
        self.assertEqual(closed["status"], "closed")

    def test_a_hit_after_the_import_is_in_control_db(self):
        _path, incident = self.tainted()
        self.assertEqual([row["id"] for row in self.incident_rows()],
                         [incident["id"]])
        self.assertFalse((self.state / "incidents.json").exists())


class MarkerTest(IncidentCase):
    """Rule 3/4/5: each state of the store, against each function."""

    def gates_refuse(self, reason=None, unmigrated=False):
        self.assertTrue(self.mod.lane_blocked(self.state, "s1/ledger"))
        with self.assertRaises(self.mod.LaneBlocked) as caught:
            self.mod.require_lane(self.state, "s1/ledger")
        if reason is not None:
            self.assertIn(reason, str(caught.exception))
        with self.assertRaises(self.mod.CustodyRefused) as caught:
            self.mod.require_custody(self.state, lane="s1/ledger",
                                     target=self.tmp / "x")
        if reason is not None:
            self.assertIn(reason, str(caught.exception))
        refused = (state_schema.IncidentsUnmigrated if unmigrated
                   else self.mod.StoreUnreadable)
        with self.assertRaises(refused):
            self.mod.open_incidents(self.state)

    def test_the_unmigrated_marker_refuses_every_gate_and_keeps_the_hit(self):
        unmigrated_store(self.db)
        self.gates_refuse(unmigrated=True)
        path, incident = self.tainted()
        self.assertEqual([row["id"] for row in self.json_rows()],
                         [incident["id"]])
        self.assertEqual(self.incident_rows(), [])
        closed = self.mod.close(self.state, incident["id"],
                                record=f"done {incident['id']}",
                                source_id="owner-1", role="owner")
        self.assertEqual(closed["status"], "closed")
        self.assertEqual(self.json_rows()[0]["status"], "closed")

    def test_a_missing_store_refuses_every_gate_and_keeps_the_hit(self):
        shutil.rmtree(self.state, ignore_errors=True)
        self.state.mkdir(parents=True, exist_ok=True)
        self.gates_refuse()
        _path, incident = self.tainted()
        self.assertEqual([row["id"] for row in self.json_rows()],
                         [incident["id"]])
        self.assertFalse(self.db.exists())

    def test_an_unreadable_store_refuses_and_the_writer_writes_no_json(self):
        incident = self._json_incident()
        before = (self.state / "incidents.json").read_bytes()
        self.db.unlink()
        self.db.write_bytes(b"not a database" * 20)
        self.gates_refuse("store_unreadable")
        with self.assertRaises(self.mod.StoreUnreadable):
            self.mod.close(self.state, incident["id"],
                           record=f"done {incident['id']}",
                           source_id="owner-1", role="owner")
        wire = self.tmp / "wire.jsonl"
        wire.write_text(synthetic(), encoding="utf-8")
        with self.assertRaises(self.mod.StoreUnreadable):
            self.mod.scan_transcript(self.state, wire, lane="s1/ledger")
        self.assertEqual((self.state / "incidents.json").read_bytes(), before)
        self.assertEqual(incidents.STORE_NAME, "incidents.json")

    def test_a_store_of_another_schema_refuses(self):
        remove_store(self.db)
        other = sqlite3.connect(str(self.db))
        try:
            other.execute("CREATE TABLE something (a TEXT)")
            other.commit()
        finally:
            other.close()
        self.gates_refuse("store_unreadable")
        with self.assertRaises(self.mod.StoreUnreadable):
            self.mod.open_incident(self.state, lane="s1/x", target="a.txt",
                                   rules=["openai-style-key"])
        wire = self.tmp / "wire.jsonl"
        wire.write_text(synthetic(), encoding="utf-8")
        with self.assertRaises(self.mod.StoreUnreadable):
            self.mod.scan_transcript(self.state, wire, lane="s1/x")
        self.assertFalse((self.state / "incidents.json").exists())

    def test_a_locked_store_refuses_the_writer_and_a_gate_reads_the_store(self):
        """A WAL reader is not blocked by a writer; the writer is refused."""
        self.mod.open_incident(self.state, lane="s1/ledger", target="a.txt",
                               rules=["openai-style-key"])
        holder = incidents_store.open_store(self.db)
        self.addCleanup(holder.close)
        holder.execute("BEGIN IMMEDIATE")
        try:
            with mock.patch.object(state_schema, "BUSY_TIMEOUT_MS", 50):
                self.assertTrue(self.mod.lane_blocked(self.state, "s1/ledger"))
                with self.assertRaises(self.mod.LaneBlocked):
                    self.mod.require_lane(self.state, "s1/ledger")
                with self.assertRaises(incidents_store.WriteRefused) as caught:
                    self.mod.open_incident(self.state, lane="s1/ledger",
                                           target="b.txt",
                                           rules=["openai-style-key"])
                self.assertEqual(caught.exception.code, "lock_held")
                self.assertIsInstance(caught.exception,
                                      self.mod.StoreUnreadable)
            self.assertFalse((self.state / "incidents.json").exists())
            self.assertEqual(len(self.incident_rows()), 1)
        finally:
            holder.execute("ROLLBACK")

    def _json_incident(self):
        """A row already in the JSON file, so a writer's silence is visible."""
        path = self.state / "incidents.json"
        row = {"id": "INC-json-1", "lane": "s1/ledger", "session": "sid-1",
               "target": "wire.jsonl", "rules": ["openai-style-key"],
               "status": "open", "opened_at": "2026-12-21T00:00:00",
               "closed": None}
        path.write_text(json.dumps({"schema": "bvh.incidents/v1",
                                    "incidents": [row]}), encoding="utf-8")
        return row

    def test_a_migrated_store_answers_from_control_db(self):
        _path, incident = self.tainted()
        self.assertTrue(self.mod.lane_blocked(self.state, "s1/ledger"))
        self.assertEqual([row["id"] for row in self.mod.open_incidents(self.state)],
                         [incident["id"]])
        self.assertEqual([row["id"] for row in self.incident_events()],
                         ["incident:%s:open:1" % incident["id"]])


class VisibleToTheGateTest(IncidentCase):
    """The point of the step: one store, so the readers see the hit."""

    class _Tracker:
        def __init__(self):
            self.calls = []

        def comment(self, key, body, intent_key):
            self.calls.append((key, body, intent_key))
            return "written"

    def test_a_hit_after_the_import_is_seen_by_the_gate_the_snapshot_and_custody(self):
        conn = incidents_store.open_store(self.db)
        self.addCleanup(conn.close)
        tracker = self._Tracker()
        gate = outbound_gate.OutboundGate(conn=conn, lane="s1/ledger",
                                          policy=POLICY)
        gated = gate.gated_tracker(tracker)
        self.assertEqual(gated.comment("OPS-1", "work finished", "intent-1"),
                         "written")

        path, incident = self.tainted()

        with self.assertRaises(outbound_gate.OutboundGateRefused) as caught:
            gated.comment("OPS-1", "work finished", "intent-2")
        self.assertIn(incident["id"], str(caught.exception))
        self.assertEqual(len(tracker.calls), 1, "the adapter was not reached")

        commands = state_commands.StateCommands(self.db, self.tmp / "spool",
                                                self.tmp / "state")
        try:
            payload = commands.payload()
        finally:
            commands.close()
        self.assertEqual(payload["incidents"]["state"], "read")
        self.assertIn(incident["id"],
                      [one["id"] for one in payload["incidents"]["value"]])

        with self.assertRaises(self.mod.CustodyRefused):
            self.mod.require_custody(self.state, lane="s1/ledger",
                                     target=self.tmp / "out.txt")
        with self.assertRaises(self.mod.CustodyRefused):
            self.mod.require_custody(self.state, lane="s1/other", target=path)


class LedgerEventTest(IncidentCase):
    """Rule 8: one `incident` event per open and per close, in the same unit."""

    def test_an_open_and_a_close_each_write_one_incident_event(self):
        _path, incident = self.tainted()
        opened = self.incident_events()
        self.assertEqual(len(opened), 1)
        self.assertEqual(opened[0]["kind"], "incident")
        self.assertEqual(opened[0]["entity_id"], incident["id"])
        payload = json.loads(opened[0]["payload"])
        self.assertEqual(payload["lane"], "s1/ledger")
        self.assertEqual(payload["target"], incident["target"])
        self.assertEqual(payload["rules"], incident["rules"])

        self.mod.close(self.state, incident["id"],
                       record=f"done {incident['id']}",
                       source_id="owner-comment-1", role="owner")
        events = self.incident_events()
        self.assertEqual(len(events), 2)
        closed = json.loads(events[1]["payload"])
        self.assertEqual(closed["source_id"], "owner-comment-1")
        self.assertEqual(closed["incident"], incident["id"])

    def test_no_event_carries_the_matched_text_or_the_record_text(self):
        _path, incident = self.tainted()
        record = f"the owner rotated it for {incident['id']}, ticket OPS-9"
        self.mod.close(self.state, incident["id"], record=record,
                       source_id="owner-comment-2", role="owner")
        dump = json.dumps(self.incident_events())
        self.assertNotIn("rotated", dump)
        self.assertNotIn(record, dump)
        self.assertNotIn("sk-live", dump)

    def test_a_repeat_open_keeps_one_row_and_merges_a_new_rule(self):
        path = self.transcript("wire.jsonl",
                               '{"text":"' + synthetic("openai") + '"}\n')
        first = self.mod.scan_transcript(self.state, path, lane="s1/ledger")
        # the same artifact, now holding a second shape of secret
        path.write_text(synthetic("openai") + "\n" + synthetic("github") + "\n",
                        encoding="utf-8")
        second = self.mod.scan_transcript(self.state, path, lane="s1/ledger")
        self.assertEqual(first["id"], second["id"])
        self.assertEqual(len(self.incident_rows()), 1)
        self.assertIn("github-token", second["rules"])
        self.assertIn("openai-style-key", second["rules"])
        self.assertEqual(len(self.incident_events()), 2)


class CrashTest(IncidentCase):
    """B3: a kill anywhere in a writer's unit leaves both or neither.

    The child prints the statement numbers of the `events` insert and of the
    `COMMIT`, so the test kills just before, at and just after each of them —
    which is where a row and its event could part, and where a commit could part
    from the row it commits. Both writers are swept.
    """

    CHILD = r'''
import json, os, sys
sys.path.insert(0, sys.argv[1])
import incidents_store as S
mode, state, kill_at = sys.argv[2], sys.argv[3], int(sys.argv[4])
seen = [0]
marks = {"events": [], "commit": []}
def trace(statement):
    seen[0] += 1
    text = " ".join(statement.upper().split())
    if text.startswith("INSERT INTO EVENTS"):
        marks["events"].append(seen[0])
    if text.startswith("COMMIT"):
        marks["commit"].append(seen[0])
    if kill_at >= 0 and seen[0] > kill_at:
        os._exit(9)
real = S.open_store
def hooked(path, create=False):
    conn = real(path, create=create)
    conn.set_trace_callback(trace)
    return conn
S.open_store = hooked
import incidents
try:
    if mode == "open":
        incidents.open_incident(state, lane="s1/crash", target="a.txt",
                                rules=["openai-style-key"])
    else:
        with open(os.path.join(state, "id"), encoding="utf-8") as handle:
            incident_id = handle.read().strip()
        incidents.close(state, incident_id, "closed " + incident_id, "own-1",
                        role="owner")
except BaseException:
    pass
print(json.dumps({"total": seen[0], "events": marks["events"],
                  "commit": marks["commit"]}))
'''

    def run_child(self, state, kill_at, mode, env):
        answer = subprocess.run(
            [sys.executable, "-B", "-c", self.CHILD, str(CORE), mode,
             str(state), str(kill_at)],
            capture_output=True, text=True, env=env, timeout=120)
        return answer.stdout

    def test_a_kill_anywhere_in_open_or_close_leaves_both_or_neither(self):
        env = dict(os.environ, PYTHONDONTWRITEBYTECODE="1",
                   TEMP=str(self.tmp), TMP=str(self.tmp))
        for mode in ("open", "close"):
            with self.subTest(mode=mode):
                setup = self.tmp / ("counting-" + mode)
                setup.mkdir()
                db = setup / "control.db"
                migrate_store(db)
                if mode == "close":
                    incident = incidents.open_incident(
                        setup, lane="s1/crash", target="a.txt",
                        rules=["openai-style-key"])
                    (setup / "id").write_text(incident["id"], encoding="utf-8")
                marks = json.loads(self.run_child(setup, -1, mode, env))
                points = {0, marks["total"] + 1}
                for mark in marks["events"] + marks["commit"]:
                    points.update({mark, mark + 1})
                seen = {"neither": 0, "both": 0}
                for kill_at in sorted(points):
                    with self.subTest(mode=mode, kill_at=kill_at):
                        state = self.tmp / ("crash-%s-%d" % (mode, kill_at))
                        state.mkdir()
                        target = state / "control.db"
                        migrate_store(target)
                        if mode == "close":
                            incident = incidents.open_incident(
                                state, lane="s1/crash", target="a.txt",
                                rules=["openai-style-key"])
                            (state / "id").write_text(incident["id"],
                                                      encoding="utf-8")
                        self.run_child(state, kill_at, mode, env)
                        rows = self.incident_rows(db=target)
                        events = self.incident_events(db=target)
                        if mode == "open":
                            if rows:
                                self.assertEqual(len(rows), 1, kill_at)
                                self.assertEqual(len(events), 1, kill_at)
                                seen["both"] += 1
                            else:
                                self.assertEqual(events, [], kill_at)
                                seen["neither"] += 1
                        else:
                            self.assertEqual(len(rows), 1, kill_at)
                            status = rows[0]["status"]
                            closes = [event for event in events
                                      if ":close:" in event["id"]]
                            if status == "closed":
                                self.assertEqual(len(closes), 1, kill_at)
                                self.assertTrue(rows[0]["close_record"], kill_at)
                                seen["both"] += 1
                            else:
                                self.assertEqual(closes, [], kill_at)
                                self.assertIsNone(rows[0]["close_record"],
                                                  kill_at)
                                seen["neither"] += 1
                self.assertGreater(seen["neither"], 0, mode)
                self.assertGreater(seen["both"], 0, mode)


class ConcurrencyTest(IncidentCase):
    """Two real processes at once: one row, never doubled, never lost."""

    CHILD = r'''
import json, os, sys, time
sys.path.insert(0, sys.argv[1])
mode, state, extra, needed = sys.argv[2], sys.argv[3], sys.argv[4], int(sys.argv[5])
import incidents
open(os.path.join(state, "ready-%d" % os.getpid()), "w").close()
deadline = time.time() + 20
while time.time() < deadline:
    if len([name for name in os.listdir(state)
            if name.startswith("ready-")]) >= needed:
        break
    time.sleep(0.005)
payload = json.loads(extra)
try:
    if mode == "open":
        row = incidents.open_incident(state, payload["lane"], payload["target"],
                                      ["openai-style-key"])
        print(json.dumps({"ok": True, "id": row["id"]}))
    else:
        row = incidents.close(state, payload["id"],
                              record="closed " + payload["id"],
                              source_id=payload["source"], role="owner")
        print(json.dumps({"ok": True, "id": row["id"]}))
except BaseException as exc:
    print(json.dumps({"ok": False, "type": type(exc).__name__,
                      "text": str(exc)[:200]}))
'''

    def run_children(self, jobs):
        env = dict(os.environ, PYTHONDONTWRITEBYTECODE="1")
        running = []
        for mode, extra in jobs:
            running.append(subprocess.Popen(
                [sys.executable, "-B", "-c", self.CHILD, str(CORE), mode,
                 str(self.state), json.dumps(extra), str(len(jobs))],
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                env=env))
        out = []
        for proc in running:
            stdout, stderr = proc.communicate(timeout=120)
            lines = [line for line in stdout.splitlines()
                     if line.strip().startswith("{")]
            out.append(json.loads(lines[-1]) if lines
                       else {"ok": None, "stderr": stderr[-400:]})
        return out

    def test_two_opens_at_once_leave_one_row_and_one_incident(self):
        for attempt in range(2):
            with self.subTest(attempt=attempt):
                target = "raced-%d.txt" % attempt
                results = self.run_children(
                    [("open", {"lane": "s1/race", "target": target})
                     for _ in (0, 1)])
                self.assertTrue(all(one["ok"] for one in results), results)
                rows = [row for row in self.incident_rows()
                        if row["lane"] == "s1/race"
                        and row["target"] == target
                        and row["status"] == "open"]
                self.assertEqual(len(rows), 1, results)
                self.assertEqual({one["id"] for one in results},
                                 {rows[0]["id"]}, results)
                # one open event: the second open found the row and changed
                # nothing, and an event is written only for a change (N9)
                self.assertEqual(
                    len([event for event in self.incident_events()
                         if rows[0]["id"] in event["id"]]), 1)
                self.mod.close(self.state, rows[0]["id"],
                               record=f"done {rows[0]['id']}",
                               source_id="owner-1", role="owner")

    def test_two_closes_at_once_exactly_one_wins(self):
        _path, incident = self.tainted(lane="s1/close", name="close.jsonl")
        results = self.run_children([
            ("close", {"id": incident["id"], "source": "owner-a"}),
            ("close", {"id": incident["id"], "source": "owner-b"})])
        ok = [one for one in results if one["ok"]]
        refused = [one for one in results if not one["ok"]]
        self.assertEqual(len(ok), 1, results)
        self.assertEqual(len(refused), 1, results)
        self.assertIn("already closed", refused[0]["text"])
        row = [one for one in self.incident_rows()
               if one["id"] == incident["id"]][0]
        self.assertEqual(row["status"], "closed")
        closes = [event for event in self.incident_events()
                  if event["id"].startswith("incident:%s:close" % incident["id"])]
        self.assertEqual(len(closes), 1, closes)


class AppearingStoreTest(IncidentCase):
    """Rule 4: the store appears between the JSON write and the second look."""

    def setUp(self):
        super().setUp()
        remove_store(self.db)

    def test_a_store_appearing_after_the_json_write_records_the_same_incident(self):
        real = incidents._json_open

        def hooked(*args, **kwargs):
            row = real(*args, **kwargs)
            if not self.db.exists():
                migrate_from_json(self.db)
            return row

        with mock.patch.object(incidents, "_json_open", hooked):
            row = incidents.open_incident(self.state, lane="s1/appeared",
                                          target="a.txt",
                                          rules=["openai-style-key"])
        held = [one for one in self.incident_rows()
                if one["lane"] == "s1/appeared"]
        self.assertEqual([one["id"] for one in held], [row["id"]])
        self.assertEqual(len(self.json_rows()), 1, "the JSON row stays as written")
        # the import carried the row, and a carried row has no `incident` event:
        # the import record is its provenance (the same rule as the unmigrated
        # half). A takeover is what writes the event, and nothing was an orphan
        self.assertEqual(self.incident_events(), [])

    def test_a_row_the_import_carried_is_not_written_twice(self):
        """The writer's row is already in the store: the second look returns it."""
        self.write_json_row(self.state)
        row = incidents._json_open(self.state, "INC-second", "s1/race",
                                   "carried.txt", ["openai-style-key"], None,
                                   "2026-12-24T00:00:00")
        recorded = migrate_from_json(self.db)
        self.assertEqual(recorded["imported"], 2)
        followed = incidents._follow_open(self.state, row, "s1/race",
                                          "carried.txt", ["openai-style-key"],
                                          None, None)
        self.assertEqual(followed["id"], "INC-second")
        held = [one for one in self.incident_rows() if one["lane"] == "s1/race"]
        self.assertEqual(len(held), 1)

    def write_json_row(self, state, status="open", record=None, source=None):
        state.mkdir(parents=True, exist_ok=True)
        row = {"id": "INC-JSON", "lane": "s1/json", "session": None,
               "target": "j.txt", "rules": ["openai-style-key"],
               "status": status, "opened_at": "2026-12-21T00:00:00",
               "closed": None}
        if status == "closed":
            row["closed"] = {"at": "2026-12-21T01:00:00",
                             "record": record, "source_id": source,
                             "role": "owner", "channel": "possible"}
        (state / "incidents.json").write_text(
            json.dumps({"schema": "bvh.incidents/v1", "incidents": [row]}),
            encoding="utf-8")
        return row

    def test_follow_close_accepts_only_this_record_and_source(self):
        """B2: the store appears after the JSON close, before the second look."""
        row = self.write_json_row(self.state, status="closed",
                                  record="closed INC-JSON", source="owner-1")
        migrate_from_json(self.db)
        same = incidents._follow_close(self.state, row, "INC-JSON",
                                       "closed INC-JSON", "owner-1", None)
        self.assertEqual(same["status"], "closed")
        self.assertEqual(same["closed"]["source_id"], "owner-1")
        with self.assertRaises(ValueError) as caught:
            incidents._follow_close(self.state, row, "INC-JSON",
                                    "another record INC-JSON", "owner-1", None)
        self.assertIn("already closed", str(caught.exception))
        with self.assertRaises(ValueError) as caught:
            incidents._follow_close(self.state, row, "INC-JSON",
                                    "closed INC-JSON", "owner-2", None)
        self.assertIn("already closed", str(caught.exception))

    def test_a_closed_row_with_this_id_opens_a_new_incident(self):
        """B2: the store holds this id closed, so the new hit gets a new id."""
        self.write_json_row(self.state)
        migrate_from_json(self.db)
        incidents.close(self.state, "INC-JSON", record="closed INC-JSON",
                        source_id="owner-1", role="owner")
        row = {"id": "INC-JSON", "lane": "s1/json", "session": None,
               "target": "j.txt", "rules": ["k"], "status": "open",
               "opened_at": "2026-12-24T00:00:00", "closed": None}
        followed = incidents._follow_open(self.state, row, "s1/json", "j.txt",
                                          ["k"], None, None)
        self.assertNotEqual(followed["id"], "INC-JSON")
        self.assertEqual(followed["status"], "open")
        self.assertEqual([one["status"] for one in self.incident_rows()],
                         ["closed", "open"])

    def test_a_close_the_import_carried_counts_as_this_close(self):
        self.write_json_row(self.state)
        real = incidents._json_close

        def hooked(*args, **kwargs):
            row = real(*args, **kwargs)
            if not self.db.exists():
                migrate_from_json(self.db)
            return row

        with mock.patch.object(incidents, "_json_close", hooked):
            closed = incidents.close(self.state, "INC-JSON",
                                     record="closed INC-JSON",
                                     source_id="owner-comment-1", role="owner")
        self.assertEqual(closed["status"], "closed")
        self.assertEqual(closed["closed"]["source_id"], "owner-comment-1")
        held = incidents_store.open_store(self.db)
        try:
            self.assertEqual(held.execute(
                "SELECT status FROM incidents WHERE id='INC-JSON'"
            ).fetchone()[0], "closed")
        finally:
            held.close()

    def test_another_close_on_the_carried_row_stays_already_closed(self):
        self.write_json_row(self.state)
        real = incidents._json_close

        def hooked(*args, **kwargs):
            row = real(*args, **kwargs)
            if not self.db.exists():
                migrate_from_json(self.db)
            return row

        with mock.patch.object(incidents, "_json_close", hooked):
            incidents.close(self.state, "INC-JSON", record="closed INC-JSON",
                            source_id="owner-comment-1", role="owner")
        # the store holds it closed by that record; another record is a second
        # close and says so
        with self.assertRaises(ValueError) as caught:
            incidents.close(self.state, "INC-JSON",
                            record="closed again INC-JSON",
                            source_id="owner-comment-2", role="owner")
        self.assertIn("already closed", str(caught.exception))


class JsonLockTest(IncidentCase):
    """Rule 4: with no store, one writer at a time holds the JSON file."""

    migrated = False

    def setUp(self):
        super().setUp()
        remove_store(self.db)

    def test_a_second_writer_is_refused_lock_held(self):
        with incidents._exclusive(self.state):
            with mock.patch.object(incidents, "LOCK_SECONDS", 0.05):
                with self.assertRaises(incidents_store.WriteRefused) as caught:
                    incidents.open_incident(self.state, lane="s1/x",
                                            target="a.txt", rules=["k"])
        self.assertEqual(caught.exception.code, "lock_held")
        self.assertFalse((self.state / "incidents.json").exists())

    def test_many_writers_at_once_keep_every_row(self):
        jobs = [("open", {"lane": "s1/l%d" % number,
                          "target": "hit-%d.txt" % number})
                for number in range(6)]
        for attempt in range(2):
            with self.subTest(attempt=attempt):
                for candidate in self.state.iterdir():
                    if candidate.name.startswith(("ready-", "incidents.json")):
                        candidate.unlink()
                results = self.run_children(jobs)
                self.assertTrue(all(one["ok"] for one in results), results)
                rows = self.json_rows()
                self.assertEqual(sorted(row["lane"] for row in rows),
                                 sorted(job[1]["lane"] for job in jobs), rows)

    CHILD = r'''
import json, os, sys, time
sys.path.insert(0, sys.argv[1])
state, extra, needed = sys.argv[2], sys.argv[3], int(sys.argv[4])
import incidents
open(os.path.join(state, "ready-%d" % os.getpid()), "w").close()
deadline = time.time() + 20
while time.time() < deadline:
    if len([name for name in os.listdir(state)
            if name.startswith("ready-")]) >= needed:
        break
    time.sleep(0.005)
payload = json.loads(extra)
try:
    row = incidents.open_incident(state, payload["lane"], payload["target"],
                                  ["openai-style-key"])
    print(json.dumps({"ok": True, "id": row["id"]}))
except BaseException as exc:
    print(json.dumps({"ok": False, "type": type(exc).__name__,
                      "text": str(exc)[:200]}))
'''

    def run_children(self, jobs):
        env = dict(os.environ, PYTHONDONTWRITEBYTECODE="1")
        running = []
        for mode, extra in jobs:
            running.append(subprocess.Popen(
                [sys.executable, "-B", "-c", self.CHILD, str(CORE),
                 str(self.state), json.dumps(extra), str(len(jobs))],
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                env=env))
        out = []
        for proc in running:
            stdout, stderr = proc.communicate(timeout=120)
            lines = [line for line in stdout.splitlines()
                     if line.strip().startswith("{")]
            out.append(json.loads(lines[-1]) if lines
                       else {"ok": None, "stderr": stderr[-400:]})
        return out


class OrphanTest(IncidentCase):
    """B1: an open row the store does not hold is an open incident."""

    def orphan(self, lane="s1/away", target=None, incident_id="INC-away",
               status="open", rows=None):
        """A store in force, and a row recorded beside it that the store lacks."""
        target = target or str(self.tmp / "away.jsonl")
        row = {"id": incident_id, "lane": lane, "session": "sid-1",
               "target": target, "rules": ["openai-style-key"],
               "status": status, "opened_at": "2026-12-21T00:00:00",
               "closed": None}
        if status == "closed":
            row["closed"] = {"at": "2026-12-21T01:00:00", "record": "r",
                             "source_id": "s", "role": "owner",
                             "channel": "possible"}
        path = self.state / "incidents.json"
        path.write_text(json.dumps({"schema": "bvh.incidents/v1",
                                    "incidents": [row] + list(rows or [])}),
                        encoding="utf-8")
        return row

    def test_an_orphan_is_an_open_incident_for_its_own_lane_only(self):
        orphan = self.orphan()
        self.assertEqual(self.incident_rows(), [])
        self.assertEqual([row["id"] for row in self.mod.open_incidents(self.state)],
                         [orphan["id"]])
        self.assertTrue(self.mod.lane_blocked(self.state, "s1/away"))
        self.assertFalse(self.mod.lane_blocked(self.state, "s1/clean"))
        with self.assertRaises(self.mod.LaneBlocked) as caught:
            self.mod.require_lane(self.state, "s1/away")
        self.assertIn("s1/away", str(caught.exception))
        self.mod.require_lane(self.state, "s1/ledger")
        with self.assertRaises(self.mod.CustodyRefused):
            self.mod.require_custody(self.state, lane="s1/away",
                                     target=self.tmp / "out")
        with self.assertRaises(self.mod.CustodyRefused):
            self.mod.require_custody(self.state, lane="s1/clean",
                                     target=orphan["target"])

    def test_a_writer_takes_the_orphan_over_with_its_own_id_and_event(self):
        orphan = self.orphan()
        self.assertEqual(self.incident_rows(), [])
        opened = self.mod.open_incident(self.state, lane="s1/clean",
                                        target="c.txt", rules=["k"])
        held = [row for row in self.incident_rows() if row["id"] == orphan["id"]]
        self.assertEqual(len(held), 1)
        self.assertEqual(held[0]["lane"], "s1/away")
        self.assertEqual(held[0]["opened_at"], orphan["opened_at"])
        events = [event["entity_id"] for event in self.incident_events()]
        self.assertIn(orphan["id"], events)
        self.assertIn(opened["id"], events)

    def test_a_close_of_an_orphan_works(self):
        orphan = self.orphan()
        closed = self.mod.close(self.state, orphan["id"],
                                record=f"closed {orphan['id']}",
                                source_id="owner-1", role="owner")
        self.assertEqual(closed["status"], "closed")
        self.assertEqual(closed["closed"]["source_id"], "owner-1")
        self.assertFalse(self.mod.lane_blocked(self.state, "s1/away"))
        self.assertEqual([row["status"] for row in self.incident_rows()],
                         ["closed"])

    def test_a_closed_row_the_store_lacks_changes_nothing(self):
        self.orphan(status="closed")
        self.assertEqual(self.incident_rows(), [])
        self.assertEqual(self.mod.open_incidents(self.state), [])
        self.assertFalse(self.mod.lane_blocked(self.state, "s1/away"))

    def test_no_json_file_is_no_orphans(self):
        self.assertFalse((self.state / "incidents.json").exists())
        self.assertEqual(self.mod.open_incidents(self.state), [])

    def test_an_orphan_on_a_pair_already_open_waits_for_that_one(self):
        target = str(self.tmp / "same.txt")
        survivor = self.mod.open_incident(self.state, lane="s1/pair",
                                          target=target, rules=["k"])
        self.orphan(lane="s1/pair", target=target, incident_id="INC-waiting")
        self.assertEqual(
            sorted(row["id"] for row in self.mod.open_incidents(self.state)),
            sorted([survivor["id"], "INC-waiting"]))
        # a writer leaves it alone while the store's own row is open
        self.mod.open_incident(self.state, lane="s1/other", target="o.txt",
                               rules=["k"])
        self.assertEqual(len(self.incident_rows()), 2)
        # and takes it over once that one is closed
        self.mod.close(self.state, survivor["id"],
                       record=f"closed {survivor['id']}", source_id="owner-1",
                       role="owner")
        self.mod.open_incident(self.state, lane="s1/other", target="o2.txt",
                               rules=["k"])
        self.assertEqual(len([row for row in self.incident_rows()
                              if row["id"] == "INC-waiting"]), 1)

    def test_a_malformed_json_names_the_file_as_the_cure(self):
        (self.state / "incidents.json").write_bytes(b'{"schema": ')
        with self.assertRaises(self.mod.StoreUnreadable) as caught:
            self.mod.open_incidents(self.state)
        self.assertIn("incidents.json", str(caught.exception))
        self.assertIn("cure", str(caught.exception))
        self.assertTrue(self.mod.lane_blocked(self.state, "s1/any"))
        with self.assertRaises(self.mod.LaneBlocked):
            self.mod.require_lane(self.state, "s1/any")
        with self.assertRaises(self.mod.CustodyRefused):
            self.mod.require_custody(self.state, lane="s1/any",
                                     target=self.tmp / "x")
        with self.assertRaises(self.mod.StoreUnreadable):
            self.mod.open_incident(self.state, lane="s1/any", target="a.txt",
                                   rules=["k"])

    def test_a_store_in_memory_has_no_orphans(self):
        conn = sqlite3.connect(":memory:")
        self.addCleanup(conn.close)
        self.assertEqual(incidents_store.orphans(conn), [])

    def test_a_takeover_between_the_two_looks_is_still_seen(self):
        """n4-1: the JSON first, then the store's rows and ids in one statement."""
        lane = "s1/raced"
        self.orphan(lane=lane, target=str(self.tmp / "t.txt"),
                    incident_id="INC-raced")
        real = incidents_store.json_rows
        state = {"done": False}

        def hooked(path):
            if not state["done"]:
                state["done"] = True
                # another writer takes the orphan over right now, before the
                # JSON is read: the store's own statement then holds the id
                incidents.open_incident(self.state, lane="s1/elsewhere",
                                        target="e.txt", rules=["k"])
            return real(path)

        with mock.patch.object(incidents_store, "json_rows", hooked):
            self.assertTrue(self.mod.lane_blocked(self.state, lane),
                            "the lane reads as free")

    def test_an_unknown_status_word_counts_as_open(self):
        for word in ("reopened", None, "OPEN", ""):
            with self.subTest(word=word):
                lane = "s1/word-%s" % str(word).replace("None", "none")
                self.orphan(lane=lane, status=word,
                            incident_id="INC-w-" + lane.split("/")[-1])
                self.assertTrue(self.mod.lane_blocked(self.state, lane), word)

    def test_an_orphan_without_a_lane_or_a_target_is_malformed(self):
        row = {"id": "INC-bad", "lane": None, "session": None, "target": "t.txt",
               "rules": ["k"], "status": "open",
               "opened_at": "2026-12-21T00:00:00", "closed": None}
        (self.state / "incidents.json").write_text(
            json.dumps({"schema": "bvh.incidents/v1", "incidents": [row]}),
            encoding="utf-8")
        with self.assertRaises(self.mod.StoreUnreadable) as caught:
            self.mod.open_incidents(self.state)
        self.assertIn("names no lane", str(caught.exception))
        self.assertIn("incidents.json", str(caught.exception))
        self.assertTrue(self.mod.lane_blocked(self.state, "s1/x"))
        with self.assertRaises(self.mod.StoreUnreadable):
            self.mod.open_incident(self.state, lane="s1/x", target="a.txt",
                                   rules=["k"])

    def test_one_bad_orphan_does_not_stop_another_lane(self):
        row = {"id": "INC-bad", "lane": "s1/bad", "session": None,
               "target": "a\udc80", "rules": ["k"], "status": "open",
               "opened_at": "2026-12-21T00:00:00", "closed": None}
        (self.state / "incidents.json").write_text(
            json.dumps({"schema": "bvh.incidents/v1", "incidents": [row]}),
            encoding="utf-8")
        self.assertTrue(self.mod.lane_blocked(self.state, "s1/bad"))
        opened = self.mod.open_incident(self.state, lane="s1/clean",
                                        target="c.txt", rules=["k"])
        self.assertTrue(self.mod.lane_blocked(self.state, "s1/clean"))
        self.assertEqual([one["id"] for one in self.incident_rows()
                          if one["id"] == opened["id"]], [opened["id"]])

    def test_two_rows_of_one_id_in_the_json_refuse(self):
        row = {"id": "INC-dup", "lane": "s1/a", "session": None,
               "target": "a.txt", "rules": ["k"], "status": "open",
               "opened_at": "2026-12-21T00:00:00", "closed": None}
        (self.state / "incidents.json").write_text(
            json.dumps({"schema": "bvh.incidents/v1",
                        "incidents": [row, dict(row, lane="s1/b")]}),
            encoding="utf-8")
        with self.assertRaises(self.mod.StoreUnreadable) as caught:
            self.mod.open_incidents(self.state)
        self.assertIn("two rows share the id", str(caught.exception))

    def test_a_json_store_with_another_schema_refuses(self):
        (self.state / "incidents.json").write_text(
            json.dumps({"schema": "other", "incidents": []}), encoding="utf-8")
        with self.assertRaises(self.mod.StoreUnreadable) as caught:
            self.mod.open_incidents(self.state)
        self.assertIn("schema", str(caught.exception))

    def test_a_json_open_row_without_its_opened_at_is_malformed(self):
        row = {"id": "INC-noat", "lane": "s1/a", "session": None,
               "target": "a.txt", "rules": ["k"], "status": "open",
               "closed": None}
        (self.state / "incidents.json").write_text(
            json.dumps({"schema": "bvh.incidents/v1", "incidents": [row]}),
            encoding="utf-8")
        with self.assertRaises(self.mod.StoreUnreadable) as caught:
            self.mod.open_incidents(self.state)
        self.assertIn("opened_at", str(caught.exception))

    def test_a_deeply_nested_json_is_malformed(self):
        (self.state / "incidents.json").write_text("[" * 200000,
                                                   encoding="utf-8")
        with self.assertRaises(self.mod.StoreUnreadable):
            self.mod.open_incidents(self.state)

    def test_closing_the_orphan_that_waits_names_the_one_to_close_first(self):
        target = str(self.tmp / "pair.txt")
        survivor = self.mod.open_incident(self.state, lane="s1/pair",
                                          target=target, rules=["k"])
        self.orphan(lane="s1/pair", target=target, incident_id="INC-later")
        with self.assertRaises(ValueError) as caught:
            self.mod.close(self.state, "INC-later",
                           record="closed INC-later", source_id="owner-1",
                           role="owner")
        self.assertIn(survivor["id"], str(caught.exception))
        self.assertIn("close", str(caught.exception))

    def test_a_surrogate_in_the_close_record_is_typed(self):
        incident = self.mod.open_incident(self.state, lane="s1/r",
                                          target="a.txt", rules=["k"])
        with self.assertRaises(self.mod.ItemRefused) as caught:
            self.mod.close(self.state, incident["id"],
                           record="done \udc80 " + incident["id"],
                           source_id="owner-1", role="owner")
        self.assertEqual(caught.exception.code, "incident_text_invalid")
        self.assertEqual([row["status"] for row in self.incident_rows()],
                         ["open"])

    def test_an_empty_or_missing_lane_or_target_is_refused_before_a_write(self):
        for lane, target in (("", "a.txt"), (None, "a.txt"), ("s1/x", ""),
                             ("s1/x", None), ("   ", "a.txt")):
            with self.subTest(lane=lane, target=target):
                with self.assertRaises(self.mod.ItemRefused) as caught:
                    self.mod.open_incident(self.state, lane=lane, target=target,
                                           rules=["k"])
                self.assertEqual(caught.exception.code,
                                 "incident_text_invalid")
                self.assertFalse((self.state / "incidents.json").exists())
                self.assertEqual(self.incident_rows(), [])

    def test_closing_an_open_row_the_store_cannot_hold_names_the_file(self):
        row = {"id": "INC-bad", "lane": "s1/bad", "session": None,
               "target": "a\udc80", "rules": ["k"], "status": "open",
               "opened_at": "2026-12-21T00:00:00", "closed": None}
        (self.state / "incidents.json").write_text(
            json.dumps({"schema": "bvh.incidents/v1", "incidents": [row]}),
            encoding="utf-8")
        with self.assertRaises(ValueError) as caught:
            self.mod.close(self.state, "INC-bad", record="closed INC-bad",
                           source_id="owner-1", role="owner")
        message = str(caught.exception)
        self.assertIn("incidents.json", message)
        self.assertIn("INC-bad", message)
        self.assertIn("cure", message)

    def test_a_close_this_call_made_in_the_json_is_success_when_the_store_returns(self):
        """The reviewer's r4.py part 3: the store comes back mid-close."""
        migrate_store(self.db)
        saved = {}
        for suffix in ("", "-wal", "-shm"):
            source = Path(str(self.db) + suffix)
            if source.exists():
                saved[suffix] = source.read_bytes()
                source.unlink()
        wire = self.transcript("w.txt", synthetic())
        hit = self.mod.scan_transcript(self.state, wire, lane="s1/r")
        self.assertFalse(self.db.exists())
        real = incidents._json_close

        def hooked(*args, **kwargs):
            closed = real(*args, **kwargs)
            for suffix, data in saved.items():
                Path(str(self.db) + suffix).write_bytes(data)
            return closed

        with mock.patch.object(incidents, "_json_close", hooked):
            closed = self.mod.close(self.state, hit["id"],
                                    record=f"closed {hit['id']}",
                                    source_id="owner-1", role="owner")
        self.assertEqual(closed["status"], "closed")
        self.assertEqual(closed["closed"]["source_id"], "owner-1")
        self.assertFalse(self.mod.lane_blocked(self.state, "s1/r"))

    def test_the_store_is_read_by_key_only(self):
        """One statement, a search by key: never a scan of the incidents table."""
        conn = self.store_conn()
        plan = [row[3] for row in conn.execute(
            "EXPLAIN QUERY PLAN " + incidents_store.LOOK_SQL,
            (json.dumps(["INC-1"]),))]
        self.assertTrue(plan, "no plan")
        bad = [line for line in plan if line.startswith("SCAN incidents")
               and "incidents_one_open_per_lane_target" not in line]
        self.assertEqual(bad, [], plan)
        self.assertTrue(any("SEARCH incidents USING" in line for line in plan),
                        plan)
        self.big_rows(conn, 40000)
        steps = {"n": 0}
        conn.set_progress_handler(
            lambda: steps.__setitem__("n", steps["n"] + 1), 100)
        try:
            list(conn.execute(incidents_store.LOOK_SQL, (json.dumps(["B7"]),)))
        finally:
            conn.set_progress_handler(None, 0)
        self.assertLess(steps["n"] * 100, 2000,
                        f"{steps['n'] * 100} steps on 40000 closed rows")

    def test_odd_ids_come_out_equal(self):
        """json_each hands an id back unchanged: NUL, non-ASCII, digits as text."""
        odd = ["a\u0000b", "\u00e9t\u00e9-\u4e2d\u6587", "0000000000000001"]
        conn = self.store_conn()
        conn.execute("BEGIN IMMEDIATE")
        for index, key in enumerate(odd):
            conn.execute(
                "INSERT INTO incidents(id, lane, target, rules, status, "
                "opened_at) VALUES(?, ?, 't', '[]', 'open', 't')",
                (key, "s1/odd-%d" % index))
        conn.execute("COMMIT")
        path = self.state / "incidents.json"
        path.write_text(json.dumps({"schema": "bvh.incidents/v1", "incidents": [
            {"id": key, "lane": "s1/odd-%d" % index, "session": None,
             "target": "t", "rules": ["k"], "status": "open",
             "opened_at": "2026-12-21T00:00:00", "closed": None}
            for index, key in enumerate(odd)]}), encoding="utf-8")
        listed = self.mod.open_incidents(self.state)
        self.assertEqual(sorted(row["id"] for row in listed), sorted(odd))
        # each is the store's own row, not an orphan of the same name
        self.assertEqual(len(listed), len(odd))

    def test_a_held_json_row_and_three_kinds_of_row_cost_the_same(self):
        """40,000 closed rows beside 3 JSON rows: one held, one orphan, one repeat."""
        conn = self.store_conn()
        self.big_rows(conn, 40000)
        conn.execute("INSERT INTO incidents(id, lane, target, rules, status, "
                     "opened_at) VALUES('OPEN-1', 's1/a', 't', '[]', 'open', "
                     "'t')")
        target = str(self.tmp / "w.txt")
        path = self.state / "incidents.json"
        held = {"id": "OPEN-1", "lane": "s1/a", "session": None,
                "target": target, "rules": ["k"], "status": "open",
                "opened_at": "2026-12-21T00:00:00", "closed": None}
        orphan = {"id": "INC-orphan", "lane": "s1/b", "session": None,
                  "target": target, "rules": ["k"], "status": "open",
                  "opened_at": "2026-12-21T00:00:00", "closed": None}
        repeat = {"id": "INC-row", "lane": "s1/c", "session": None,
                  "target": target, "rules": ["k"], "status": "open",
                  "opened_at": "2026-12-21T00:00:00", "closed": None,
                  "hit_id": "INC-repeat"}
        path.write_text(json.dumps({"schema": "bvh.incidents/v1",
                                    "incidents": [held, orphan, repeat]}),
                        encoding="utf-8")

        def steps(action):
            counts = {"n": 0}
            conn.set_progress_handler(
                lambda: counts.__setitem__("n", counts["n"] + 1), 100)
            try:
                action()
            finally:
                conn.set_progress_handler(None, 0)
            return counts["n"]

        self.assertLess(steps(lambda: incidents_store.orphans(conn)), 60)
        self.assertLess(steps(lambda: incidents_store.open_incidents(conn)), 60)
        self.assertLess(
            steps(lambda: self.mod.open_incident(self.state, lane="s1/d",
                                                 target="d.txt", rules=["k"])),
            200)
        self.assertLess(
            steps(lambda: self.mod.require_lane(self.state, "s1/clean")), 60)
        lanes = {row["lane"] for row in self.mod.open_incidents(self.state)}
        self.assertTrue({"s1/b", "s1/c"} <= lanes, lanes)

    def store_conn(self):
        conn = incidents_store.open_store(self.db)
        self.addCleanup(conn.close)
        return conn

    def big_rows(self, conn, count):
        conn.execute("BEGIN IMMEDIATE")
        conn.executemany(
            "INSERT INTO incidents(id, lane, target, rules, status, opened_at, "
            "closed_at, close_record, close_source_id) VALUES(?, 'closed', ?, "
            "'[]', 'closed', 't', 't', ?, 'C-1')",
            ((f"B{i}", f"t{i}", "record " * 120) for i in range(count)))
        conn.execute("COMMIT")

    def test_an_interrupt_passes_through_after_the_rollback(self):
        real = incidents_store.open_incident

        def interrupt(*args, **kwargs):
            raise KeyboardInterrupt

        with mock.patch.object(incidents_store, "open_incident", interrupt):
            with self.assertRaises(KeyboardInterrupt):
                self.mod.open_incident(self.state, lane="s1/i", target="a.txt",
                                       rules=["k"])
        self.assertEqual(self.incident_rows(), [])
        with mock.patch.object(incidents_store, "open_incident",
                               lambda *a, **k: (_ for _ in ()).throw(SystemExit(3))):
            with self.assertRaises(SystemExit):
                self.mod.open_incident(self.state, lane="s1/i", target="a.txt",
                                       rules=["k"])
        self.assertEqual(self.incident_rows(), [])


class RepeatHitTest(IncidentCase):
    """B1: a repeat hit while the store is away is a hit of its own.

    The sequence the review ran: hit, import, close, away, repeat hit, restore,
    close, away, repeat again — and two repeats in one absence.
    """

    def setUp(self):
        super().setUp()
        self.wire = self.tmp / "wire.jsonl"
        self.wire.write_text(synthetic("openai"), encoding="utf-8")

    def away(self):
        """The store is taken away: its files are kept aside and deleted."""
        self.saved = {}
        for suffix in ("", "-wal", "-shm"):
            source = Path(str(self.db) + suffix)
            if source.exists():
                self.saved[suffix] = source.read_bytes()
                source.unlink()

    def back(self):
        """The store comes back as it was: the files put back, no import at all."""
        for suffix, data in self.saved.items():
            Path(str(self.db) + suffix).write_bytes(data)

    def test_a_repeat_hit_while_the_store_is_away_survives_the_restore(self):
        # the JSON row exists first, is imported, and its incident is closed;
        # the repeat then merges into that same row while the store is away
        unmigrated_store(self.db)
        row = {"id": "INC-J", "lane": "s1/w", "session": None,
               "target": str(self.wire), "rules": ["openai-style-key"],
               "status": "open", "opened_at": "2026-12-21T00:00:00",
               "closed": None}
        (self.state / "incidents.json").write_text(
            json.dumps({"schema": "bvh.incidents/v1", "incidents": [row]}),
            encoding="utf-8")
        conn = incidents_store.open_store(self.db)
        try:
            incidents_migrate.import_json(conn)
        finally:
            conn.close()
        self.mod.close(self.state, "INC-J", record="closed INC-J",
                       source_id="owner-1", role="owner")
        self.away()
        self.wire.write_text(synthetic("github"), encoding="utf-8")
        repeat = self.mod.scan_transcript(self.state, self.wire, lane="s1/w")
        self.assertEqual(repeat["status"], "open")
        self.assertNotEqual(repeat["id"], "INC-J")
        self.assertEqual([one["id"] for one in self.json_rows()], ["INC-J"])
        self.assertEqual(self.json_rows()[0]["hit_id"], repeat["id"])
        self.back()
        self.assertTrue(self.mod.lane_blocked(self.state, "s1/w"),
                        "the repeat hit is forgotten")
        listed = self.mod.open_incidents(self.state, lane="s1/w")
        self.assertEqual([one["id"] for one in listed], [repeat["id"]])
        self.assertIn("github-token", listed[0]["rules"])
        self.assertIn("openai-style-key", listed[0]["rules"])
        # the hit is in the store under its own id once a writer runs
        self.mod.open_incident(self.state, lane="s1/clean", target="c.txt",
                               rules=["k"])
        self.assertEqual([one["id"] for one in self.incident_rows()
                          if one["id"] == repeat["id"]], [repeat["id"]])
        closed = self.mod.close(self.state, repeat["id"],
                                record=f"closed {repeat['id']}",
                                source_id="owner-2", role="owner")
        self.assertEqual(closed["status"], "closed")
        # and the row that carried it settles: nothing is left to take over
        conn = incidents_store.open_store(self.db)
        try:
            self.assertEqual(incidents_store.orphans(conn), [])
        finally:
            conn.close()

    def test_two_repeats_in_one_absence_leave_the_last_one(self):
        first = self.mod.scan_transcript(self.state, self.wire, lane="s1/w")
        self.mod.close(self.state, first["id"], record=f"closed {first['id']}",
                       source_id="owner-1", role="owner")
        self.away()
        self.wire.write_text(synthetic("github"), encoding="utf-8")
        one = self.mod.scan_transcript(self.state, self.wire, lane="s1/w")
        self.wire.write_text(synthetic("openai"), encoding="utf-8")
        two = self.mod.scan_transcript(self.state, self.wire, lane="s1/w")
        self.assertNotEqual(one["id"], two["id"])
        self.back()
        listed = self.mod.open_incidents(self.state, lane="s1/w")
        # the row keeps the incident the first repeat made and carries the later
        # hit's id: the later id is the one the hit is found and closed by
        self.assertEqual([row["id"] for row in listed], [two["id"]])
        self.assertIn("github-token", listed[0]["rules"])
        self.assertIn("openai-style-key", listed[0]["rules"])

    def test_a_repeat_on_a_pair_the_store_holds_open_keeps_the_rules(self):
        unmigrated_store(self.db)
        row = {"id": "INC-open", "lane": "s1/o", "session": None,
               "target": str(self.wire), "rules": ["openai-style-key"],
               "status": "open", "opened_at": "2026-12-21T00:00:00",
               "closed": None}
        (self.state / "incidents.json").write_text(
            json.dumps({"schema": "bvh.incidents/v1", "incidents": [row]}),
            encoding="utf-8")
        conn = incidents_store.open_store(self.db)
        try:
            incidents_migrate.import_json(conn)
        finally:
            conn.close()
        self.away()
        self.wire.write_text(synthetic("github"), encoding="utf-8")
        self.mod.scan_transcript(self.state, self.wire, lane="s1/o")
        self.back()
        rules = self.mod.open_incidents(self.state, lane="s1/o")[0]["rules"]
        self.assertEqual(rules, ["openai-style-key"], "the store's own row")
        # the takeover adds the rule the store's own row lacks
        self.mod.open_incident(self.state, lane="s1/clean", target="c.txt",
                               rules=["k"])
        rules = [row for row in self.mod.open_incidents(self.state,
                                                        lane="s1/o")][0]["rules"]
        self.assertIn("github-token", rules)
        self.assertIn("openai-style-key", rules)
        self.assertEqual([row["id"] for row in self.incident_rows()
                          if row["id"] == "INC-open"], ["INC-open"])

    def test_an_import_then_a_close_leaves_no_orphan(self):
        unmigrated_store(self.db)
        first = self.mod.scan_transcript(self.state, self.wire, lane="s1/n")
        migrate_from_json(self.db)
        self.mod.close(self.state, first["id"], record=f"closed {first['id']}",
                       source_id="owner-1", role="owner")
        conn = incidents_store.open_store(self.db)
        try:
            self.assertEqual(incidents_store.orphans(conn), [])
            self.assertFalse(incidents_store.lane_blocked(conn, "s1/n"))
        finally:
            conn.close()


class NoSecretTextTest(IncidentCase):
    """The record is the rule, the path and the position — never the text."""

    def test_the_secret_is_in_neither_the_store_nor_its_events_nor_the_json(self):
        key = synthetic()
        wire = self.tmp / "wire.jsonl"
        wire.write_text('{"role":"assistant","text":"' + key + '"}\n',
                        encoding="utf-8")
        incident = self.mod.scan_transcript(self.state, wire, lane="s1/ledger")
        self.mod.close(self.state, incident["id"],
                       record=f"rotated the credential, {incident['id']}",
                       source_id="owner-comment-9", role="owner")
        blobs = json.dumps(self.incident_rows()) + json.dumps(
            self.incident_events())
        for name in ("control.db", "control.db-wal"):
            path = self.state / name
            if path.exists():
                blobs += path.read_bytes().decode("latin-1")
        self.assertNotIn(key, blobs)
        self.assertNotIn(key[4:], blobs)

    def test_the_unmigrated_json_holds_no_secret_text(self):
        unmigrated_store(self.db)
        key = synthetic()
        wire = self.tmp / "wire.jsonl"
        wire.write_text('{"role":"assistant","text":"' + key + '"}\n',
                        encoding="utf-8")
        incident = self.mod.scan_transcript(self.state, wire, lane="s1/ledger")
        self.assertEqual([row["id"] for row in self.json_rows()],
                         [incident["id"]])
        blob = (self.state / "incidents.json").read_text(encoding="utf-8")
        self.assertNotIn(key, blob)
        self.assertNotIn(key[4:], blob)


class SurvivedMutantTest(IncidentCase):
    """N1: the three rules the review's mutations showed no test for."""

    def test_the_json_store_merges_a_new_rule_and_keeps_the_hit_id(self):
        unmigrated_store(self.db)
        first = self.mod.open_incident(self.state, lane="s1/j",
                                       target="j.txt", rules=["one"])
        second = self.mod.open_incident(self.state, lane="s1/j",
                                        target="j.txt", rules=["two"])
        self.assertNotEqual(first["id"], second["id"])
        self.assertEqual(len(self.json_rows()), 1)
        row = self.json_rows()[0]
        self.assertEqual(row["id"], first["id"], "the row keeps its own id")
        self.assertEqual(row["rules"], ["one", "two"])
        self.assertEqual(row["hit_id"], second["id"])
        self.assertNotIn("last_hit_at", row)

    def test_two_spellings_of_one_target_are_one_incident(self):
        target = self.tmp / "dir" / "a.txt"
        first = self.mod.open_incident(self.state, lane="s1/same",
                                       target=str(target), rules=["k"])
        second = self.mod.open_incident(
            self.state, lane="s1/same",
            target=os.path.join(str(self.tmp), "dir", ".", "a.txt"),
            rules=["k"])
        self.assertEqual(first["id"], second["id"])
        self.assertEqual(len(self.incident_rows()), 1)
        with self.assertRaises(self.mod.CustodyRefused):
            self.mod.require_custody(self.state, lane="s1/other",
                                     target=first["target"])

    def test_the_unmigrated_json_write_holds_the_file_lock(self):
        unmigrated_store(self.db)
        with incidents._exclusive(self.state):
            with mock.patch.object(incidents, "LOCK_SECONDS", 0.05):
                with self.assertRaises(incidents_store.WriteRefused) as caught:
                    self.mod.open_incident(self.state, lane="s1/x",
                                           target="a.txt", rules=["k"])
        self.assertEqual(caught.exception.code, "lock_held")
        self.assertFalse((self.state / "incidents.json").exists())


class JsonFileTest(IncidentCase):
    """N2: the JSON file's own failures are typed, and its replace is retried."""

    migrated = False

    def setUp(self):
        super().setUp()
        remove_store(self.db)

    def test_a_sharing_error_on_replace_is_retried(self):
        real = os.replace
        calls = {"n": 0}

        def flaky(source, target):
            calls["n"] += 1
            if calls["n"] == 1:
                raise PermissionError("a reader holds the file")
            return real(source, target)

        with mock.patch.object(incidents.os, "replace", flaky):
            row = self.mod.open_incident(self.state, lane="s1/r",
                                         target="a.txt", rules=["k"])
        self.assertGreaterEqual(calls["n"], 2)
        self.assertEqual([one["id"] for one in self.json_rows()], [row["id"]])
        self.assertFalse((self.state / "incidents.json.tmp").exists())

    def test_a_replace_that_never_succeeds_is_a_typed_refusal(self):
        def stuck(source, target):
            raise PermissionError("a reader holds the file")

        with mock.patch.object(incidents.os, "replace", stuck):
            with self.assertRaises(self.mod.StoreUnreadable) as caught:
                self.mod.open_incident(self.state, lane="s1/r",
                                       target="a.txt", rules=["k"])
        self.assertIn("incidents.json", str(caught.exception))
        self.assertEqual(self.json_rows(), [])
        self.assertFalse((self.state / "incidents.json.tmp").exists())

    def test_a_non_utf8_json_is_typed(self):
        (self.state / "incidents.json").write_bytes(b'{"schema": "\xff\xfe"}')
        with self.assertRaises(self.mod.StoreUnreadable):
            self.mod.open_incident(self.state, lane="s1/r", target="a.txt",
                                   rules=["k"])

    def test_a_row_that_is_no_object_is_typed(self):
        (self.state / "incidents.json").write_text(
            '{"schema": "bvh.incidents/v1", "incidents": ["x"]}',
            encoding="utf-8")
        with self.assertRaises(self.mod.StoreUnreadable):
            self.mod.open_incident(self.state, lane="s1/r", target="a.txt",
                                   rules=["k"])

    def test_a_state_dir_that_is_a_file_is_typed(self):
        path = self.tmp / "not-a-folder"
        path.write_text("x", encoding="utf-8")
        with self.assertRaises(self.mod.StoreUnreadable):
            self.mod.open_incident(path, lane="s1/r", target="a.txt",
                                   rules=["k"])


class TextTest(IncidentCase):
    """N3 and N4: text no store can hold, and where a written row is named."""

    def test_a_lone_surrogate_is_refused_before_anything_is_written(self):
        cases = [("migrated", lambda: None),
                 ("unmigrated", lambda: unmigrated_store(self.db)),
                 ("none", lambda: remove_store(self.db))]
        for label, setup in cases:
            with self.subTest(marker=label):
                migrate_store(self.db)
                setup()
                for lane, target in (("l\udc80", "a.txt"), ("l", "a\udc80.txt")):
                    with self.assertRaises(self.mod.ItemRefused) as caught:
                        self.mod.open_incident(self.state, lane=lane,
                                               target=target, rules=["k"])
                    self.assertEqual(caught.exception.code,
                                     "incident_text_invalid")
                self.assertFalse((self.state / "incidents.json").exists())
                if self.db.exists():
                    self.assertEqual(self.incident_rows(), [])

    def test_a_surrogate_lane_refuses_a_scan_too(self):
        wire = self.tmp / "wire.jsonl"
        wire.write_text(synthetic(), encoding="utf-8")
        with self.assertRaises(self.mod.ItemRefused):
            self.mod.scan_transcript(self.state, wire, lane="l\udc80")
        self.assertEqual(self.incident_rows(), [])

    def test_a_refusal_after_the_json_row_says_where_the_row_is(self):
        remove_store(self.db)
        real = incidents._json_open

        def hooked(*args, **kwargs):
            row = real(*args, **kwargs)
            self.db.write_bytes(b"not a database" * 20)
            return row

        with mock.patch.object(incidents, "_json_open", hooked):
            with self.assertRaises(self.mod.StoreUnreadable) as caught:
                incidents.open_incident(self.state, lane="s1/n",
                                        target="a.txt", rules=["k"])
        self.assertIn("incidents.json", str(caught.exception))
        self.assertIn("recorded", str(caught.exception))
        self.assertEqual(len(self.json_rows()), 1)


class RulesAndEventTest(IncidentCase):
    """N6 and N9: a plain-text rule, and an event only for a change."""

    def test_a_plain_text_rules_value_comes_back_as_one_item(self):
        conn = incidents_store.open_store(self.db)
        try:
            conn.execute(
                "INSERT INTO incidents(id, lane, target, rules, status, "
                "opened_at) VALUES('INC-t', 's1/t', 't.txt', 'aws', 'open', "
                "'2026-12-24T00:00:00')")
        finally:
            conn.close()
        rows = self.mod.open_incidents(self.state, lane="s1/t")
        self.assertEqual(rows[0]["rules"], ["aws"])

    def test_a_repeat_open_that_changes_nothing_writes_no_event(self):
        first = self.mod.open_incident(self.state, lane="s1/e", target="e.txt",
                                       rules=["one"])
        self.mod.open_incident(self.state, lane="s1/e", target="e.txt",
                               rules=["one"])
        self.assertEqual(len(self.incident_events()), 1)
        self.mod.open_incident(self.state, lane="s1/e", target="e.txt",
                               rules=["two"])
        events = self.incident_events()
        self.assertEqual(len(events), 2)
        self.assertIn("two", json.dumps(events[-1]["payload"]))
        self.assertEqual(first["id"], events[-1]["entity_id"])


if __name__ == "__main__":
    unittest.main()
