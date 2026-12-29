"""OPS-1 verbs: one legal next action, one reconcile, init over the own code."""
import hashlib
import json
import os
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


CONFIG = {
    "schema": "bvh.project-config/v1", "project_id": "proj-fixture",
    "tracker": {"kind": "fixture", "url": "https://tracker.invalid",
                "project": "PROJ",
                "statuses": {"workable": ["CODING"], "done": ["DONE"],
                             "held": ["BLOCKED"]}},
    "code": {"host": "fixture-host", "repo": "org/name"},
    "selection": {"keys": ["PROJ-1"]},
    "plan_home": {"kind": "comment", "allowed_authors": ["owner"]},
    "verification": {"trusted_commands": [["make"]],
                     "verify_timeout_s": 600, "stagnation_threshold": 3,
                     "max_dispatches": 3},
    "settings": {"release_refs": ["refs/heads/release/*"]},
    "policy": {},
    "data_policy": {"scan": "secret-engine/v1", "fail_closed": True,
                    "publish": {"surfaces": ["plan"]}},
}


class Base(unittest.TestCase):
    def setUp(self):
        self.holder = tempfile.TemporaryDirectory(prefix="ops-")
        self.addCleanup(self.holder.cleanup)
        self.root = Path(self.holder.name) / "state"
        self.root.mkdir()
        self.config = Path(self.holder.name) / "config.json"
        self.config.write_text(json.dumps(CONFIG), encoding="utf-8")


class Verbs(Base):
    def test_close_finding_is_the_store_s_own_rule(self):
        """r33 (3): the shipped command `git grep` found missing -- a council
        finding is closed by the lead's reason, a review finding without an open
        owner is refused by name."""
        import closure_store
        done = run_module("ops.py", "init", "--state", str(self.root),
                          "--config", str(self.config))
        self.assertEqual(done.returncode, 0, done.stderr)
        db = self.root / "control.db"
        ledger = ledger_module.Ledger.open(db)
        try:
            store = closure_store.ClosureStore(ledger)
            conn = ledger.connection()
            store.record_finding(conn, "C-1", "TIKE-1", "council", "a finding")
            store.record_finding(conn, "F-1", "TIKE-1", "review", "red")
        finally:
            ledger.close()
        closed = run_module("ops.py", "close-finding", "--state", str(self.root),
                            "--finding", "C-1", "--actor", "lead",
                            "--reason", "not a defect")
        self.assertEqual(closed.returncode, 0, closed.stdout + closed.stderr)
        self.assertTrue(json.loads(closed.stdout)["finding"]["state"] == "closed",
                        closed.stdout)
        refused = run_module("ops.py", "close-finding", "--state",
                             str(self.root), "--finding", "F-1",
                             "--actor", "lead", "--reason", "accepted")
        self.assertEqual(refused.returncode, 1, refused.stdout + refused.stderr)
        self.assertEqual(json.loads(refused.stdout)["code"],
                         "finding_not_closable")
        # r35: an open owning ticket does not make a review finding closable
        ledger = ledger_module.Ledger.open(db)
        try:
            conn = ledger.connection()
            conn.execute(
                "INSERT OR IGNORE INTO tickets(key, title, state, opened_at, "
                "updated_at) VALUES('PROJ-9', 'PROJ-9', 'CODING', 't', 't')")
            conn.commit()
            closure_store.ClosureStore(ledger).record_finding(
                conn, "F-2", "TIKE-1", "review", "red", owner_ticket="PROJ-9")
        finally:
            ledger.close()
        owned = run_module("ops.py", "close-finding", "--state", str(self.root),
                           "--finding", "F-2", "--actor", "agent-bot",
                           "--reason", "fixed")
        self.assertEqual(owned.returncode, 1, owned.stdout + owned.stderr)
        self.assertEqual(json.loads(owned.stdout)["code"],
                         "finding_not_closable")

    def test_close_finding_is_the_shipped_verb(self):
        self.assertIn("close-finding", ops.VERBS)

    def test_init_and_reconcile_are_present(self):
        for verb in ("init", "status", "reconcile", "next", "doctor", "pause",
                     "resume", "cancel", "export-evidence"):
            self.assertIn(verb, ops.VERBS)
        with tempfile.TemporaryDirectory(prefix="ops-cli-") as scratch:
            done = run_module("ops.py", "init", "--state", str(self.root),
                              "--config", str(self.config))
            self.assertEqual(done.returncode, 0, done.stderr)
            self.assertTrue((self.root / "control.db").is_file())
            self.assertTrue((self.root / "init.json").is_file())
            done = run_module("ops.py", "reconcile", "--state", str(self.root),
                              "--sid", "S-1")
        self.assertEqual(done.returncode, 0, done.stderr)

    def test_init_without_a_config_is_refused(self):
        done = run_module("ops.py", "init", "--state", str(self.root))
        self.assertEqual(done.returncode, 1)
        self.assertEqual(json.loads(done.stdout)["code"], "config_required")

    def test_a_second_init_says_already_initialized(self):
        first = ops.init(self.root, config_path=self.config)
        self.assertFalse(first["resumed"])
        with self.assertRaises(ops.OpsRefused) as caught:
            ops.init(self.root, config_path=self.config)
        self.assertEqual(caught.exception.code, "already_initialized")

    def test_a_kill_between_store_and_record_is_resumed(self):
        state_schema.open_control(self.root / "control.db", create=True).close()
        answer = ops.init(self.root, config_path=self.config)
        self.assertTrue(answer["resumed"])
        self.assertTrue((self.root / "init.json").is_file())

    def test_init_refuses_while_a_governor_runs(self):
        from datetime import datetime

        state_service.write_snapshot(
            self.root, {}, 3, at=datetime.now().strftime("%Y-%m-%dT%H:%M:%S"))
        done = run_module("ops.py", "init", "--state", str(self.root),
                          "--config", str(self.config))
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
    def test_the_doctor_reads_the_store_and_names_an_unrecorded_figure(self):
        ledger = build(self.root)
        ledger.close()
        answer = ops.doctor(self.root, now="2026-12-24T12:00:00")
        rows = {one["name"]: one for one in answer["rows"]}
        self.assertEqual(rows["last_tick"]["state"], "NOT_RECORDED")
        self.assertEqual(rows["wal_bytes"]["state"], "OK")
        self.assertEqual(rows["receipts"]["state"], "OK")


