"""OPS-1's three operator verbs: backup now, restore with the drill, settle.

The restore is the plan's 3.4 drill (R11): restore a backup older than a remote
write, then show that the resume finds the deviation, that nothing is posted
blind, and that only the explicit act (`accept_restore`) sets it aside. The
settle is the way out when the governor's own lookup cannot be asked for: it
runs the shipped settle over a **recorded** lookup and makes no live call.
"""
import hashlib
import json
import sys
import tempfile
import unittest
from datetime import datetime
from pathlib import Path

from _support import REPO_ROOT, import_package, run_module

import_package()
sys.path.insert(0, str(REPO_ROOT / "core"))
sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(REPO_ROOT / "packages" / "arguspilot" / "gov"))
import anchor  # noqa: E402
import backup  # noqa: E402
import backups  # noqa: E402
import interfaces as ifc  # noqa: E402
import ledger as ledger_module  # noqa: E402
import ops  # noqa: E402
import outbound_gate  # noqa: E402
import remote_writes  # noqa: E402
import incidents  # noqa: E402
import incidents_migrate  # noqa: E402
import lease_store  # noqa: E402
import resume  # noqa: E402
import state_schema  # noqa: E402
import state_service  # noqa: E402

STEPS = ("PLAN_PUBLISHED", "PLAN_VERIFIED", "CODING")


def store_with(root, ticket="TIKE-1", at="2026-12-25T09:00:00"):
    ledger = ledger_module.Ledger.create(root / "control.db")
    conn = ledger.connection()
    incidents_migrate.import_no_source(conn, actor="fixture-owner",
                                       source_id="ops-restore",
                                       role=incidents.ROLE_OWNER)
    ledger.create_ticket(conn, ticket, "a fixture ticket", at=at)
    for step in STEPS:
        ledger.advance_ticket(conn, ticket, step,
                              ledger.current_revision(conn, "ticket", ticket),
                              at=at)
    return ledger


class Tracker:
    """A comment list that answers and accepts a comment, in memory."""

    def __init__(self):
        self.rows = []

    def read_comments(self, issue):
        return list(self.rows)

    def comment(self, issue, body, key):
        row = ifc.Comment(comment_id="c-%d" % (len(self.rows) + 1),
                          author_id="governor", at="2026-12-25T09:30:00",
                          body=body, key=key)
        self.rows.append(row)
        return row


class Base(unittest.TestCase):
    def setUp(self):
        self.holder = tempfile.TemporaryDirectory(prefix="ops-br-")
        self.addCleanup(self.holder.cleanup)
        self.root = Path(self.holder.name) / "state"
        self.root.mkdir()

    def backup(self, at="2026-12-25T10:00:00"):
        answer = ops.backup_now(self.root, now=at)
        return Path(answer["backup"]["path"]), answer["backup"]

    def events(self):
        ledger = ledger_module.Ledger.open(self.root / "control.db")
        try:
            return ledger.chain_head(ledger.connection())
        finally:
            ledger.close()


class BackupNow(Base):
    def test_a_backup_is_taken_and_recorded_beside_itself(self):
        ledger = store_with(self.root)
        ledger.close()
        path, info = self.backup()
        self.assertEqual(info["state"], backups.TAKEN, info)
        self.assertTrue(path.is_file())
        self.assertTrue(Path(str(path) + ".record.json").is_file())
        self.assertEqual(info["bytes"], path.stat().st_size)
        self.assertEqual(info["sha256"],
                         hashlib.sha256(path.read_bytes()).hexdigest())

    def test_a_second_backup_gets_its_own_destination(self):
        ledger = store_with(self.root)
        ledger.close()
        first, _ = self.backup("2026-12-25T10:00:00")
        second, _ = self.backup("2026-12-25T10:05:00")
        self.assertNotEqual(first, second)
        self.assertTrue(first.is_file() and second.is_file())

    def test_a_store_that_is_not_there_is_named(self):
        with self.assertRaises(ops.OpsRefused) as caught:
            ops.backup_now(self.root)
        self.assertEqual(caught.exception.code, "store_missing")


