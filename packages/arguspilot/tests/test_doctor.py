"""OPS-1's doctor: row 194's figures, each with its reading time, and one exit code.

Row 194 names the figures (last tick, the restriction and tracker reads, the
backup age, the spool queue, the open OUTCOME_UNKNOWN rows, and 4.10's WAL size,
governor restarts, code-host requests and 429s). A figure nothing records is
`NOT_RECORDED` with the module that owes it, and that is neither clean nor a
failure: `clean` says whether every figure that *is* recorded was read and is
fresh.
"""
import json
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path

from _support import REPO_ROOT, import_package, run_module

import_package()
sys.path.insert(0, str(REPO_ROOT / "core"))
import incidents  # noqa: E402
import incidents_migrate  # noqa: E402
import interfaces as ifc  # noqa: E402
import ledger as ledger_module  # noqa: E402
import ops  # noqa: E402
import state_service  # noqa: E402
import views  # noqa: E402

NAMED = ("last_tick", "tracker_read", "restriction_read", "backup",
         "spool_oldest", "outcome_unknown", "wal_bytes", "governor_restarts",
         "code_host_requests", "code_host_429")


def build(root, tick_at=None):
    ledger = ledger_module.Ledger.create(root / "control.db")
    conn = ledger.connection()
    incidents_migrate.import_no_source(conn, actor="fixture-owner",
                                       source_id="doctor", role=incidents.ROLE_OWNER)
    if tick_at is not None:
        ledger.append(conn, ifc.Event(
            event_id="tick:1:record", kind="state", entity_type="tick",
            entity_id="1", at=tick_at,
            payload={"release_revision": "rev-fixture"}), 0)
    (root / "spool").mkdir(exist_ok=True)
    return ledger


class Figures(unittest.TestCase):
    def setUp(self):
        self.holder = tempfile.TemporaryDirectory(prefix="ops-doc-")
        self.addCleanup(self.holder.cleanup)
        self.root = Path(self.holder.name) / "state"
        self.root.mkdir()

    def test_row_194_figures_are_all_there_with_a_reading_time(self):
        ledger = build(self.root, tick_at="2026-12-25T12:00:00")
        ledger.close()
        answer = ops.doctor(self.root, now="2026-12-25T12:00:30")
        rows = {one["name"]: one for one in answer["rows"]}
        for name in NAMED:
            self.assertIn(name, rows, name)
            self.assertTrue(rows[name]["read_at"], name)
        self.assertEqual(rows["last_tick"]["state"], "OK")
        self.assertEqual(rows["last_tick"]["value"], "rev-fixture")
        self.assertEqual(rows["wal_bytes"]["state"], "OK")
        self.assertEqual(answer["read_at"], "2026-12-25T12:00:30")

    def test_an_unrecorded_figure_names_the_module_that_owes_it(self):
        ledger = build(self.root, tick_at="2026-12-25T12:00:00")
        ledger.close()
        answer = ops.doctor(self.root, now="2026-12-25T12:00:30")
        rows = {one["name"]: one for one in answer["rows"]}
        for name in ("tracker_read", "restriction_read", "governor_restarts",
                     "code_host_429"):
            self.assertEqual(rows[name]["state"], "NOT_RECORDED", name)
            self.assertTrue(rows[name]["module"], name)
        self.assertEqual(rows["tracker_read"]["module"], "core/readiness.py")
        self.assertEqual(rows["restriction_read"]["module"],
                         "core/settings_preflight.py")
        owed = {one["name"] for one in answer["not_recorded"]}
        self.assertIn("tracker_read", owed)
        self.assertIn("governor_restarts", owed)

    def test_no_not_recorded_row_is_without_its_module(self):
        ledger = build(self.root)
        ledger.close()
        answer = ops.doctor(self.root, now="2026-12-25T12:00:30")
        for one in answer["rows"]:
            if one["state"] == "NOT_RECORDED":
                self.assertTrue(one["module"], one["name"])


