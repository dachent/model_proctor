#!/usr/bin/env python3
"""core/preflight.py: `versions.lock.json` is checked and a mismatch refuses
launch (RUN-1, R115).

The observed values are injected here, except one real read of the running
interpreter: the pin's subject is the toolchain, not this workstation's disk.
"""
import importlib.util
import json
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
MODULE = ROOT / "core" / "preflight.py"
LOCK = ROOT / "versions.lock.json"


def load():
    spec = importlib.util.spec_from_file_location("_preflight_under_test", MODULE)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def lock_data(**over):
    components = {
        "kimi_code": {"version": "2.10.1", "licence": "proprietary"},
        "superpowers": {"version": "7.0.1", "licence": "MIT"},
        "gitleaks": {"version": "8.28.0", "licence": "MIT",
                     "sha256": "a" * 64},
        "python": {"version": "3.10", "licence": "PSF-2.0"},
    }
    components.update(over)
    return {"schema": "bvh.versions/v1", "components": components}


def observed(**over):
    seen = {
        "kimi_code": {"version": "2.10.1", "sha256": None},
        "superpowers": {"version": "7.0.1", "sha256": None},
        "gitleaks": {"version": "8.28.0", "sha256": "a" * 64},
        "python": {"version": "3.10.5", "sha256": None},
    }
    seen.update(over)
    return seen


class CheckTest(unittest.TestCase):
    def setUp(self):
        self.mod = load()

    def test_a_matching_pair_passes(self):
        self.assertEqual(self.mod.check(lock_data(), observed()), [])

    def test_a_version_mismatch_refuses_naming_the_component(self):
        problems = self.mod.check(lock_data(),
                                  observed(gitleaks={"version": "8.29.0",
                                                     "sha256": "a" * 64}))
        self.assertEqual(len(problems), 1)
        self.assertIn("gitleaks", problems[0])
        self.assertIn("8.28.0", problems[0])
        self.assertIn("8.29.0", problems[0])

    def test_a_hash_mismatch_refuses(self):
        problems = self.mod.check(lock_data(),
                                  observed(gitleaks={"version": "8.28.0",
                                                     "sha256": "b" * 64}))
        self.assertEqual(len(problems), 1)
        self.assertIn("sha256", problems[0])

    def test_a_missing_component_refuses(self):
        seen = observed()
        seen.pop("superpowers")
        problems = self.mod.check(lock_data(), seen)
        self.assertTrue(any("superpowers" in p for p in problems), problems)

    def test_an_unreadable_component_refuses(self):
        problems = self.mod.check(lock_data(),
                                  observed(kimi_code={"error": "instance file absent"}))
        self.assertTrue(any("kimi_code" in p and "unreadable" in p
                            for p in problems), problems)

    def test_a_version_prefix_is_compared_on_major_minor_only(self):
        self.assertEqual(self.mod.check(lock_data(), observed(
            python={"version": "3.10.11"})), [])

    def test_a_lock_entry_without_a_version_is_refused(self):
        with self.assertRaises(self.mod.LockRefused) as ctx:
            self.mod.load_lock_from(lock_data(python={"licence": "PSF-2.0"}))
        self.assertIn("python", str(ctx.exception))

    def test_a_lock_without_a_required_component_is_refused(self):
        data = lock_data()
        data["components"].pop("superpowers")
        with self.assertRaises(self.mod.LockRefused) as ctx:
            self.mod.load_lock_from(data)
        self.assertIn("superpowers", str(ctx.exception))

    def test_require_raises_the_refusal(self):
        with self.assertRaises(self.mod.LockRefused) as ctx:
            self.mod.require(lock_data(), observed(gitleaks={"version": "0.0.1"}))
        self.assertIn("gitleaks", str(ctx.exception))


class ShippedLockTest(unittest.TestCase):
    def setUp(self):
        self.mod = load()

    def test_the_shipped_lock_names_the_four_components(self):
        lock = self.mod.load_lock(LOCK)
        for name in self.mod.REQUIRED:
            self.assertIn(name, lock["components"], name)
            entry = lock["components"][name]
            self.assertTrue(entry.get("version"), name)
            self.assertTrue(entry.get("licence"), name)

    def test_the_shipped_lock_names_a_wired_scan_engine(self):
        lock = self.mod.load_lock(LOCK)
        self.assertEqual(lock["pins"]["engine"], "secret-engine/v1")


class ObserveTest(unittest.TestCase):
    def setUp(self):
        self.mod = load()

    def test_python_is_read_from_the_running_interpreter(self):
        seen = self.mod.observe("python")
        self.assertEqual(seen["version"].split(".")[:2],
                         [str(sys.version_info[0]), str(sys.version_info[1])])

    def test_an_absent_tool_is_an_error_not_a_version(self):
        empty = Path(tempfile.mkdtemp(prefix="preflight-tools-"))
        try:
            seen = self.mod.observe("gitleaks", environ={"BVH_PATH_TOOLS": str(empty)})
        finally:
            shutil.rmtree(empty, ignore_errors=True)
        self.assertIn("error", seen)

    def test_an_unknown_component_is_a_loud_error(self):
        with self.assertRaises(KeyError):
            self.mod.observe("nonsense")


class CliTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="preflight-"))
        self.lock = self.tmp / "versions.lock.json"
        self.lock.write_text(json.dumps(lock_data()), encoding="utf-8")
        self.seen = self.tmp / "observed.json"
        self.seen.write_text(json.dumps(observed()), encoding="utf-8")

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def run_cli(self, *extra):
        return subprocess.run([sys.executable, str(MODULE), "--lock", str(self.lock),
                               *extra],
                              capture_output=True, text=True, timeout=120)

    def test_cli_refuses_on_a_lock_this_machine_cannot_meet(self):
        # No docstring: core/seed_runner.py reads the verdict from the "... ok"
        # after the method name, and unittest prints a docstring in its place.
        # r49: the command measures; an impossible lock is refused by name.
        self.lock.write_text(json.dumps(lock_data(gitleaks={
            "version": "99.99.99", "licence": "MIT", "sha256": None})),
            encoding="utf-8")
        run = self.run_cli()
        self.assertEqual(run.returncode, 4, run.stdout + run.stderr)
        self.assertIn("gitleaks", run.stdout + run.stderr)

    def test_no_option_lets_the_caller_state_the_readings(self):
        """r49: the seam is the function's `observed`, not a command option."""
        run = self.run_cli("--observed", str(self.seen))
        self.assertEqual(run.returncode, 2, run.stdout + run.stderr)
        self.assertIn("--observed", run.stderr)


if __name__ == "__main__":
    unittest.main()
