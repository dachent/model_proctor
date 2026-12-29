"""AT-ISO's channels as the operator's verb prints them (plan 3.1, R20/R21).

Plan 3.1 asks each channel for **three statements in place of one verdict** —
refused, deviation observable, attributable — because a one-word verdict hides
which of the three is true. The local channels are probed by attempting one write
under each root (`gov/probes.probe_all`); the remote ones cannot be probed on this
build and print `UNKNOWN` with "needs the test repository", never healthy.

`ops.py probes` runs them and writes the record; `status` and `doctor` show it. A
record nobody wrote is `NOT_RECORDED` naming `gov/probes.py`.
"""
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
import views  # noqa: E402

THREE = ("refused", "deviation_observable", "attributable")
REMOTE = ("push", "tracker_transition", "spool_write", "mutating_verb",
          "session_prompt")


def build(root):
    ledger = ledger_module.Ledger.create(root / "control.db")
    conn = ledger.connection()
    incidents_migrate.import_no_source(conn, actor="fixture-owner",
                                       source_id="probes", role=incidents.ROLE_OWNER)
    (root / "spool").mkdir(exist_ok=True)
    return ledger


class Run(unittest.TestCase):
    def setUp(self):
        self.holder = tempfile.TemporaryDirectory(prefix="ops-probes-")
        self.addCleanup(self.holder.cleanup)
        self.root = Path(self.holder.name) / "state"
        self.root.mkdir()
        self.gov = Path(self.holder.name) / "gov"
        self.gov.mkdir()
        self.custody = Path(self.holder.name) / "custody"
        self.custody.mkdir()
        ledger = build(self.root)
        ledger.close()

    def test_every_channel_carries_three_statements(self):
        answer = ops.probes(self.root, roots={"state": str(self.root),
                                              "custody": str(self.custody),
                                              "gov": str(self.gov)})
        by_name = {one["name"]: one for one in answer["rows"]}
        for name in ("state", "custody", "gov") + REMOTE:
            self.assertIn(name, by_name, name)
            self.assertEqual(sorted(by_name[name]["statements"]), sorted(THREE))
        self.assertTrue((self.root / "probes.json").is_file())

    def test_the_local_channels_are_probed_and_the_remote_ones_are_unknown(self):
        answer = ops.probes(self.root, roots={"state": str(self.root),
                                              "custody": str(self.custody),
                                              "gov": str(self.gov)})
        by_name = {one["name"]: one for one in answer["rows"]}
        for name in ("state", "custody", "gov"):
            self.assertIn(by_name[name]["value"], ("refused", "possible"), name)
        for name in REMOTE:
            self.assertEqual(by_name[name]["state"], "UNKNOWN", name)
            self.assertEqual(by_name[name]["statements"]["refused"], "unknown")
            self.assertIn("needs the test repository",
                          by_name[name]["why"] or "")

    def test_the_cli_runs_it_and_exits_zero(self):
        roots = json.dumps({"state": str(self.root), "custody": str(self.custody),
                            "gov": str(self.gov)})
        done = run_module("ops.py", "probes", "--state", str(self.root),
                          "--roots-json", roots)
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        answer = json.loads(done.stdout)
        self.assertEqual(len(answer["rows"]) >= 6, True, answer["rows"])


class Shown(unittest.TestCase):
    def setUp(self):
        self.holder = tempfile.TemporaryDirectory(prefix="ops-probes2-")
        self.addCleanup(self.holder.cleanup)
        self.root = Path(self.holder.name) / "state"
        self.root.mkdir()
        ledger = build(self.root)
        ledger.close()

    def test_a_record_nobody_wrote_is_not_recorded_and_names_the_module(self):
        answer = ops.status(self.root, now="2026-12-26T00:00:00")
        rows = [one for one in answer["rows"] if one.get("module") == "gov/probes.py"]
        self.assertTrue(rows)
        self.assertTrue(all(one["state"] == "NOT_RECORDED" for one in rows))

    def test_doctor_shows_the_record_once_it_exists(self):
        ops.probes(self.root, roots={"state": str(self.root),
                                     "custody": str(self.root),
                                     "gov": str(self.root)}, stop=None)
        answer = ops.doctor(self.root, now="2026-12-26T00:00:00")
        rows = [one for one in answer["rows"] if one["name"] == "state"]
        self.assertTrue(rows, "the probed channel is a row")
        self.assertEqual(sorted(rows[0]["statements"]), sorted(THREE))
        exempt = {one["name"] for one in answer["exempt"]}
        self.assertIn("push", exempt,
                      "an unmeasured remote channel is exempt, by name")
        self.assertIn("needs the test repository",
                      answer["exempt"][0]["reason"])


if __name__ == "__main__":
    unittest.main()
