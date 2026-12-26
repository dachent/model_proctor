"""OPS-1's one name: `arguspilot <verb>`, and `runproctor doctor/status`.

Two tests carry it: the dispatcher (the name picks the verb list, and
`runproctor` offers two verbs and refuses the rest by name), and the shim the
installer writes, run through `cmd.exe` so the Windows name is proved, not
described.
"""
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from _support import REPO_ROOT, import_package

import_package()
sys.path.insert(0, str(REPO_ROOT / "core"))
sys.path.insert(0, str(REPO_ROOT / "packages" / "arguspilot" / "gov"))
import incidents  # noqa: E402
import incidents_migrate  # noqa: E402
import install_release  # noqa: E402
import ledger as ledger_module  # noqa: E402
import console  # noqa: E402

CONSOLE = Path(console.__file__).resolve()


def store(root):
    ledger = ledger_module.Ledger.create(root / "control.db")
    incidents_migrate.import_no_source(ledger.connection(), actor="fixture-owner",
                                       source_id="console", role=incidents.ROLE_OWNER)
    (root / "spool").mkdir(exist_ok=True)
    ledger.close()


def run(argv, **kwargs):
    return subprocess.run([sys.executable, str(CONSOLE)] + list(argv),
                          capture_output=True, text=True, **kwargs)


class Names(unittest.TestCase):
    def setUp(self):
        self.holder = tempfile.TemporaryDirectory(prefix="console-")
        self.addCleanup(self.holder.cleanup)
        self.root = Path(self.holder.name) / "state"
        self.root.mkdir()
        store(self.root)

    def test_arguspilot_runs_the_operator_verbs(self):
        done = run(["--as", "arguspilot", "status", "--state", str(self.root)])
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertIn("rows", json.loads(done.stdout))

    def test_runproctor_offers_doctor_and_status(self):
        for verb in ("doctor", "status"):
            done = run(["--as", "runproctor", verb, "--state", str(self.root)])
            self.assertIn(done.returncode, (0, 1), done.stderr)
            self.assertIn("rows", json.dumps(json.loads(done.stdout)))

    def test_runproctor_refuses_another_verb_by_name(self):
        done = run(["--as", "runproctor", "next", "--state", str(self.root),
                    "--tickets", "TIKE-1"])
        self.assertEqual(done.returncode, 1)
        answer = json.loads(done.stdout)
        self.assertEqual(answer["code"], "verb_not_offered")
        self.assertIn("next", answer["detail"])

    def test_an_unknown_name_is_one_refusal(self):
        done = run(["--as", "othertool", "status", "--state", str(self.root)])
        self.assertEqual(done.returncode, 1)
        self.assertEqual(json.loads(done.stdout)["code"], "name_unknown")

    def test_the_shipped_name_is_the_program_name_too(self):
        self.assertEqual(console.program(["--as", "runproctor", "status"]),
                         ("runproctor", ["status"]))
        self.assertEqual(console.program(["status"]), (None, ["status"]))


class Shims(unittest.TestCase):
    def setUp(self):
        self.holder = tempfile.TemporaryDirectory(prefix="console-shim-")
        self.addCleanup(self.holder.cleanup)
        self.gov = Path(self.holder.name) / "gov"
        self.gov.mkdir()
        self.state = Path(self.holder.name) / "state"
        self.state.mkdir()
        store(self.state)

    def test_the_installer_writes_both_names_outside_the_release(self):
        names = install_release.write_shims(self.gov, REPO_ROOT,
                                           python=sys.executable)
        self.assertEqual(sorted(names), ["arguspilot", "runproctor"])
        for name, path in names.items():
            self.assertTrue(Path(path).is_file(), name)
            self.assertNotIn("releases", str(path))
            text = Path(path).read_text(encoding="utf-8")
            self.assertIn(str(CONSOLE), text)
            self.assertIn("--as %s" % name, text)

    def test_the_shim_runs_on_windows_and_exits_by_code(self):
        names = install_release.write_shims(self.gov, REPO_ROOT,
                                           python=sys.executable)
        done = subprocess.run(["cmd.exe", "/c", names["arguspilot"], "status",
                               "--state", str(self.state)],
                              capture_output=True, text=True)
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertIn("rows", json.loads(done.stdout))
        refused = subprocess.run(["cmd.exe", "/c", names["runproctor"], "next",
                                  "--state", str(self.state),
                                  "--tickets", "TIKE-1"],
                                 capture_output=True, text=True)
        self.assertEqual(refused.returncode, 1)
        self.assertEqual(json.loads(refused.stdout)["code"],
                         "verb_not_offered")


if __name__ == "__main__":
    unittest.main()