class Restore(Base):
    def test_the_store_is_replaced_and_the_drill_is_written(self):
        ledger = store_with(self.root)
        path, info = self.backup()
        before = self.events()
        conn = ledger.connection()
        ledger.create_ticket(conn, "TIKE-2", "later", at="2026-12-25T11:00:00")
        ledger.close()
        self.assertGreater(self.events()[0], before[0])
        answer = ops.restore(self.root, backup=path, replace=True,
                            drill_id="drill-1", now="2026-12-25T12:00:00")
        self.assertEqual(answer["drill"]["outcome"], "passed")
        after = self.events()
        # the drill row is in the copy, so the chain is the copy's plus the drill
        self.assertEqual(after[0], info["events"] + 1)
        ledger = ledger_module.Ledger.open(self.root / "control.db")
        try:
            row = ledger.connection().execute(
                "SELECT id, outcome FROM restore_drills").fetchone()
        finally:
            ledger.close()
        self.assertEqual(row["id"], "drill-1")
        self.assertEqual(row["outcome"], "passed")

    def test_a_governor_holding_the_store_refuses_the_restore(self):
        ledger = store_with(self.root)
        path, _info = self.backup()
        ledger.close()
        before = (self.root / "control.db").read_bytes()
        state_service.write_snapshot(
            self.root, {}, 3, at=datetime.now().strftime("%Y-%m-%dT%H:%M:%S"))
        with self.assertRaises(ops.OpsRefused) as caught:
            ops.restore(self.root, backup=path, replace=True)
        self.assertEqual(caught.exception.code, "lock_held")
        self.assertEqual((self.root / "control.db").read_bytes(), before)

    def test_a_damaged_backup_is_refused_and_the_store_is_untouched(self):
        ledger = store_with(self.root)
        path, _info = self.backup()
        ledger.create_ticket(ledger.connection(), "TIKE-3", "later",
                             at="2026-12-25T11:00:00")
        ledger.close()
        before = hashlib.sha256((self.root / "control.db").read_bytes()).hexdigest()
        body = bytearray(path.read_bytes())
        body[len(body) // 2] ^= 0xFF
        path.write_bytes(bytes(body))
        with self.assertRaises(ops.OpsRefused) as caught:
            ops.restore(self.root, backup=path, replace=True)
        self.assertEqual(caught.exception.code, "backup_altered")
        after = hashlib.sha256((self.root / "control.db").read_bytes()).hexdigest()
        self.assertEqual(after, before)

    def test_a_backup_without_its_record_is_refused(self):
        ledger = store_with(self.root)
        path, _info = self.backup()
        ledger.close()
        Path(str(path) + ".record.json").unlink()
        with self.assertRaises(ops.OpsRefused) as caught:
            ops.restore(self.root, backup=path, replace=True)
        self.assertEqual(caught.exception.code, "record_missing")

    def test_a_store_already_there_needs_the_replace_act(self):
        ledger = store_with(self.root)
        path, _info = self.backup()
        ledger.close()
        with self.assertRaises(ops.OpsRefused) as caught:
            ops.restore(self.root, backup=path)
        self.assertEqual(caught.exception.code, "schema_refused")

    def test_the_cli_restores_and_exits_zero(self):
        ledger = store_with(self.root)
        path, _info = self.backup()
        ledger.close()
        done = run_module("ops.py", "restore", "--state", str(self.root),
                          "--backup", str(path), "--replace",
                          "--drill-id", "drill-cli")
        self.assertEqual(done.returncode, 0, done.stderr + done.stdout)
        self.assertEqual(json.loads(done.stdout)["drill"]["outcome"], "passed")


class AcceptRestore(Base):
    def test_accept_without_a_withheld_post_is_named(self):
        ledger = store_with(self.root)
        ledger.close()
        with tempfile.TemporaryDirectory(prefix="ops-acc-") as scratch:
            done = run_module("ops.py", "accept-restore", "--state",
                              str(self.root), "--actor", "owner",
                              "--reason", "a fixture reason")
        self.assertEqual(done.returncode, 1)
        self.assertEqual(json.loads(done.stdout)["code"], "anchor_missing")

    def test_the_drill_restores_an_older_backup_and_the_act_sets_it_aside(self):
        ledger = store_with(self.root)
        path, info = self.backup("2026-12-25T10:00:00")
        tracker = Tracker()
        first = anchor.post(ledger, tracker, "TIKE-1", at="2026-12-25T10:10:00",
                            author="governor")
        self.assertEqual(first.state, "confirmed")
        ledger.create_ticket(ledger.connection(), "TIKE-9", "a remote write",
                             at="2026-12-25T10:20:00")
        ledger.close()
        # the backup is older than the tracker's anchor comment
        answer = ops.restore(self.root, backup=path, replace=True,
                            drill_id="drill-2", now="2026-12-25T10:30:00")
        self.assertEqual(answer["drill"]["outcome"], "passed")
        ledger = ledger_module.Ledger.open(self.root / "control.db")
        try:
            self.assertEqual(resume.restore_state(ledger.connection())["state"],
                             "unaccepted")
            second = anchor.post(ledger, tracker, "TIKE-1",
                                 at="2026-12-25T10:40:00", author="governor")
        finally:
            ledger.close()
        self.assertEqual(second.state, "withheld")
        self.assertTrue(second.deviations)
        taken = ops.accept_restore(self.root, actor="owner",
                                   reason="the drill's own act",
                                   now="2026-12-25T10:50:00")
        self.assertTrue(taken["acceptance"])
        self.assertFalse(taken["actor_proven"])
        self.assertIn("stated, not proven", taken["why"])
        ledger = ledger_module.Ledger.open(self.root / "control.db")
        try:
            self.assertEqual(resume.restore_state(ledger.connection())["state"],
                             "accepted")
            rows = ledger.connection().execute(
                "SELECT COUNT(*) FROM events WHERE entity_type="
                "'anchor_acceptance'").fetchone()[0]
            unproven = ledger.connection().execute(
                "SELECT payload FROM events WHERE entity_type="
                "'acceptance_unproven'").fetchone()
            actor = json.loads(unproven["payload"])["actor"] if unproven else None
        finally:
            ledger.close()
        self.assertEqual(rows, 1)
        self.assertEqual(actor, "owner")


POLICY = {"scan": "secret-engine/v1", "fail_closed": True}


class _Remote:
    """A tracker that holds its comments in memory and reads them back."""

    def __init__(self):
        self.rows = []

    def comment(self, key, body, intent_key):
        row = ifc.Comment(comment_id="c-%d" % (len(self.rows) + 1),
                          author_id="bot", at="", body=body, key=intent_key)
        self.rows.append(row)
        return row

    def read_comments(self, key):
        return list(self.rows)

    def lookup_by_key(self, intent_key):
        # the write landed and the search cannot say so: the row stays in doubt
        raise RuntimeError("the tracker timed out")

    def read_ticket(self, key):
        return ifc.TicketView(key=key, state="CODING", revision=0)


def write_intent(root, target="TIKE-1"):
    """One OUTCOME_UNKNOWN row, written by the shipped writer (the reply is lost)."""
    conn = state_schema.open_control(root / "control.db", create=False)
    gate = outbound_gate.OutboundGate(conn=conn, lane="lane-a", policy=POLICY)
    leases = lease_store.LeaseStore(root / "control.db")
    writer = remote_writes.RemoteWriter(
        root / "control.db", lane="lane-a", policy=POLICY, repo="example/name",
        settle_seconds=120, gate=gate, lease_store=leases)
    remote = _Remote()

    def call(gated, intent_key):
        gated.comment(target, remote_writes.body_with_key("a fixture body",
                                                         intent_key),
                      intent_key)
        raise RuntimeError("the reply was lost")

    try:
        outcome = writer.send(gate.gated_tracker(remote), call, kind="comment",
                              target=target, body="a fixture body",
                              ttl_seconds=60)
    finally:
        writer.close()
        leases.close()
        conn.close()
    return outcome, remote


class Settle(Base):
    def test_nothing_to_settle_is_an_honest_answer(self):
        ledger = store_with(self.root)
        ledger.close()
        answer = ops.settle(self.root)
        self.assertEqual(answer["open"], 0)
        self.assertEqual(answer["settled"], [])

    def test_an_open_row_without_a_lookup_names_the_governor(self):
        ledger = store_with(self.root)
        ledger.close()
        write_intent(self.root)
        with self.assertRaises(ops.OpsRefused) as caught:
            ops.settle(self.root)
        self.assertEqual(caught.exception.code, "lookup_required")
        self.assertIn("governor", caught.exception.detail)

    def test_a_recorded_lookup_settles_the_row_without_a_live_call(self):
        ledger = store_with(self.root)
        ledger.close()
        intent = write_intent(self.root)[0].intent
        lookup = self.root / "lookup.json"
        lookup.write_text(json.dumps({
            "schema": ops.LOOKUP_SCHEMA, "read_at": "2026-12-25T11:00:00",
            "objects": {intent.key: {"found": True, "key": intent.key,
                                    "remote_id": "c-1", "kind": "comment",
                                    "body_hash": intent.body_hash}},
            "comments": {"TIKE-1": [{"comment_id": "c-1",
                                     "author_id": "bot", "at": "",
                                     "body": "a fixture body",
                                     "key": intent.key}]},
            "tickets": {"TIKE-1": {"state": "CODING", "revision": 0}}}),
            encoding="utf-8")
        answer = ops.settle(self.root, lookup=lookup)
        self.assertEqual(answer["open"], 1)
        self.assertEqual(answer["settled"][0]["state"], "CONFIRMED",
                         answer)
        self.assertEqual(answer["settled"][0]["why"], "landed and confirmed")
        self.assertEqual(answer["lookup"]["by"], "operator lookup")
        self.assertEqual(answer["lookup"]["sha256"],
                         hashlib.sha256(lookup.read_bytes()).hexdigest())
        self.assertEqual(answer["still_open"], 0)
        self.assertEqual(ops.settle(self.root)["open"], 0)

    def test_a_lookup_of_the_wrong_shape_is_one_refusal(self):
        ledger = store_with(self.root)
        ledger.close()
        write_intent(self.root)
        broken = self.root / "lookup.json"
        broken.write_text("[]", encoding="utf-8")
        with self.assertRaises(ops.OpsRefused) as caught:
            ops.settle(self.root, lookup=broken)
        self.assertEqual(caught.exception.code, "lookup_shape")


def row_state(root):
    conn = state_schema.open_control(root / "control.db", create=False)
    try:
        rows = conn.execute("SELECT state FROM remote_write_intents").fetchall()
        return [one["state"] for one in rows]
    finally:
        conn.close()


def lookup_file(root, body, name="lookup.json"):
    path = root / name
    path.write_text(json.dumps(dict({"schema": ops.LOOKUP_SCHEMA}, **body)),
                    encoding="utf-8")
    return path


class ConfirmOnly(Base):
    """The lead's point 1: this verb can only confirm, never free a row."""

    def test_a_key_the_file_has_no_answer_for_is_named_and_the_row_is_open(self):
        ledger = store_with(self.root)
        ledger.close()
        intent = write_intent(self.root)[0].intent
        lookup = lookup_file(self.root, {
            "objects": {}, "tickets": {},
            "comments": {"TIKE-1": [{"comment_id": "c-1",
                                     "author_id": "bot", "at": "",
                                     "body": "a fixture body",
                                     "key": intent.key}]}})
        done = run_module("ops.py", "settle", "--state", str(self.root),
                          "--lookup", str(lookup))
        self.assertEqual(done.returncode, 1, done.stdout)
        answer = json.loads(done.stdout)
        self.assertEqual(answer["still_open"], 1)
        self.assertEqual(answer["settled"][0]["lookup"], "no answer")
        self.assertIn("no answer for this key", answer["settled"][0]["note"])
        self.assertIn("in doubt", answer["settled"][0]["why"])
        self.assertFalse(answer["settled"][0]["frees_resend"])
        self.assertEqual(row_state(self.root), ["OUTCOME_UNKNOWN"])

    def test_found_false_leaves_the_row_open_with_its_own_reason(self):
        ledger = store_with(self.root)
        ledger.close()
        intent = write_intent(self.root)[0].intent
        lookup = lookup_file(self.root, {
            "objects": {intent.key: {"found": False}}, "tickets": {},
            "comments": {"TIKE-1": [{"comment_id": "c-1",
                                     "author_id": "bot", "at": "",
                                     "body": "a fixture body",
                                     "key": intent.key}]}})
        done = run_module("ops.py", "settle", "--state", str(self.root),
                          "--lookup", str(lookup))
        self.assertEqual(done.returncode, 1, done.stdout)
        answer = json.loads(done.stdout)
        self.assertEqual(answer["settled"][0]["lookup"], "absent")
        self.assertIn("operator lookup says absent",
                      answer["settled"][0]["note"])
        self.assertIn("only the governor's own lookup",
                      answer["settled"][0]["note"])
        self.assertFalse(answer["settled"][0]["frees_resend"])
        self.assertEqual(row_state(self.root), ["OUTCOME_UNKNOWN"])

    def test_a_lookup_that_says_absent_does_not_licence_the_next_send(self):
        """The lead's Q4: the file alone never writes; the send finds the row open."""
        ledger = store_with(self.root)
        ledger.close()
        outcome, remote = write_intent(self.root)
        intent = outcome.intent
        self.assertEqual(len(remote.rows), 1)
        lookup = lookup_file(self.root, {
            "objects": {intent.key: {"found": False}}, "tickets": {},
            "comments": {"TIKE-1": [{"comment_id": "c-1", "author_id": "bot",
                                     "at": "", "body": "a fixture body",
                                     "key": intent.key}]}})
        done = run_module("ops.py", "settle", "--state", str(self.root),
                          "--lookup", str(lookup))
        self.assertEqual(done.returncode, 1, done.stdout)
        self.assertEqual(row_state(self.root), ["OUTCOME_UNKNOWN"])
        # the next send of the same key: the row is still OUTCOME_UNKNOWN, so the
        # writer looks the key up itself. Its own lookup cannot say (the tracker
        # times out), so nothing is written — never on the file's word.
        conn = state_schema.open_control(self.root / "control.db", create=False)
        gate = outbound_gate.OutboundGate(conn=conn, lane="lane-a",
                                          policy=POLICY)
        leases = lease_store.LeaseStore(self.root / "control.db")
        writer = remote_writes.RemoteWriter(
            self.root / "control.db", lane="lane-a", policy=POLICY,
            repo="example/name", settle_seconds=120, gate=gate,
            lease_store=leases)
        sends = []
        try:
            again = writer.send(
                gate.gated_tracker(remote),
                lambda gated, key: sends.append(key),
                kind="comment", target="TIKE-1", body="a fixture body",
                key=intent.key, ttl_seconds=60)
        finally:
            writer.close()
            leases.close()
            conn.close()
        self.assertEqual(sends, [])
        self.assertIn("doubt", again.why)
        self.assertEqual(len(remote.rows), 1)
        self.assertEqual(row_state(self.root), ["OUTCOME_UNKNOWN"])

    def test_a_confirmed_row_is_never_sent_twice(self):
        ledger = store_with(self.root)
        ledger.close()
        outcome, remote = write_intent(self.root)
        intent = outcome.intent
        self.assertEqual(len(remote.rows), 1)
        lookup = lookup_file(self.root, {
            "objects": {intent.key: {"found": True, "key": intent.key,
                                     "remote_id": "c-1", "kind": "comment",
                                     "body_hash": intent.body_hash}},
            "comments": {"TIKE-1": [{"comment_id": "c-1", "author_id": "bot",
                                     "at": "", "body": "a fixture body",
                                     "key": intent.key}]},
            "tickets": {}})
        done = run_module("ops.py", "settle", "--state", str(self.root),
                          "--lookup", str(lookup))
        self.assertEqual(done.returncode, 0, done.stdout)
        self.assertEqual(row_state(self.root), ["CONFIRMED"])
        # the same key again, through the shipped writer: nothing is sent
        conn = state_schema.open_control(self.root / "control.db", create=False)
        gate = outbound_gate.OutboundGate(conn=conn, lane="lane-a",
                                          policy=POLICY)
        leases = lease_store.LeaseStore(self.root / "control.db")
        writer = remote_writes.RemoteWriter(
            self.root / "control.db", lane="lane-a", policy=POLICY,
            repo="example/name", settle_seconds=120, gate=gate,
            lease_store=leases)
        sends = []
        try:
            again = writer.send(
                gate.gated_tracker(remote),
                lambda gated, key: sends.append(key),
                kind="comment", target="TIKE-1", body="a fixture body",
                key=intent.key, ttl_seconds=60)
        finally:
            writer.close()
            leases.close()
            conn.close()
        self.assertEqual(sends, [])
        self.assertEqual(again.why, "already confirmed; the stored result")
        self.assertEqual(len(remote.rows), 1)
        self.assertEqual(row_state(self.root), ["CONFIRMED"])


class Reconcile(Base):
    def test_reconcile_says_what_it_did_not_settle(self):
        ledger = store_with(self.root)
        ledger.close()
        write_intent(self.root)
        answer = ops.reconcile(self.root)
        self.assertEqual(answer["not_settled"]["rows"], 1)
        self.assertIn("governor", answer["not_settled"]["why"])
        self.assertEqual(answer["intents"]["state"], "not_given")

    def test_reconcile_with_a_lookup_settles_through_the_same_path(self):
        ledger = store_with(self.root)
        ledger.close()
        intent = write_intent(self.root)[0].intent
        lookup = self.root / "lookup.json"
        lookup.write_text(json.dumps({
            "schema": ops.LOOKUP_SCHEMA,
            "objects": {intent.key: {"found": True, "key": intent.key,
                                    "remote_id": "c-1", "kind": "comment",
                                    "body_hash": intent.body_hash}},
            "comments": {"TIKE-1": [{"comment_id": "c-1",
                                     "author_id": "bot", "at": "",
                                     "body": "a fixture body",
                                     "key": intent.key}]},
            "tickets": {}}), encoding="utf-8")
        answer = ops.reconcile(self.root, lookup=lookup)
        self.assertTrue(answer["settled"])
        self.assertNotIn("not_settled", answer)


if __name__ == "__main__":
    unittest.main()
