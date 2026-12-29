#!/usr/bin/env python3
"""The file-backed tracker is read while another process replaces the file.

Run: python -m unittest discover -s packages/arguspilot/tests -p "test_durable_tracker.py" -v
"""
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

_HERE = Path(__file__).resolve().parent
if str(_HERE) not in sys.path:
    sys.path.insert(0, str(_HERE))

import durable_tracker  # noqa: E402


class ReadDuringReplace(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="durable-"))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.tracker = durable_tracker.JsonTracker(self.tmp / "tracker.json",
                                                   {"PROJ-1": "In Progress"})

    def denied(self, times):
        """The file's reads are denied `times` times, as Windows does in a replace."""
        real, left = Path.read_text, [times]

        def read_text(path, *args, **kwargs):
            if path == self.tracker.path and left[0]:
                left[0] -= 1
                raise PermissionError(13, "Permission denied", str(path))
            return real(path, *args, **kwargs)

        sleep = mock.patch.object(durable_tracker.time, "sleep")
        return mock.patch.object(Path, "read_text", read_text), sleep

    def test_a_read_during_a_replace_waits_and_answers(self):
        reading, sleep = self.denied(2)
        with reading, sleep:
            self.assertEqual(self.tracker.read_ticket("PROJ-1").key, "PROJ-1")

    def test_a_file_that_stays_denied_is_an_error(self):
        reading, sleep = self.denied(1000)
        with reading, sleep, self.assertRaises(PermissionError):
            self.tracker.read_ticket("PROJ-1")


if __name__ == "__main__":
    unittest.main()
