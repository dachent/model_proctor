#!/usr/bin/env python3
"""core/quarantine.py: a same-tree flip quarantines, the serial list is reviewed.

CTL-5 (5 #10; 5.1 Sprint 2026-12 row, R24). The cases are the plan's own: the
flip, the re-trigger that tries to satisfy it, the load-sensitive test moved to
the `serial` list by a commit (which runs alone and decides there), the test that
fails alone (a failure), and an entry that claims the exception without its
ticket or its two logs.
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
MODULE = ROOT / "core" / "quarantine.py"
DIGEST = "a" * 64


def load():
    spec = importlib.util.spec_from_file_location("_quarantine_under_test", MODULE)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def run(name, outcome, sha="c1", tree="t1", alone=None):
    row = {"run_id": f"run-{name}", "sha": sha, "tree": tree, "outcome": outcome}
    if alone is not None:
        row["run_alone"] = alone
    return row


def serial_entry(**over):
    entry = {"test": "pkg/tests/test_x.py::T::t", "ticket": "PROJ-7",
             "commit": "c2", "logs": [DIGEST, DIGEST], "reason": "load-sensitive"}
    entry.update(over)
    return entry


class Base(unittest.TestCase):
    def setUp(self):
        self.mod = load()

    def decide(self, red=None, green=None, alone=None, entries=()):
        return self.mod.decide("pkg/tests/test_x.py::T::t",
                               red or run("red", "failed"),
                               green or run("green", "passed", sha="c2"),
                               alone=alone, serial_entries=entries)


class Flip(Base):
    def test_a_same_tree_flip_is_quarantined(self):
        verdict = self.decide()
        self.assertEqual(verdict["action"], "quarantine")
        self.assertEqual(verdict["code"], "same_tree_flip")
        self.assertIn("t1", verdict["detail"])

    def test_a_different_tree_is_not_a_flip(self):
        verdict = self.decide(green=run("green", "passed", sha="c9", tree="t9"))
        self.assertEqual(verdict["action"], "allow")
        self.assertEqual(verdict["code"], "different_tree")

    def test_a_first_run_that_passed_is_not_a_flip(self):
        verdict = self.decide(red=run("red", "passed"))
        self.assertEqual(verdict["code"], "red_run_not_failed")


class Retrigger(Base):
    def test_a_second_run_of_the_same_commit_is_not_a_pass(self):
        verdict = self.decide(green=run("green", "passed", sha="c1", tree="t1"))
        self.assertEqual(verdict["action"], "quarantine")
        self.assertEqual(verdict["code"], "retrigger_not_a_pass")


class Serial(Base):
    def test_an_entry_runs_the_test_alone_first(self):
        verdict = self.decide(entries=[serial_entry()])
        self.assertEqual(verdict["action"], "serial_run_alone")
        self.assertEqual(verdict["ticket"], "PROJ-7")

    def test_passing_alone_keeps_the_red_run_red(self):
        verdict = self.decide(entries=[serial_entry()],
                              alone=run("alone", "passed", alone=True))
        self.assertEqual(verdict["action"], "serial_passed")
        self.assertEqual(verdict["code"], "serial_passed")

    def test_a_test_that_also_fails_alone_stays_a_failure(self):
        verdict = self.decide(entries=[serial_entry()],
                              alone=run("alone", "failed", alone=True))
        self.assertEqual(verdict["action"], "fail")
        self.assertEqual(verdict["code"], "fails_alone")

    def test_an_alone_run_not_marked_alone_is_not_evidence(self):
        verdict = self.decide(entries=[serial_entry()],
                              alone=run("alone", "passed"))
        self.assertEqual(verdict["action"], "quarantine")
        self.assertEqual(verdict["code"], "serial_passed_unproven")

    def test_an_alone_run_on_another_tree_is_not_evidence(self):
        verdict = self.decide(entries=[serial_entry()],
                              alone=run("alone", "passed", tree="t9", alone=True))
        self.assertEqual(verdict["code"], "serial_passed_unproven")

    def test_an_entry_without_its_ticket_or_logs_is_refused(self):
        for broken in (serial_entry(ticket=""), serial_entry(logs=[DIGEST]),
                       serial_entry(logs=["not-a-digest", DIGEST])):
            with self.subTest(entry=broken):
                self.assertEqual(self.mod.entry_problem(broken),
                                 "serial_entry_incomplete")

    def test_a_complete_entry_has_no_problem(self):
        self.assertIsNone(self.mod.entry_problem(serial_entry()))


class List(Base):
    def setUp(self):
        super().setUp()
        self.tmp = Path(tempfile.mkdtemp(prefix="ctl5-"))

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def write(self, text, name="serial.json"):
        path = self.tmp / name
        path.write_text(text, encoding="utf-8")
        return path

    def test_a_missing_serial_list_is_refused_not_read_as_empty(self):
        with self.assertRaises(self.mod.QuarantineRefused) as ctx:
            self.mod.load_serial(self.tmp / "absent.json")
        self.assertEqual(ctx.exception.code, "serial_list_unreadable")

    def test_a_corrupt_serial_list_is_refused(self):
        path = self.write("[{")
        with self.assertRaises(self.mod.gate_base.InputRefused):
            self.mod.load_serial(path)

    def test_an_empty_list_is_legal(self):
        self.assertEqual(self.mod.load_serial(self.write("[]")), [])

    def test_a_list_with_an_incomplete_entry_is_refused(self):
        path = self.write(json.dumps([serial_entry(logs=[])]))
        with self.assertRaises(self.mod.QuarantineRefused) as ctx:
            self.mod.load_serial(path)
        self.assertEqual(ctx.exception.code, "serial_entry_incomplete")


class History(Base):
    def setUp(self):
        super().setUp()
        self.tmp = Path(tempfile.mkdtemp(prefix="ctl5-h-"))

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_an_empty_history_is_refused(self):
        with self.assertRaises(self.mod.QuarantineRefused) as ctx:
            self.mod.evaluate({"tests": []})
        self.assertEqual(ctx.exception.code, "document_shape")

    def test_a_history_without_test_rows_is_refused(self):
        with self.assertRaises(self.mod.QuarantineRefused):
            self.mod.evaluate({"tests": [{"test": "x"}]})

    def evaluate(self, document, entries=()):
        return self.mod.evaluate(document, entries)

    def test_the_gate_answer_counts_the_quarantined_tests(self):
        document = {"tests": [{"test": "a", "red": run("r", "failed"),
                               "green": run("g", "passed", sha="c2")}]}
        report = self.mod.evaluate(document)
        self.assertFalse(report["ok"])
        self.assertEqual(report["quarantined"], 1)
        self.assertEqual(report["code"], "same_tree_flip")

    def test_the_cli_exits_one_on_a_flip(self):
        history = self.tmp / "history.json"
        history.write_text(json.dumps({"tests": [
            {"test": "a", "red": run("r", "failed"),
             "green": run("g", "passed", sha="c2")}]}),
            encoding="utf-8")
        serial = self.tmp / "serial.json"
        serial.write_text("[]", encoding="utf-8")
        proc = subprocess.run([sys.executable, str(MODULE), "--history", str(history),
                               "--serial", str(serial)],
                              capture_output=True, text=True, timeout=120)
        self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
        self.assertEqual(json.loads(proc.stdout)["code"], "same_tree_flip")

    def test_the_cli_passes_a_serial_entry_that_passed_alone(self):
        history = self.tmp / "history.json"
        history.write_text(json.dumps({"tests": [
            {"test": serial_entry()["test"], "red": run("r", "failed"),
             "green": run("g", "passed"), "alone": run("a", "passed", alone=True)}]}),
            encoding="utf-8")
        serial = self.tmp / "serial.json"
        serial.write_text(json.dumps([serial_entry()]), encoding="utf-8")
        proc = subprocess.run([sys.executable, str(MODULE), "--history", str(history),
                               "--serial", str(serial)],
                              capture_output=True, text=True, timeout=120)
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertEqual(json.loads(proc.stdout)["code"], None)


if __name__ == "__main__":
    unittest.main()
