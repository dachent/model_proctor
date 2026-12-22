#!/usr/bin/env python3
"""core/gate_base.py: empty, missing and unreadable input fail with the counts.

CTL-2 (5 #20; 5.1 Neon R24 row: "one readable file among unreadable ones fails
with the counts"). The rule is not "the value looks wrong" but "the input was
not read whole", so most cases here are about the counts rather than the value.

Every fixture lives in a temporary directory; nothing is read from this
workstation's state, and the long-path case never touches the file system
because the path rule runs before any I/O.
"""
import importlib.util
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
MODULE = ROOT / "core" / "gate_base.py"


def load():
    spec = importlib.util.spec_from_file_location("_gate_base_under_test", MODULE)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class Base(unittest.TestCase):
    def setUp(self):
        self.mod = load()
        self.tmp = Path(tempfile.mkdtemp(prefix="ctl2-"))

    def tearDown(self):
        import shutil
        shutil.rmtree(self.tmp, ignore_errors=True)

    def write(self, name, text):
        path = self.tmp / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
        return path

    def source(self, name, path, **kw):
        return self.mod.Source(name, str(path), **kw)


class EmptyInput(Base):
    def test_an_empty_file_fails_with_its_counts(self):
        path = self.write("data.json", "")
        inputs = self.mod.read_inputs([self.source("data", path, kind="json-object")])
        self.assertEqual(inputs.counts(), {"found": 1, "read": 0, "failed": 1,
                                           "skipped": 0})
        self.assertEqual(inputs.failures()[0].code, "input_empty")
        with self.assertRaises(self.mod.InputRefused) as ctx:
            inputs.require()
        self.assertEqual(ctx.exception.code, "inputs_incomplete")
        self.assertEqual(ctx.exception.counts["failed"], 1)

    def test_whitespace_only_json_is_empty_not_an_empty_document(self):
        path = self.write("data.json", "  \n\t\n")
        inputs = self.mod.read_inputs([self.source("data", path, kind="json-object")])
        self.assertEqual(inputs.failures()[0].code, "input_empty")

    def test_no_input_at_all_is_a_failure(self):
        inputs = self.mod.read_inputs([])
        with self.assertRaises(self.mod.InputRefused) as ctx:
            inputs.require()
        self.assertEqual(ctx.exception.code, "inputs_none")


class MissingInput(Base):
    def test_a_required_input_that_is_absent_fails(self):
        inputs = self.mod.read_inputs([self.source("data", self.tmp / "nope.json")])
        self.assertEqual(inputs.failures()[0].code, "input_missing")
        self.assertEqual(inputs.counts()["found"], 0)
        with self.assertRaises(self.mod.InputRefused):
            inputs.require()

    def test_an_absent_optional_input_is_counted_apart(self):
        inputs = self.mod.read_inputs(
            [self.source("data", self.tmp / "nope.json", required=False),
             self.source("other", self.write("other.json", "{}"), kind="json-object")])
        self.assertEqual(inputs.counts()["skipped"], 1)
        self.assertEqual(inputs.counts()["failed"], 0)
        inputs.require()
        self.assertIsNone(inputs.value("data"))


class UnreadableInput(Base):
    def test_a_file_that_cannot_be_decoded_is_unreadable(self):
        path = self.tmp / "data.json"
        path.write_bytes(b"\xff\xfe\x00not utf-8")
        inputs = self.mod.read_inputs([self.source("data", path, kind="json-object")])
        self.assertEqual(inputs.failures()[0].code, "input_unreadable")
        self.assertGreater(inputs.failures()[0].read_bytes, 0)

    def test_a_directory_is_not_a_file(self):
        path = self.tmp / "dir.json"
        path.mkdir()
        inputs = self.mod.read_inputs([self.source("data", path)])
        self.assertEqual(inputs.failures()[0].code, "input_not_a_file")


