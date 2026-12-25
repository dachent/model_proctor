"""OPS-1 verbs: one legal next action, one reconcile, init over the own code."""
import hashlib
import json
import sys
import tempfile
import unittest
from pathlib import Path

from _support import REPO_ROOT, import_package, run_module

import_package()
sys.path.insert(0, str(REPO_ROOT / "core"))
import incidents  # noqa: E402
import incidents_migrate  # noqa: E402
import interfaces as ifc  # noqa: E402
import ledger as ledger_module  # noqa: E402
import ops  # noqa: E402
import session_import  # noqa: E402
import state_commands  # noqa: E402
import state_schema  # noqa: E402
import state_service  # noqa: E402

STEPS = ("PLAN_PUBLISHED", "PLAN_VERIFIED", "CODING", "VERIFY", "REVIEW",
         "INTEGRATE", "DONE")


class Tracker:
    def __init__(self, state="DONE"):
        self.state = state

    def read_ticket(self, key):
        return ifc.TicketView(key=key, state=self.state, revision=0)


def build(root, state="CODING", ticket="TIKE-1", sid="S-1", lane="s1/a"):
    store = root / "control.db"
    ledger = ledger_module.Ledger.create(store)
    conn = ledger.connection()
    incidents_migrate.import_no_source(conn, actor="fixture-owner",
                                       source_id="test-1",
                                       role=incidents.ROLE_OWNER)
    session_import.import_bootstrap(
        conn, [{"name": ">> " + lane, "host_session_id": sid}],
        lambda one: {"session_id": one, "name": ">> " + lane})
    ledger.create_ticket(conn, ticket, "a fixture ticket",
                         at="2026-12-24T10:00:00")
    for step in STEPS:
        ledger.advance_ticket(conn, ticket, step,
                              ledger.current_revision(conn, "ticket", ticket),
                              at="2026-12-24T10:00:00")
        if step == state:
            break
    return ledger


class Base(unittest.TestCase):
    def setUp(self):
        self.holder = tempfile.TemporaryDirectory(prefix="ops-")
        self.addCleanup(self.holder.cleanup)
        self.root = Path(self.holder.name) / "state"
        self.root.mkdir()


class Verbs(Base):
    def test_init_and_reconcile_are_present(self):
        for verb in ("init", "status", "reconcile", "next", "doctor", "pause",
                     "resume", "cancel", "export-evidence"):
            self.assertIn(verb, ops.VERBS)
        with tempfile.TemporaryDirectory(prefix="ops-cli-") as scratch:
            done = run_module("ops.py", "init", "--state", str(self.root))
            self.assertEqual(done.returncode, 0, done.stderr)
            self.assertTrue((self.root / "control.db").is_file())
            self.assertTrue((self.root / "init.json").is_file())
            done = run_module("ops.py", "reconcile", "--state", str(self.root),
                              "--sid", "S-1")
        self.assertEqual(done.returncode, 0, done.stderr)

    def test_init_refuses_while_a_governor_runs(self):
        from datetime import datetime

        state_service.write_snapshot(
            self.root, {}, 3, at=datetime.now().strftime("%Y-%m-%dT%H:%M:%S"))
        done = run_module("ops.py", "init", "--state", str(self.root))
        self.assertEqual(done.returncode, 1)
        self.assertEqual(json.loads(done.stdout)["code"], "lock_held")
        self.assertNotIn("Traceback", done.stderr)