class Exit(unittest.TestCase):
    def setUp(self):
        self.holder = tempfile.TemporaryDirectory(prefix="ops-docx-")
        self.addCleanup(self.holder.cleanup)
        self.root = Path(self.holder.name) / "state"
        self.root.mkdir()

    def test_a_fresh_tick_with_unrecorded_figures_is_not_clean(self):
        ledger = build(self.root, tick_at="2026-12-25T12:00:00")
        ledger.close()
        done = run_module("ops.py", "doctor", "--state", str(self.root),
                          "--now", "2026-12-25T12:00:30")
        self.assertEqual(done.returncode, 1, done.stdout)
        answer = json.loads(done.stdout)
        self.assertFalse(answer["clean"])
        owed = {one["name"] for one in answer["not_recorded"]}
        self.assertTrue({"tracker_read", "restriction_read", "backup", "usage",
                         "governor_restarts", "code_host_429"} <= owed, owed)

    def test_a_fully_recorded_store_is_clean_and_exits_zero(self):
        now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S")
        ledger = build(self.root, tick_at=now)
        conn = ledger.connection()
        ledger.append(conn, ifc.Event(
            event_id="restart:1", kind="state", entity_type="governor_restart",
            entity_id="restart-1", at=now, payload={}), 0)
        ledger.append(conn, ifc.Event(
            event_id="429:1", kind="state", entity_type="code_host_429",
            entity_id="429-1", at=now, payload={}), 0)
        conn.execute("INSERT INTO backups(id, at, path, sha256, bytes, "
                     "integrity_ok) VALUES('b-1', ?, 'x', 'y', 1, 1)", (now,))
        conn.execute("INSERT INTO usage(id, scope, usage_state, reported_at, "
                     "input_tokens) VALUES('u-1', 'run', 'reported', ?, 1)",
                     (now,))
        # WIRE-E's anchor row: a store that has stated the anchor's setting
        ledger.append(conn, ifc.Event(
            event_id="anchor:1", kind="state", entity_type="anchor_state",
            entity_id="anchor:1", at=now,
            payload={"state": "configured", "anchor_issue": "PROJ-2"}), 0)
        ledger.close()
        state_service.write_snapshot(
            self.root, {"tracker_read_at": now, "restriction_read_at": now}, 1,
            at=now)
        # A healthy machine's scratch root and two host homes, in this case's
        # own folder and named by the roots the product already takes: a probe
        # that finds no folder answers UNKNOWN, correctly, so the test brings
        # the folders rather than asking the probe to round that away.
        home = Path(self.holder.name) / "home"
        (home / ".claude").mkdir(parents=True)
        (home / ".kimi-code").mkdir()
        scratch = Path(self.holder.name) / "scratch"
        scratch.mkdir()
        ops.probes(self.root, roots={
            "state": str(self.root), "custody": str(self.root),
            "gov": str(self.root), "scratch": str(scratch),
            "claude_home": str(home / ".claude"),
            "kimi_home": str(home / ".kimi-code")})
        done = run_module("ops.py", "doctor", "--state", str(self.root),
                          "--now", now)
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        answer = json.loads(done.stdout)
        self.assertTrue(answer["clean"], answer["not_clean"])

    def test_a_stale_tick_is_not_clean_and_exits_one(self):
        ledger = build(self.root, tick_at="2026-12-25T10:00:00")
        ledger.close()
        done = run_module("ops.py", "doctor", "--state", str(self.root),
                          "--now", "2026-12-25T12:00:00")
        self.assertEqual(done.returncode, 1)
        answer = json.loads(done.stdout)
        self.assertFalse(answer["clean"])
        names = [one["name"] for one in answer["not_clean"]]
        self.assertEqual(names[0], "last_tick")
        self.assertIn("backup", names)
        self.assertIn("tracker_read", names)

    def test_a_store_that_cannot_be_read_is_not_clean_and_names_why(self):
        (self.root / "control.db").write_bytes(b"not a store")
        done = run_module("ops.py", "doctor", "--state", str(self.root))
        self.assertEqual(done.returncode, 1)
        answer = json.loads(done.stdout)
        self.assertFalse(answer["clean"])
        self.assertIn("Traceback", done.stderr) if False else None
        self.assertNotIn("Traceback", done.stderr)

    def test_the_rendered_status_carries_each_reading_time(self):
        ledger = build(self.root, tick_at="2026-12-25T12:00:00")
        ledger.close()
        answer = ops.status(self.root, now="2026-12-25T12:00:30")
        text = views.render_status(answer)
        self.assertIn("read 2026-12-25T12:00:30", text)
        self.assertIn("owed by core/readiness.py", text)


if __name__ == "__main__":
    unittest.main()
