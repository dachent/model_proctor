#!/usr/bin/env python3
"""anchor_kit -- the shared fixtures of `test_anchor.py` and `test_anchor_lease.py`.

Split out so neither test file runs long: the two files together hold every case,
and this module holds the tracker doubles, the worker scripts and the `Base`.
"""
import dataclasses
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "core"))

import anchor  # noqa: E402
import backup  # noqa: E402
import interfaces as ifc  # noqa: E402
import lease_store  # noqa: E402
import ledger  # noqa: E402

NOW = "2026-12-21T00:00:00"
LATER = "2026-12-21T12:00:00"
ISSUE = "ISSUE-1"
OWN = "governor-bot"
OTHER = "some-agent"

class FakeTracker:
    """A recorded tracker: comments by key, and every failure the cases need."""

    def __init__(self):
        self.comments = []
        self.writes = 0
        self.down = False
        self.lose_reply = False
        self.reverse = False
        self.mode = None
        self.pending = None
        self.author = OWN
        self._clock = 0

    def comment(self, key, body, intent_key):
        mode, self.mode = self.mode, None
        if mode == "down" or self.down:
            raise ifc.InterfaceRefused("TrackerAdapter", "comment",
                                       ifc.ADAPTER_UNKNOWN,
                                       "down; nothing was written")
        self._clock += 1
        comment = ifc.Comment("c%d" % (len(self.comments) + 1), self.author,
                              "2026-12-21T00:%02d:00" % self._clock, body,
                              intent_key)
        if mode == "late":
            self.pending = comment
            raise ifc.InterfaceRefused("TrackerAdapter", "comment",
                                       ifc.ADAPTER_UNKNOWN, "timeout")
        self.comments.append(comment)
        self.writes += 1
        if mode == "kill":
            raise KeyboardInterrupt
        if mode == "lose" or self.lose_reply:
            self.lose_reply = False
            raise ifc.InterfaceRefused("TrackerAdapter", "comment",
                                       ifc.ADAPTER_UNKNOWN,
                                       "the reply was lost after the write")
        return ifc.Delivery("written", remote_id=comment.comment_id, key=intent_key)

    def add(self, body, key, author=OWN):
        self._clock += 1
        self.comments.append(ifc.Comment(
            "c%d" % (len(self.comments) + 1), author,
            "2026-12-21T00:%02d:00" % self._clock, body, key))
        self.writes += 1
        return self.comments[-1]

    def read_comments(self, key):
        return list(reversed(self.comments)) if self.reverse else list(self.comments)


class FileTracker:
    """A tracker in a file, so a killed child and this process share it."""

    def __init__(self, path):
        self.path = Path(path)
        self.writes = 0

    def comment(self, key, body, intent_key):
        comment_id = "c%020d" % time.time_ns()
        with open(self.path, "a", encoding="utf-8") as handle:
            handle.write(json.dumps([comment_id, "bot", "2026-12-21T00:00:00",
                                     body, intent_key]) + "\n")
        self.writes += 1
        return ifc.Delivery("written", remote_id=comment_id, key=intent_key)

    def read_comments(self, key):
        try:
            text = self.path.read_text(encoding="utf-8")
        except OSError:
            return []
        return [ifc.Comment(*json.loads(line)) for line in text.splitlines()]


KILLER = r'''
import json
import os
import sys
import time

sys.path.insert(0, sys.argv[1])
import anchor
import interfaces as ifc
import ledger
import lease_store

db, tracker, step = sys.argv[2], sys.argv[3], sys.argv[4]


class Tracker:
    def comment(self, key, body, intent_key):
        if step == "claimed":
            os._exit(7)
        cid = "c%020d" % time.time_ns()
        with open(tracker, "a", encoding="utf-8") as handle:
            handle.write(json.dumps([cid, "bot", "2026-12-21T00:00:00", body,
                                     intent_key]) + "\n")
        if step == "commented":
            os._exit(7)
        return ifc.Delivery("written", remote_id=cid, key=intent_key)

    def read_comments(self, key):
        try:
            text = open(tracker, encoding="utf-8").read()
        except OSError:
            return []
        rows = [ifc.Comment(*json.loads(line)) for line in text.splitlines()]
        if step == "read":
            os._exit(7)
        return rows


if step == "leased":
    real = lease_store.LeaseStore.acquire_remote_write

    def dying(self, *args, **kwargs):
        real(self, *args, **kwargs)
        os._exit(7)

    lease_store.LeaseStore.acquire_remote_write = dying
if step == "recorded":
    lease_store.LeaseStore.release = lambda self, *a, **k: os._exit(7)

store = ledger.Ledger.open(db)
anchor.post(store, Tracker(), "ISSUE-1", at="2026-12-21T00:00:00",
            author="bot", lease_seconds=1)
'''


WORKER = r'''
import json
import sys
import time

sys.path.insert(0, sys.argv[1])
import anchor
import interfaces as ifc
import ledger

db, tracker_path, before, after = (sys.argv[2], sys.argv[3],
                                   float(sys.argv[4]), float(sys.argv[5]))


class Tracker:
    def comment(self, key, body, intent_key):
        time.sleep(before)
        cid = "c%020d" % time.time_ns()
        with open(tracker_path, "a", encoding="utf-8") as handle:
            handle.write(json.dumps([cid, "governor-bot", "2026-12-21T00:00:00",
                                     body, intent_key]) + "\n")
        time.sleep(after)
        return ifc.Delivery("written", remote_id=cid, key=intent_key)

    def read_comments(self, key):
        try:
            text = open(tracker_path, encoding="utf-8").read()
        except OSError:
            return []
        return [ifc.Comment(*json.loads(line)) for line in text.splitlines()]


store = ledger.Ledger.open(db)
try:
    result = anchor.post(store, Tracker(), "ISSUE-1",
                         at="2026-12-21T00:00:00", author="governor-bot")
    print(json.dumps({"state": result.state}))
except ifc.InterfaceRefused as exc:
    print(json.dumps({"refused": exc.code}))
finally:
    store.close()
'''


