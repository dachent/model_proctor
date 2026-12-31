#!/usr/bin/env python3
"""LED-6#4 (S4-O10): `ops export-evidence` reports the owner-evidence pass.

The pass (`owner_count.evidence_pass`) existed and no shipped command ran it:
the evidence bundle carried the ledger's rows and said nothing about coverage.
The command now runs it over the sessions the ledger's own `session_end` rows
name, and the bundle says incomplete **with** the uncovered messages and the
undumped window -- never "fine" because nobody looked.

The state is a fixture's own: one session closed through `owner_count`'s own
close path (the shipped one), and the ledger row a tick writes for a closed
session. No product file is written by the fixture.
"""
import json
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

HERE = Path(__file__).resolve()
REPO = HERE.parents[2]
CORE = REPO / "core"
for _path in (str(CORE), str(CORE / "tests")):
    if _path not in sys.path:
        sys.path.insert(0, _path)

import owner_count  # noqa: E402
import owner_input  # noqa: E402
import session_import  # noqa: E402
import state_schema as schema  # noqa: E402
import interfaces as ifc  # noqa: E402
import ledger as ledger_module  # noqa: E402
import test_owner_count as kit  # noqa: E402

OPS = REPO / "packages" / "arguspilot" / "ops.py"
SESSION = kit.SESSION


class Shipped(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="bvh-s4o10-evidence-")).resolve()
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.control = schema.open_control(self.tmp / "state" / "control.db",
                                           create=True)
        self.addCleanup(self.control.close)
        self.trace = self.tmp / "sessions" / SESSION / "trace.db"
        self.trace.parent.mkdir(parents=True, exist_ok=True)
        self.tconn = schema.open_trace(self.trace, create=True)
        self.addCleanup(self.tconn.close)
        self.log_path = self.tmp / "wire" / "main.jsonl"
        self.log_path.parent.mkdir(parents=True, exist_ok=True)
        self.custody = self.tmp / "custody"

    def close_a_session(self):
        """One session imported, captured and closed; the ledger row beside it."""
        session_import.import_bootstrap(
            self.control,
            [{"name": kit.LANE, "host_session_id": SESSION,
              "bootstrap_line": 1}],
            kit.Host({SESSION: kit.LANE}))
        kit.write_log(self.log_path, [kit.prompt("m-1", at=1000),
                                      kit.prompt("m-2", at=2000)])
        owner_input.capture(self.tconn, SESSION, self.log_path, final=True)
        owner_count.close_session(self.control, self.tconn, SESSION,
                                  self.log_path, self.custody, screen=kit.clean)
        ledger = ledger_module.Ledger.open(self.tmp / "state" / "control.db")
        try:
            conn = ledger.connection()
            ledger.append(conn, ifc.Event(
                event_id="session_end:%s:2026-01-01T00:00:00Z" % (SESSION,),
                kind="state", entity_type="session", entity_id=SESSION,
                at="2026-01-01T00:00:00Z",
                payload={"at": "2026-01-01T00:00:00Z",
                         "log": str(self.log_path), "trace": str(self.trace),
                         "run_id": None, "comparison": {}, "copy": {}}),
                ledger.current_revision(conn, "session", SESSION))
        finally:
            ledger.close()

    def export(self):
        done = subprocess.run(
            [sys.executable, "-B", str(OPS), "export-evidence",
             "--state", str(self.tmp / "state")],
            capture_output=True, text=True, timeout=300)
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        return json.loads((self.tmp / "state" / "evidence.json")
                          .read_text(encoding="utf-8"))

    def test_the_bundle_reports_the_pass_incomplete_with_its_uncovered(self):
        self.close_a_session()
        bundle = self.export()
        coverage = bundle["coverage"]
        self.assertFalse(coverage["complete"], coverage)
        self.assertEqual(coverage["state"], "incomplete", coverage)
        self.assertEqual(coverage["sessions_asked"], [SESSION], coverage)
        text = json.dumps(coverage)
        self.assertIn("uncovered", text,
                      "the uncovered messages are not reported")
        self.assertIn("undumped window", text,
                      "the undumped window is not reported")
        self.assertTrue(coverage["sessions"], coverage)

    def test_a_state_with_no_closed_session_says_so_and_is_not_complete(self):
        bundle = self.export()
        coverage = bundle["coverage"]
        self.assertFalse(coverage["complete"], coverage)
        self.assertIn("no session", json.dumps(coverage["reasons"]))

    def test_the_commands_own_answer_carries_the_verdict(self):
        self.close_a_session()
        done = subprocess.run(
            [sys.executable, "-B", str(OPS), "export-evidence",
             "--state", str(self.tmp / "state")],
            capture_output=True, text=True, timeout=300)
        answer = json.loads(done.stdout)
        self.assertFalse(answer["coverage_complete"], answer)
        self.assertEqual(answer["coverage"], "incomplete", answer)


if __name__ == "__main__":
    unittest.main()
