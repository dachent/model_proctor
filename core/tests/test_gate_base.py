#!/usr/bin/env python3
"""core/gate_base.py: nothing read is a refusal, and every bad input has its code.

CTL-2 (5 #20; 5.1 Neon R24 row). Round 2 adds the cases the review found open: a
gate given nothing, a file named twice, a duplicate JSON key, NaN, a BOM, a
relative path that resolves past MAX_PATH, and an unknown `kind` that used to
raise out of the CLI.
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
        shutil.rmtree(self.tmp, ignore_errors=True)

    def write(self, name, text):
        path = self.tmp / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8", newline="")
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

    def test_whitespace_only_json_is_empty(self):
        path = self.write("data.json", "  \n\t\n")
        inputs = self.mod.read_inputs([self.source("data", path, kind="json-object")])
        self.assertEqual(inputs.failures()[0].code, "input_empty")

    def test_a_bom_only_file_is_empty(self):
        path = self.tmp / "bom.json"
        path.write_bytes(b"\xef\xbb\xbf")
        inputs = self.mod.read_inputs([self.source("data", path, kind="json-object")])
        self.assertEqual(inputs.failures()[0].code, "input_empty")


class EmptySet(Base):
    def test_no_input_at_all_is_a_failure(self):
        inputs = self.mod.read_inputs([])
        with self.assertRaises(self.mod.InputRefused) as ctx:
            inputs.require()
        self.assertEqual(ctx.exception.code, "inputs_none")

    def test_only_an_absent_optional_input_is_a_failure(self):
        inputs = self.mod.read_inputs(
            [self.source("data", self.tmp / "nope.json", required=False)])
        self.assertEqual(inputs.counts()["read"], 0)
        with self.assertRaises(self.mod.InputRefused) as ctx:
            inputs.require()
        self.assertEqual(ctx.exception.code, "inputs_none")

    def test_an_absent_optional_input_beside_a_read_one_is_fine(self):
        inputs = self.mod.read_inputs(
            [self.source("data", self.tmp / "nope.json", required=False),
             self.source("other", self.write("other.json", "{}"), kind="json-object")])
        self.assertEqual(inputs.counts()["skipped"], 1)
        inputs.require()


class MissingInput(Base):
    def test_a_required_input_that_is_absent_fails(self):
        inputs = self.mod.read_inputs([self.source("data", self.tmp / "nope.json")])
        self.assertEqual(inputs.failures()[0].code, "input_missing")
        with self.assertRaises(self.mod.InputRefused):
            inputs.require()


class UnreadableInput(Base):
    def test_a_file_that_cannot_be_decoded_is_unreadable(self):
        path = self.tmp / "data.json"
        path.write_bytes(b"\xff\xfe\x00not utf-8")
        inputs = self.mod.read_inputs([self.source("data", path, kind="json-object")])
        self.assertEqual(inputs.failures()[0].code, "input_unreadable")

    def test_a_directory_is_not_a_file(self):
        path = self.tmp / "dir.json"
        path.mkdir()
        inputs = self.mod.read_inputs([self.source("data", path)])
        self.assertEqual(inputs.failures()[0].code, "input_not_a_file")


class ShapeInput(Base):
    def test_an_array_where_an_object_is_required_fails(self):
        inputs = self.mod.read_inputs(
            [self.source("data", self.write("data.json", "[]"), kind="json-object")])
        self.assertEqual(inputs.failures()[0].code, "input_shape")

    def test_a_duplicate_key_is_not_a_document(self):
        inputs = self.mod.read_inputs(
            [self.source("data", self.write("data.json", '{"a": 1, "a": 2}'),
                         kind="json-object")])
        self.assertEqual(inputs.failures()[0].code, "input_shape")
        self.assertIn("duplicate key", inputs.failures()[0].detail)

    def test_a_non_json_constant_is_not_a_document(self):
        inputs = self.mod.read_inputs(
            [self.source("data", self.write("data.json", '{"a": NaN}'),
                         kind="json-object")])
        self.assertEqual(inputs.failures()[0].code, "input_shape")

    def test_a_bom_prefixed_document_is_read(self):
        path = self.tmp / "bom.json"
        path.write_bytes(b"\xef\xbb\xbf" + b'{"a": 1}')
        inputs = self.mod.read_inputs([self.source("data", path, kind="json-object")])
        self.assertEqual(inputs.value("data"), {"a": 1})

    def test_broken_json_fails_instead_of_reading_as_empty(self):
        inputs = self.mod.read_inputs(
            [self.source("data", self.write("data.json", "{not json"),
                         kind="json-object")])
        self.assertEqual(inputs.failures()[0].code, "input_shape")


class LongPath(Base):
    LONG = "x" * 300 + ".json"

    def test_an_unprefixed_long_path_fails_before_any_io(self):
        code, detail = self.mod.check_path("C:\\" + self.LONG, is_windows=True)
        self.assertEqual(code, "input_long_path")
        self.assertIn("MAX_PATH", detail)

    def test_the_prefixed_long_path_is_accepted(self):
        self.assertIsNone(self.mod.check_path("\\\\?\\C:\\" + self.LONG,
                                              is_windows=True))

    def test_a_prefixed_relative_path_fails(self):
        code, _ = self.mod.check_path("\\\\?\\" + self.LONG, is_windows=True)
        self.assertEqual(code, "input_long_path_relative")

    def test_a_relative_path_that_resolves_past_the_limit_fails(self):
        relative = ("a" * 100 + "/") * 2 + "b" * 40
        self.assertGreater(len(str(self.tmp / relative)), 260)
        code, _ = self.mod.check_path(str(self.tmp / relative), is_windows=True)
        self.assertEqual(code, "input_long_path")

    def test_a_long_path_through_the_reader_fails_with_its_counts(self):
        """CTL-2#0 (reviewed-neon part 2): the wiring, not only check_path.

        A long path passed to `read_inputs`/`read_required` fails before any I/O
        and the report's counts name it: unwiring `check_path` from `_read`
        leaves every other long-path test green.
        """
        long_path = "C:\\" + self.LONG
        source = self.mod.Source("long", long_path, kind="json-object")
        report = self.mod.read_inputs([source], is_windows=True)
        self.assertFalse(report.ok(), report.as_dict())
        result = report.row("long")
        self.assertEqual(result.code, "input_long_path", result)
        self.assertEqual(result.read_bytes, 0,
                         "the long path was read before the check")
        self.assertEqual(report.counts()["failed"], 1, report.counts())
        with self.assertRaises(self.mod.InputRefused) as caught:
            self.mod.read_required([source], is_windows=True)
        self.assertEqual(caught.exception.code, "inputs_incomplete")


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
        self.assertEqual(ctx.exception.counts["read"], 1)

    def test_the_same_file_twice_is_refused(self):
        path = self.write("data.json", "{}")
        inputs = self.mod.read_inputs([self.source("a", path), self.source("b", path)])
        self.assertIn("input_duplicate_path",
                      [row.code for row in inputs.failures()])

    def test_a_duplicate_name_is_refused(self):
        path = self.write("data.json", "{}")
        inputs = self.mod.read_inputs([self.source("data", path),
                                       self.source("data", path)])
        self.assertIn("input_duplicate_name",
                      [row.code for row in inputs.failures()])

    def test_an_unknown_kind_is_a_row_not_an_exception(self):
        path = self.write("data.json", "{}")
        inputs = self.mod.read_inputs([self.source("data", path, kind="yaml")])
        self.assertEqual(inputs.failures()[0].code, "input_unknown_kind")

    def test_the_value_of_a_failed_row_cannot_be_read(self):
        inputs = self.mod.read_inputs(
            [self.source("data", self.tmp / "nope.json", required=False)])
        with self.assertRaises(self.mod.InputRefused):
            inputs.value("absent-name")


class CliTest(Base):
    def run_cli(self, *args, cwd=None):
        return subprocess.run([sys.executable, str(MODULE), *args],
                              capture_output=True, text=True, timeout=120, cwd=cwd)

    def test_the_cli_exits_one_and_prints_the_counts(self):
        empty = self.write("empty.json", "")
        run = self.run_cli("--input", f"data={empty}", "--kind", "data=json-object")
        self.assertEqual(run.returncode, 1, run.stdout + run.stderr)
        report = json.loads(run.stdout)
        self.assertEqual(report["code"], "input_empty")
        self.assertEqual((report["found"], report["read"], report["failed"]),
                         (1, 0, 1))

    def test_the_cli_passes_a_good_input(self):
        good = self.write("good.json", '{"a": 1}')
        run = self.run_cli("--input", f"data={good}", "--kind", "data=json-object")
        self.assertEqual(run.returncode, 0, run.stdout + run.stderr)

    def test_the_cli_with_no_input_is_refused(self):
        run = self.run_cli()
        self.assertEqual(run.returncode, 1)
        self.assertEqual(json.loads(run.stdout)["code"], "inputs_none")

    def test_the_cli_refuses_an_unknown_kind(self):
        good = self.write("good.json", "{}")
        run = self.run_cli("--input", f"data={good}", "--kind", "data=yaml")
        self.assertEqual(run.returncode, 1)
        self.assertEqual(json.loads(run.stdout)["code"], "input_unknown_kind")

    def test_the_cli_check_path_reports_the_long_path(self):
        run = self.run_cli("--check-path", "C:\\" + LongPath.LONG)
        self.assertEqual(run.returncode, 1)
        self.assertEqual(json.loads(run.stdout)["code"], "input_long_path")

    def test_the_cli_check_path_resolves_a_relative_path(self):
        relative = ("a" * 100 + "/") * 2 + "b" * 40
        run = self.run_cli("--check-path", relative, cwd=str(self.tmp))
        self.assertEqual(run.returncode, 1)
        self.assertEqual(json.loads(run.stdout)["code"], "input_long_path")


if __name__ == "__main__":
    unittest.main()