class RealGovernor(Base):
    def test_a_real_tick_feeds_status_doctor_next_and_evidence(self):
        sys.path.insert(0, str(Path(__file__).resolve().parent))
        import gov_kit
        import tick

        saved_prefix = sys.pycache_prefix
        saved_env = os.environ.pop("PYTHONPYCACHEPREFIX", None)
        self.addCleanup(lambda: os.environ.__setitem__("PYTHONPYCACHEPREFIX", saved_env) if saved_env else None)
        sys.pycache_prefix = None
        self.addCleanup(setattr, sys, "pycache_prefix", saved_prefix)
        roots = gov_kit.Roots()
        self.addCleanup(roots.close)
        roots.migrated_store().close()
        governor = tick.Governor(roots.config())
        self.addCleanup(governor.close)
        report = governor.run_tick()
        self.assertFalse(report.refused)
        self.assertGreater(report.tick, 0)
        answer = ops.status(roots.state, db_path=roots.db)
        rows = {one["name"]: one for one in answer["rows"]}
        self.assertEqual(rows["last_tick"]["state"], "OK")
        doctor = ops.doctor(roots.state, db_path=roots.db)
        self.assertTrue(any(one["name"] == "last_tick"
                            for one in doctor["rows"]))
        ledger = ledger_module.Ledger.open(roots.db)
        try:
            conn = ledger.connection()
            session_import.import_bootstrap(
                conn, [{"name": ">> s9/lane-a", "host_session_id": "S-9"}],
                lambda one: {"session_id": one, "name": ">> s9/lane-a"})
            ledger.create_ticket(conn, "TIKE-9", "fixture",
                                 at="2026-12-25T09:00:00")
            for step in ("PLAN_PUBLISHED", "PLAN_VERIFIED", "CODING"):
                ledger.advance_ticket(
                    conn, "TIKE-9", step,
                    ledger.current_revision(conn, "ticket", "TIKE-9"),
                    at="2026-12-25T09:00:00")
        finally:
            ledger.close()
        nxt = ops.next_action(roots.state, sid="S-9", tickets=["TIKE-9"],
                              db_path=roots.db)
        self.assertEqual(nxt["action"]["action"], "code")
        evidence = ops.export_evidence(roots.state, out=roots.state / "e.json",
                                       db_path=roots.db)
        bundle = json.loads(Path(evidence["path"]).read_text(encoding="utf-8"))
        self.assertIn("evidence", bundle)
        self.assertIn("asks", bundle["evidence"])


class Evidence(Base):
    def test_the_bundle_hash_is_computed_from_the_file(self):
        ledger = build(self.root)
        ledger.close()
        answer = ops.export_evidence(self.root)
        body = Path(answer["path"]).read_bytes()
        self.assertEqual(hashlib.sha256(body).hexdigest(), answer["sha256"])
        bundle = json.loads(body)
        self.assertIn("evidence", bundle)
        self.assertEqual(bundle["evidence"]["receipts"], [])


if __name__ == "__main__":
    unittest.main()
