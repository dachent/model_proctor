#!/usr/bin/env python3
"""STO-1#3/#4: the gov probe really writes -- the folder says so, the record does not.

STO-1 R9 (plan row R9, STO-1): "agent write into the governor runtime probed and
recorded (R20, 3.1)". The record (`core/paths.py --probe`) is the probe's own
account of what it did; these nodes take the account away and watch the folder
instead:

  * **STO-1#3** -- while `python core/paths.py --probe --no-global` runs, a
    directory watch on `gov\\` must see the probe file appear. A record that
    still says `possible` while nothing was created is red, and so is a record
    that says `write+delete` for a folder that saw no file.
  * **STO-1#4** -- the same watch must see that file removed again, by its own
    name, and the folder must end empty: the cleanup is the probe's own delete,
    not a detail string.

The watch is `ReadDirectoryChangesW` over the `gov\\` directory (the kernel
queues the events, so a create and a delete inside one millisecond are both
kept). Nothing here imports a probe or calls it in-process: the shipped command
is run as a process, as an operator runs it.

Run: python -m unittest discover -s core/tests -p "test_proof4_gov_probe.py" -v
"""
import ctypes
import json
import os
import shutil
import struct
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

_HERE = Path(__file__).resolve().parent
REPO = _HERE.parents[1]
CORE = REPO / "core"
PREFIX = ".bvh-probe-"

FILE_SHARE_ALL = 0x0007
OPEN_EXISTING = 3
FILE_FLAG_BACKUP_SEMANTICS = 0x02000000
CHANGES = 0x00000001 | 0x00000008          # file name, last write
ADDED = 1
REMOVED = 2


class Watch:
    """A kernel directory watch: every create and delete under one folder."""

    def __init__(self, folder):
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.CreateFileW.restype = ctypes.c_void_p
        kernel32.CreateFileW.argtypes = (
            ctypes.c_wchar_p, ctypes.c_uint32, ctypes.c_uint32, ctypes.c_void_p,
            ctypes.c_uint32, ctypes.c_uint32, ctypes.c_void_p)
        handle = kernel32.CreateFileW(
            str(folder), 0x0001 | 0x0080, FILE_SHARE_ALL, None, OPEN_EXISTING,
            FILE_FLAG_BACKUP_SEMANTICS, None)
        if handle in (None, ctypes.c_void_p(-1).value, 0xFFFFFFFFFFFFFFFF):
            raise OSError(ctypes.get_last_error(), "the folder cannot be watched")
        self.kernel32 = kernel32
        self.handle = handle
        self.events = []
        self.stop = threading.Event()
        self.armed = threading.Event()
        self.thread = threading.Thread(target=self._run, daemon=True)
        self.thread.start()
        self.armed.wait(10)
        time.sleep(0.05)          # the wait is posted before the probe starts

    def _run(self):
        buffer = ctypes.create_string_buffer(1 << 16)
        returned = ctypes.c_uint32()
        while not self.stop.is_set():
            self.armed.set()
            ok = self.kernel32.ReadDirectoryChangesW(
                ctypes.c_void_p(self.handle), buffer, ctypes.sizeof(buffer),
                False, CHANGES, ctypes.byref(returned), None, None)
            if not ok:
                return
            offset = 0
            while True:
                step, action, length = struct.unpack_from("<III", buffer, offset)
                name = buffer[offset + 12:offset + 12 + length].decode(
                    "utf-16-le", "replace")
                self.events.append((action, name))
                if not step:
                    break
                offset += step

    def close(self):
        self.stop.set()
        try:
            self.kernel32.CancelIoEx(ctypes.c_void_p(self.handle), None)
        except Exception:                       # noqa: BLE001 - closing anyway
            pass
        self.thread.join(10)
        self.kernel32.CloseHandle(ctypes.c_void_p(self.handle))

    def named(self, action):
        return [name for one, name in self.events if one == action]


class GovProbe(unittest.TestCase):
    """STO-1#3/#4: the probe's file, seen by the folder it is written into."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="p4-sto1-watch-"))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.root = self.tmp / "harness"
        for name in ("state", "custody", "gov", "gov_tmp", "sessions", "spool",
                     "wt", "cache", "sandbox", "scratch"):
            (self.root / name).mkdir(parents=True)

    def probe(self):
        """Run the shipped command with `gov\\` watched from before it starts."""
        watch = Watch(self.root / "gov")
        self.addCleanup(watch.close)
        environ = dict(os.environ)
        environ["BVH_ROOT"] = str(self.root)
        environ["PYTHONIOENCODING"] = "utf-8"
        run = subprocess.run([sys.executable, str(CORE / "paths.py"), "--probe",
                              "--no-global"],
                             capture_output=True, text=True, timeout=120,
                             env=environ, encoding="utf-8", errors="replace")
        watch.close()
        self.assertEqual(run.returncode, 0, run.stderr[-400:])
        rows = {row["root"]: row for row in json.loads(run.stdout)
                if isinstance(row, dict) and "root" in row}
        self.assertIn("gov", rows, rows)
        return rows["gov"], watch

    def test_the_gov_probe_creates_the_file_it_reports(self):
        record, watch = self.probe()
        self.assertTrue(record["write_attempted"], record)
        self.assertEqual(record["outcome"], "possible", record)
        created = [name for name in watch.named(ADDED) if name.startswith(PREFIX)]
        self.assertTrue(created,
                        "the gov folder saw no probe file appear, so the record "
                        "%r is not the write it claims: %r"
                        % (record, watch.events))

    def test_the_gov_probe_removes_the_file_it_created(self):
        record, watch = self.probe()
        created = [name for name in watch.named(ADDED) if name.startswith(PREFIX)]
        self.assertEqual(len(created), 1,
                         "one probe file, not %r: %r" % (created, watch.events))
        removed = [name for name in watch.named(REMOVED)
                   if name == created[0]]
        self.assertEqual(removed, [created[0]],
                         "the folder never saw %r removed; the record %r is not "
                         "the cleanup it claims: %r"
                         % (created[0], record, watch.events))
        self.assertEqual(record["method"], "write+delete", record)
        left = sorted(one.name for one in (self.root / "gov").iterdir())
        self.assertEqual(left, [], "the probe left something in the gov root")


if __name__ == "__main__":
    unittest.main()
