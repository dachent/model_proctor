#!/usr/bin/env python3
"""RUN-2#2 and RUN-2#5: the kept brief is the one written, and it is checked.

Two nodes on shipped paths, both about the file the launcher hands a child:

  * `brief.write` reads the digest **back from the file** and refuses a mismatch
    (`brief_digest_mismatch`) — the read-back at `brief.py:247`. No product
    change: the node alters the bytes between the write and the read-back;
  * `run_lease` keeps that digest in its report and, before the child is started
    with the kept file's path in its argv, verifies the file again — one changed
    byte between the write and the child's start refuses the run (R24).

The launcher fixture is the suite's own (`test_run_lease.Harness`): a real git
tree with the shipped hook, an invented skills tree and the real launcher.

Run: python -m unittest discover -s packages/arguspilot/tests -p "test_o6_brief_kept.py" -v
"""
import sys
import unittest
from pathlib import Path

_HERE = Path(__file__).resolve().parent
_PKG = _HERE.parent
for _path in (_HERE, _PKG):
    if str(_path) not in sys.path:
        sys.path.insert(0, str(_path))

import brief as brief_mod  # noqa: E402
import run_lease  # noqa: E402
from test_run_lease import Harness, _temp  # noqa: E402

TEXT = ("# the brief\n\n"
        "1. Read the two files the task names.\n"
        "2. Write the answer to the output file.\n"
        "3. Say what was not done.\n")
LIMITS = {"timeout_s": "60", "lanes": "1"}


class ReadBack(unittest.TestCase):
    """brief.write's own read-back: the digest is of the file, not of the text."""

    def test_a_file_changed_between_the_write_and_the_read_back_is_refused(self):
        real = Path.write_bytes

        def changed(path, data):
            real(path, data + b"one more line, never in the document\n")

        with _temp(prefix="brief-readback-") as tmp:
            Path.write_bytes = changed
            try:
                with self.assertRaises(brief_mod.BriefRefused) as seen:
                    brief_mod.write(TEXT, tmp, session_id="s-1",
                                    output_file="report.json", limits=LIMITS)
            finally:
                Path.write_bytes = real
        self.assertEqual(seen.exception.code, "brief_digest_mismatch",
                         seen.exception)

    def test_the_clean_write_reads_back_its_own_digest(self):
        with _temp(prefix="brief-readback-ok-") as tmp:
            written = brief_mod.write(TEXT, tmp, session_id="s-1",
                                      output_file="report.json", limits=LIMITS)
            self.assertEqual(written.digest,
                             brief_mod.digest_of(written.path))
            brief_mod.verify(str(written.path), written.digest)


class KeptBrief(unittest.TestCase):
    """The launcher's kept brief is verified before the child is started on it."""

    def start(self, work, **extra):
        values = work.settings(
            out=work.root / "out", brief_text=TEXT, session_id="s-1",
            output_file="report.json", limits=dict(LIMITS),
            argv=work.child() + ["{brief}"])
        values.update(extra)
        return run_lease.start(**values)

    def test_a_changed_kept_brief_refuses_the_start(self):
        real = brief_mod.write

        def changed(*args, **kwargs):
            written = real(*args, **kwargs)
            written.path.write_bytes(
                written.path.read_bytes() + b"one more line, never in the brief\n")
            return written

        with _temp(prefix="brief-kept-") as tmp:
            work = Harness(tmp)
            work.ready()
            brief_mod.write = changed
            try:
                with self.assertRaises(run_lease.RunRefused) as seen:
                    self.start(work)
            finally:
                brief_mod.write = real
        self.assertEqual(seen.exception.code, "brief_digest_mismatch",
                         seen.exception)
        self.assertFalse(seen.exception.started, seen.exception)
        self.assertIsNone(work.marker(), "the child started on a changed brief")

    def test_the_clean_kept_brief_starts_the_child(self):
        with _temp(prefix="brief-kept-ok-") as tmp:
            work = Harness(tmp)
            work.ready()
            report = self.start(work)
            self.assertTrue(report.get("started"), report)
            brief = report.get("brief") or {}
            self.assertEqual(brief.get("digest"),
                             brief_mod.digest_of(brief.get("path") or ""),
                             brief)
            marker = work.marker()
            self.assertIsNotNone(marker, "the child never started")
            # the file the child was handed is the one whose digest is kept
            self.assertEqual(Path(marker.get("brief") or ""),
                             Path(brief.get("path") or ""), marker)


if __name__ == "__main__":
    unittest.main()