class Next(Base):
    def test_every_fixture_state_returns_exactly_one_legal_action(self):
        for position, state in enumerate(state_commands.WORK_STATES):
            root = self.root / state
            root.mkdir()
            ledger = build(root, state=state)
            ledger.close()
            answer = ops.next_action(root, sid="S-1", tickets=["TIKE-1"])
            self.assertEqual(answer["action"]["action"],
                             state_commands.ACTION_OF[state], state)
            self.assertEqual(answer["action"]["state"], state)
            self.assertFalse(answer["gated"])
            again = ops.next_action(root, sid="S-1", tickets=["TIKE-1"])
            self.assertEqual(answer, again)

    def test_a_blocked_lane_gets_no_action_and_a_named_reason(self):
        ledger = build(self.root)
        incidents.open_incident(str(self.root), "s1/a", "target-a",
                                ["provider-key"])
        ledger.close()
        answer = ops.next_action(self.root, sid="S-1", tickets=["TIKE-1"])
        self.assertIsNone(answer["action"])
        self.assertTrue(answer["gated"])
        self.assertTrue(any("lane_blocked" in str(one.get("why"))
                            for one in answer["named"]))

    def test_a_store_that_cannot_be_read_is_one_typed_refusal(self):
        (self.root / "control.db").write_bytes(b"not a store")
        with self.assertRaises(ops.OpsRefused) as caught:
            ops.next_action(self.root, sid="S-1", tickets=["TIKE-1"])
        self.assertEqual(caught.exception.code, "store_unreadable")

    def test_the_cli_returns_one_action_and_no_traceback_on_a_bad_store(self):
        ledger = build(self.root)
        ledger.close()
        with tempfile.TemporaryDirectory(prefix="ops-cli-") as scratch:
            done = run_module("ops.py", "next", "--state", str(self.root),
                              "--sid", "S-1", "--tickets", "TIKE-1")
        self.assertEqual(done.returncode, 0, done.stderr)
        answer = json.loads(done.stdout)
        self.assertEqual(answer["action"]["ticket"], "TIKE-1")


class Reconcile(Base):
    def test_a_divergent_ticket_is_flagged_with_both_states(self):
        ledger = build(self.root, state="CODING")
        ledger.close()
        answer = ops.reconcile(self.root, sid="S-1", tickets=["TIKE-1"],
                               tracker=Tracker("DONE"))
        self.assertEqual(answer["deviations"],
                         [{"ticket": "TIKE-1", "ledger": "CODING",
                           "tracker": "DONE"}])
        self.assertFalse(answer["complete"])

    def test_no_tracker_is_not_given_not_an_empty_board(self):
        ledger = build(self.root)
        ledger.close()
        answer = ops.reconcile(self.root, sid="S-1", tickets=["TIKE-1"])
        self.assertEqual(answer["deviations"][0]["tracker"], "not_given")


class Spool(Base):
    def test_pause_resume_and_cancel_write_their_requests(self):
        for verb in ("pause", "resume", "cancel"):
            answer = ops.submit(self.root, verb, sid="S-1", scope="s1/a")
            path = Path(answer["path"])
            self.assertTrue(path.is_file())
            request = state_service.read_request(path)
            self.assertEqual(request.verb, verb)
            self.assertEqual(request.payload["scope"], "s1/a")


class Doctor(Base):
    def test_a_missing_wal_is_unreadable_and_the_store_is_named(self):
        ledger = build(self.root)
        ledger.close()
        answer = ops.doctor(self.root, now="2026-12-24T12:00:00")
        rows = {one["name"]: one for one in answer["rows"]}
        self.assertEqual(rows["store_bytes"]["state"], "OK")
        self.assertGreater(rows["store_bytes"]["value"], 0)
        self.assertEqual(rows["wal_bytes"]["state"], "UNREADABLE")


class Evidence(Base):
    def test_the_bundle_hash_is_computed_from_the_file(self):
        answer = ops.export_evidence(self.root)
        body = Path(answer["path"]).read_bytes()
        self.assertEqual(hashlib.sha256(body).hexdigest(), answer["sha256"])
        bundle = json.loads(body)
        self.assertTrue(bundle["snapshot"]["state"]["stale"])
        self.assertEqual(bundle["snapshot"]["state"]["reason"],
                         "snapshot_missing")


if __name__ == "__main__":
    unittest.main()