class ShapeInput(Base):
    def test_an_array_where_an_object_is_required_fails(self):
        path = self.write("data.json", "[]")
        inputs = self.mod.read_inputs([self.source("data", path, kind="json-object")])
        self.assertEqual(inputs.failures()[0].code, "input_shape")

    def test_an_object_where_an_array_is_required_fails(self):
        path = self.write("data.json", "{}")
        inputs = self.mod.read_inputs([self.source("data", path, kind="json-array")])
        self.assertEqual(inputs.failures()[0].code, "input_shape")

    def test_broken_json_fails_instead_of_reading_as_empty(self):
        path = self.write("data.json", "{not json")
        inputs = self.mod.read_inputs([self.source("data", path, kind="json-object")])
        self.assertEqual(inputs.failures()[0].code, "input_shape")


class LongPath(Base):
    LONG = "x" * 300 + ".json"

    def test_an_unprefixed_long_path_fails_before_any_io(self):
        code, detail = self.mod.check_path("C:\\" + self.LONG, is_windows=True)
        self.assertEqual(code, "input_long_path")
        self.assertIn("MAX_PATH", detail)
        inputs = self.mod.read_inputs(
            [self.source("data", "C:\\" + self.LONG)], is_windows=True)
        self.assertEqual(inputs.failures()[0].code, "input_long_path")

    def test_the_prefixed_long_path_is_accepted(self):
        self.assertIsNone(self.mod.check_path("\\\\?\\C:\\" + self.LONG,
                                              is_windows=True))

    def test_a_prefixed_relative_path_fails(self):
        code, _ = self.mod.check_path("\\\\?\\" + self.LONG, is_windows=True)
        self.assertEqual(code, "input_long_path_relative")

    def test_a_short_path_is_unaffected(self):
        self.assertIsNone(self.mod.check_path("C:\\short.json", is_windows=True))


class CountsTest(Base):
    def test_one_readable_file_among_unreadable_ones_fails_with_the_counts(self):
        good = self.write("good.json", '{"a": 1}')
        bad = self.tmp / "bad.json"
        bad.write_bytes(b"\xff\xfe")
        inputs = self.mod.read_inputs(
            [self.source("good", good, kind="json-object"),
             self.source("bad", bad, kind="json-object")])
        self.assertEqual(inputs.counts(), {"found": 2, "read": 1, "failed": 1,
                                           "skipped": 0})
        with self.assertRaises(self.mod.InputRefused) as ctx:
            inputs.require()
        self.assertEqual(ctx.exception.code, "inputs_incomplete")
        self.assertIn("bad", ctx.exception.detail)
        self.assertEqual(ctx.exception.counts["read"], 1)
        self.assertEqual(ctx.exception.counts["found"], 2)

    def test_the_value_of_a_failed_row_cannot_be_read(self):
        inputs = self.mod.read_inputs(
            [self.source("data", self.tmp / "nope.json", required=False)])
        inputs.require()
        with self.assertRaises(self.mod.InputRefused):
            inputs.value("absent-name")

    def test_a_duplicate_name_is_refused(self):
        path = self.write("data.json", "{}")
        inputs = self.mod.read_inputs([self.source("data", path),
                                       self.source("data", path)])
        self.assertIn("input_duplicate_name",
                      [row.code for row in inputs.failures()])


class CliTest(Base):
    def run_cli(self, *args):
        return subprocess.run([sys.executable, str(MODULE), *args],
                              capture_output=True, text=True, timeout=120)

    def test_the_cli_exits_one_and_prints_the_counts(self):
        empty = self.write("empty.json", "")
        run = self.run_cli("--input", f"data={empty}", "--kind", "data=json-object")
        self.assertEqual(run.returncode, 1, run.stdout + run.stderr)
        report = json.loads(run.stdout)
        self.assertFalse(report["ok"])
        self.assertEqual(report["code"], "input_empty")
        self.assertEqual((report["found"], report["read"], report["failed"]),
                         (1, 0, 1))

    def test_the_cli_passes_a_good_input(self):
        good = self.write("good.json", '{"a": 1}')
        run = self.run_cli("--input", f"data={good}", "--kind", "data=json-object")
        self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
        self.assertTrue(json.loads(run.stdout)["ok"])

    def test_the_cli_check_path_reports_the_long_path(self):
        run = self.run_cli("--check-path", "C:\\" + LongPath.LONG)
        self.assertEqual(run.returncode, 1)
        self.assertEqual(json.loads(run.stdout)["code"], "input_long_path")


if __name__ == "__main__":
    unittest.main()
