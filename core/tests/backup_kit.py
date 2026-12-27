#!/usr/bin/env python3
"""backup_kit -- the shared fixtures of `test_backup.py` and `test_backup_recipe.py`.

Split out so neither test file runs long: the two files together hold every case,
and this module holds `Base`, the fixture rows and the worker scripts.
"""
import hashlib
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "core"))
_HERE = Path(__file__).resolve().parent
if str(_HERE) not in sys.path:
    sys.path.insert(0, str(_HERE))

import backup  # noqa: E402
import interfaces as ifc  # noqa: E402
import ledger  # noqa: E402
import state_schema as schema  # noqa: E402

NOW = "2026-12-21T00:00:00"


def sha256(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()

class Base(unittest.TestCase):
    """An empty store is made once per class and copied: the schema build is the
    expensive part, and every case only needs a file with that schema in it."""

    @classmethod
    def setUpClass(cls):
        cls.template_dir = Path(tempfile.mkdtemp(prefix="bvh-backup-tpl-"))
        cls.empty = cls.template_dir / "empty.db"
        made = ledger.Ledger.create(cls.empty, at=NOW)
        made.close()

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.template_dir, ignore_errors=True)

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="bvh-backup-"))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.db = self.tmp / "state" / "control.db"

    def store(self, path=None, events=3, autocheckpoint=None):
        target = Path(path or self.db)
        if not target.exists():
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(type(self).empty, target)
        store = ledger.Ledger.open(target)
        self.addCleanup(store.close)
        conn = store.connection()
        if autocheckpoint is not None:
            conn.execute("PRAGMA wal_autocheckpoint=%d" % autocheckpoint)
        for number in range(1, events + 1):
            store.append(conn, ifc.Event(
                event_id="EV-%d" % number, kind="note", entity_type="ticket",
                entity_id="PROJ-1", at=NOW), number - 1)
        return store

    def ids(self, path=None):
        store = ledger.Ledger.open(path or self.db)
        try:
            return [event.event_id for event in store.events("ticket", "PROJ-1")]
        finally:
            store.close()

    def trio(self):
        return sorted(path.name for path in self.db.parent.iterdir()
                      if path.name.startswith("control.db"))


WORKER = r'''
import os
import sys

sys.path.insert(0, sys.argv[1])
import backup, ledger

store = ledger.Ledger.open(sys.argv[2])


class Dying:
    """The copy dies mid-way, as a killed process or a full disk would."""

    def __init__(self, real):
        self.real = real

    def backup(self, destination):
        os._exit(9)

    def __getattr__(self, name):
        return getattr(self.real, name)


class Store:
    def __init__(self, real):
        self.real = real

    def connection(self):
        return Dying(self.real.connection())

    def append(self, *args, **kwargs):
        return self.real.append(*args, **kwargs)

    def chain_head(self, conn):
        return self.real.chain_head(conn)


backup.take(Store(store), sys.argv[3], at="2026-12-21T00:00:00")
'''


KILLER = r'''
import os
import sys

sys.path.insert(0, sys.argv[1])
import backup

target, source, stop = sys.argv[2], sys.argv[3], int(sys.argv[4])
trio = {str(target), str(target) + "-wal", str(target) + "-shm"}
real = os.replace
moves = [0]


def dying(first, second):
    result = real(first, second)
    if str(first) in trio:
        moves[0] += 1
        if moves[0] == stop:
            os._exit(7)
    return result


backup.os.replace = dying
backup.restore(source, target, at="2026-12-21T00:00:00", replace=True)
'''


UNRECORDED = r'''
import os
import sys

sys.path.insert(0, sys.argv[1])
import backup, ledger

store = ledger.Ledger.open(sys.argv[2])
backup._write_record = lambda *args, **kwargs: os._exit(8)
backup.take(store, sys.argv[3], at="2026-12-21T00:00:00")
'''


WRITER = r'''
import os
import sys
import time

sys.path.insert(0, sys.argv[1])
import interfaces as ifc
import ledger

path, ready = sys.argv[2:4]
store = ledger.Ledger.open(path)
conn = store.connection()
conn.execute("PRAGMA wal_autocheckpoint=0")
number = 0
open(ready, "w", encoding="utf-8").close()
deadline = time.time() + 30
while time.time() < deadline:
    try:
        store.append(conn, ifc.Event(event_id="W-%d" % number, kind="note",
                                     entity_type="ticket", entity_id="PROJ-1",
                                     at="2026-12-21T00:00:00"), number)
    except Exception:
        pass
    number += 1
    time.sleep(0.1)
'''


class ReplyHost:
    def __init__(self):
        manifest = (ROOT / "docs/g0/manifest.json").read_bytes()
        parsed = json.loads(manifest.decode("utf-8"))
        self.blobs = {"docs/g0/manifest.json": manifest}
        for entry in parsed["scopes"]:
            self.blobs[entry["file"]] = (ROOT / entry["file"]).read_bytes()

    def read_blob(self, rev, path):
        return self.blobs[path]
