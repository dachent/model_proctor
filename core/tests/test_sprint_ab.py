#!/usr/bin/env python3
"""What the acceptance file cannot see: the planted check's own honesty, `declare
--write`, and the R5 table as the data the code reads.

Everything else the old file tested is covered, with the real command line, by
`test_ab_acceptance.py` (HonestSprints, Declared, NotCovered, Completeness,
Admission, ManifestAndRecord, PinnedCheck, PlantedAndOutputs, Declare,
TwoSprints, Store and the reported Attempts defect); it was deleted rather than
kept beside it.
"""
import contextlib
import hashlib
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

_HERE = Path(__file__).resolve().parent
_CORE = _HERE.parent
sys.path.insert(0, str(_CORE))
sys.path.insert(0, str(_HERE))

import ab_acceptance_lib as lib  # noqa: E402
import ab_cli  # noqa: E402
import ab_files  # noqa: E402
import ab_table  # noqa: E402
import sprint_ab  # noqa: E402


def digest(data):
    return hashlib.sha256(data).hexdigest()


class PlantedCheck(unittest.TestCase):
    """The planted check must fail when the comparison cannot see the change."""

    def setUp(self):
        self.work = Path(tempfile.mkdtemp(prefix="s11-plant-test-"))
        self.folder = self.work / "out"
        (self.folder / "replay").mkdir(parents=True)
        self.data = b'{"r1": 1}\n'
        (self.folder / "replay" / "r1.json").write_bytes(self.data)

    def tearDown(self):
        import shutil
        shutil.rmtree(self.work, ignore_errors=True)

    def test_an_honest_arm_is_planted_and_named(self):
        arm = {"folder": str(self.folder),
               "outputs": {"replay/r1.json": digest(self.data)}}
        found, untried = ab_files.plant(arm, ["replay/r1.json"],
                                     self.work / "a", sprint_ab.compare_arms)
        self.assertTrue(found)
        self.assertEqual(untried, [])

    def test_an_arm_whose_comparison_cannot_see_the_change_is_not_checked(self):
        """Red: the check answers `done` without comparing anything."""
        blind = self.data + b"\nplanted\n"
        arm = {"folder": str(self.folder),
               "outputs": {"replay/r1.json": digest(blind)}}
        found, untried = ab_files.plant(arm, ["replay/r1.json"],
                                     self.work / "b", sprint_ab.compare_arms)
        self.assertFalse(found)
        self.assertEqual(untried, ["replay/r1.json"])


class Rows(unittest.TestCase):
    def test_every_row_of_the_table_is_data_the_code_reads(self):
        """Red: the table and the code drift apart and nobody notices."""
        effects = {row[3] for row in ab_table.R5_TABLE} | \
                  {row[4] for row in ab_table.R5_TABLE}
        self.assertEqual(effects, {"ok", "fail", "not_measured", "FAIL"})
        for row in ab_table.R5_TABLE:
            self.assertEqual(len(row), 5, row)


class DeclareWrites(unittest.TestCase):
    """`declare --write` puts the rows it printed into the file it named."""

    @classmethod
    def setUpClass(cls):
        cls.shop = lib.Shop()

    @classmethod
    def tearDownClass(cls):
        cls.shop.close()

    def test_it_writes_the_file_it_names(self):
        line = self.shop.line()
        step = line.branch(11, {lib.TEXT: '{"label": 2}\n'})
        self.shop.flush()
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = ab_cli.main(["declare", "--repo", str(self.shop.repo),
                                "--base", line.base, "--head", step, "--pr", "11",
                                "--write"])
        self.assertEqual(code, 0, err.getvalue())
        answer = json.loads(out.getvalue())
        written = Path(self.shop.repo) / answer["path"]
        self.assertTrue(written.is_file())
        self.assertEqual(json.loads(written.read_text(encoding="utf-8")),
                         answer["rows"])
        self.assertIn({"test": lib.TEXT, "kind": "changed"}, answer["rows"])


class Console(unittest.TestCase):
    """The verdict must not depend on what the console can encode.

    A tool that answers PASS and then exits 1 on a file name is wrong. The child
    is started with neither PYTHONUTF8 nor PYTHONIOENCODING (a normal Windows
    pipe), and again with PYTHONIOENCODING=cp1252, which cannot hold Cyrillic.
    """

    @classmethod
    def setUpClass(cls):
        cls.shop = lib.Shop()

    @classmethod
    def tearDownClass(cls):
        cls.shop.close()

    def run_tool(self, *args, extra=None):
        env = {key: value for key, value in os.environ.items()
               if key not in ("PYTHONUTF8", "PYTHONIOENCODING")}
        env.update(extra or {})
        return subprocess.run(
            [sys.executable, "-B", str(_CORE / "sprint_ab.py"),
             *[str(one) for one in args]],
            capture_output=True, env=env, timeout=300)

    def test_a_name_the_console_cannot_encode_does_not_kill_the_command(self):
        """Red: a PASS or a FAIL costs exit 1 and a traceback because of a file name."""
        name = "pear/tests/test_\u0441\u0430\u0434.py"
        line = self.shop.line(files={name: lib.tests("Sad", "test_a")})
        line.pr(11, {name: lib.tests("Sad", "test_a", note="x")})
        self.shop.flush()
        one = lib.Evidence(line)
        self.assertEqual(one.collect().exit, 0)
        for label, extra in (("neither variable", {}),
                             ("cp1252", {"PYTHONIOENCODING": "cp1252"})):
            with self.subTest(label):
                done = self.run_tool("compare", one.record, "--json-out",
                                     one.dir / "verdict.json", extra=extra)
                err = done.stderr.decode("utf-8", "replace")
                self.assertNotIn("Traceback", err, err[-600:])
                self.assertEqual(done.returncode, 1, err[-600:])
                self.assertIn(b"FAIL", done.stdout)
                json.loads((one.dir / "verdict.json").read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()