class Base(unittest.TestCase):
    """An empty store is made once per class and copied: the schema build is the
    expensive part, and every case only needs a file with that schema in it."""

    @classmethod
    def setUpClass(cls):
        cls.template_dir = Path(tempfile.mkdtemp(prefix="bvh-anchor-tpl-"))
        cls.empty = cls.template_dir / "empty.db"
        made = ledger.Ledger.create(cls.empty, at=NOW)
        made.close()

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.template_dir, ignore_errors=True)

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="bvh-anchor-"))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)

    def store(self, name="control.db"):
        path = self.tmp / "state" / name
        path.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(type(self).empty, path)
        made = ledger.Ledger.open(path)
        self.addCleanup(made.close)
        made.p = path
        return made

    def history(self, store, rewritten=False, count=3, payload=None):
        conn = store.connection()
        for number in range(1, count + 1):
            body = dict(payload or {})
            if rewritten and number == 2:
                body = {"rewritten": True}
            store.append(conn, ifc.Event(
                event_id="EV-%d" % number, kind="state", entity_type="ticket",
                entity_id="PROJ-1", at=NOW, payload=body), number - 1)
        return store.chain_head(conn)

    def add(self, store, count=1):
        conn = store.connection()
        self._n = getattr(self, "_n", 0)
        for _ in range(count):
            self._n += 1
            revision = store.current_revision(conn, "note", "N-%d" % self._n)
            store.append(conn, ifc.Event(
                event_id="NOTE-%d" % self._n, kind="note", entity_type="note",
                entity_id="N-%d" % self._n, at=NOW), revision)

    def leases(self, store):
        """One lease handle per test: the store is one file, the handle one."""
        handle = getattr(self, "_leases", None)
        if handle is None:
            handle = lease_store.LeaseStore(store.p)
            self.addCleanup(handle.close)
            self._leases = handle
        return handle

    def forget_leases(self):
        handle = getattr(self, "_leases", None)
        if handle is not None:
            handle.close()
            self._leases = None

    def post(self, store, tracker, at=NOW, author=OWN, **kwargs):
        return anchor.post(store, tracker, ISSUE, at=at, author=author,
                           leases=self.leases(store), **kwargs)

    def pages(self, store):
        return store.connection().execute(
            "SELECT COUNT(*) FROM events WHERE kind='page'").fetchone()[0]

    def tamper(self, store, *statements):
        """Do what a rewrite does: lift the guards, change rows, put them back.

        A rewritten store is still a store this code opens: the attacker's
        change is in the *rows*, and the guards are as shipped. Leaving the
        guards off would refuse the store at the lease, and the case would prove
        the schema check instead of the chain check.
        """
        conn = store.connection()
        guards = [row[0] for row in conn.execute(
            "SELECT sql FROM sqlite_master WHERE type='trigger' AND tbl_name "
            "IN ('events', 'anchors') AND sql IS NOT NULL")]
        for name in ("events_no_update", "events_guard_upd",
                     "events_no_delete", "events_guard_del",
                     "anchors_guard_upd"):
            try:
                conn.execute("DROP TRIGGER " + name)
            except sqlite3.OperationalError:
                pass
        for statement in statements:
            conn.execute(statement)
        for sql in guards:
            try:
                conn.execute(sql)
            except sqlite3.OperationalError:
                pass

    @staticmethod
    def guard_sql(store, *names):
        """The stored DDL of the named triggers, for putting them back later."""
        conn = store.connection()
        return [row[0] for row in conn.execute(
            "SELECT sql FROM sqlite_master WHERE type='trigger' AND sql IS NOT "
            "NULL AND name IN (%s)" % ", ".join("?" * len(names)), names)]

    @staticmethod
    def lift(store, *names):
        """Drop the named guards (a rewrite does this to change its own rows)."""
        for name in names:
            try:
                store.connection().execute("DROP TRIGGER " + name)
            except sqlite3.OperationalError:
                pass

    @staticmethod
    def restore(store, guards):
        for sql in guards:
            try:
                store.connection().execute(sql)
            except sqlite3.OperationalError:
                pass

    def patch(self, store, record, state="confirmed"):
        """Put one anchor row into a store, as a restore carries it."""
        store.connection().execute(
            "INSERT INTO anchors(id, at, events_seq, chain_head, posted_readback, "
            "poster, confirmed_at, state) VALUES(?, ?, ?, ?, ?, 'governor', ?, "
            "?)", (record.anchor_id, NOW, record.seq, record.head,
                   record.posted_readback, NOW, state))

    def restored_pair(self):
        """A tracker one anchor ahead of the store the backup was restored from."""
        live = self.store("live.db")
        self.history(live)
        tracker = FakeTracker()
        first = self.post(live, tracker)
        self.assertEqual(first.state, "confirmed")
        self.add(live)
        second = self.post(live, tracker, at=LATER)
        self.assertEqual(second.state, "confirmed")
        restored = self.store("restored.db")
        self.history(restored)
        self.patch(restored, first)
        return restored, tracker
