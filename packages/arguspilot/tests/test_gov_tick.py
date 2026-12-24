#!/usr/bin/env python3
"""gov/tick.py: the governor's one tick (S7a P1).

AC11 (a store of another schema version refuses and pages), AC26 (the tick record
names the release revision across an update; bytecode writing off; no cache
prefix), the LED-4 sentence of table 5.1 row 664 that is this package's (a kill
after the page's write leaves one object and one row), the session-end pair
(`capture(final=True)` before `close_session`, zoned UTC, one absolute custody
folder) and the single-instance lock: two governors at once are impossible.

Red without the code it guards, as each case's docstring says; the ordering case
is red when the two calls are swapped, because the close then counts the store
before the capture has stored the message (mismatch = 1).

Run: python -m unittest discover -s packages/arguspilot/tests -p "test_gov_tick.py" -v
"""
import json
import os
import sqlite3
import subprocess
import sys
import time
import unittest
from pathlib import Path

_HERE = Path(__file__).resolve().parent
if str(_HERE) not in sys.path:
    sys.path.insert(0, str(_HERE))

import gov_kit  # noqa: E402
from gov_kit import Clock, GovCase  # noqa: E402

import adapter_doubles  # noqa: E402
import interfaces as ifc  # noqa: E402
import pages  # noqa: E402
import state_schema  # noqa: E402
import tick  # noqa: E402


def tick_events(conn):
    return [json.loads(row["payload"] or "{}")
            for row in conn.execute("SELECT * FROM events WHERE "
                                    "entity_type='tick' ORDER BY seq")]


def _plain(path):
    """A Windows path with no extended prefix, its 8.3 names resolved, casefolded.

    The runner's TEMP is an 8.3 (`SCR~1`) spelling while the copy is written in
    the long one, so the two strings can name one folder and differ.
    """
    text = os.path.abspath(str(path))
    if text.startswith("\\\\?\\"):
        text = text[4:]
    try:
        text = os.path.realpath(text)
    except OSError:
        pass
    return os.path.normcase(text)


class GovernorCase(GovCase):
    """A governor over the temporary root, with the gate's own tracker."""

    def setUp(self):
        super().setUp()
        self.fake = adapter_doubles.StrictTracker()
        conn = self.store()
        gov_kit.Roots.mark_incidents_migrated(conn)
        self.gate_conn = conn
        self.conn = conn

    def gated(self, fake=None):
        return gov_kit.gated(fake or self.fake, self.gate_conn)

    def governor(self, **config):
        body = self.roots.config(**config)
        return tick.Governor(body, tracker=self.gated(), clock=self.clock)

    def run_tick(self, governor=None):
        governor = self.governor() if governor is None else governor
        try:
            return governor.run_tick()
        finally:
            governor.close()


class Schema(GovCase):
    """AC11: a store of another schema version refuses, and pages."""

    def test_another_version_refuses_and_pages(self):
        """Red when it opens, or refuses without a page.

        The page cannot be a ledger row — the store that would hold it is the one
        that refused — so it is spilled under the state root, and the next tick
        with a store of this version records it.
        """
        newer = self.roots.newer_store()
        newer.close()
        fake = adapter_doubles.StrictTracker()
        rail = sqlite3.connect(str(self.roots.db))
        try:
            # a bare tracker: the incident gate cannot answer for a store of
            # another version, so the page's own scan is the check that runs
            governor = tick.Governor(self.roots.config(), tracker=fake,
                                     clock=self.clock)
            try:
                with self.assertRaises(tick.GovRefused) as caught:
                    governor.run_tick()
            finally:
                governor.close()
        finally:
            rail.close()
        self.assertEqual(caught.exception.code, ifc.SCHEMA_REFUSED)
        self.assertEqual(caught.exception.report.schema["code"], "schema_newer")
        delivered = caught.exception.report.pages
        self.assertEqual(len(delivered), 1, delivered)
        self.assertEqual(delivered[0]["state"], "delivered")
        entries, unreadable = pages.spilled(str(self.roots.state))
        self.assertEqual(unreadable, [])
        self.assertEqual(len(entries), 1)
        self.assertEqual(entries[0]["checked"], "scan",
                         "the page names the check that answered")
        self.assertEqual(entries[0]["comment_id"], delivered[0]["comment_id"])
        comments = fake.read_comments(adapter_doubles.TICKET)
        self.assertEqual(len(comments), 1)
        self.assertIn(entries[0]["key"], comments[0].body)

        # the next tick has a store of this version: it records the spilled page
        self.roots.db.unlink()
        conn = self.store()
        gov_kit.Roots.mark_incidents_migrated(conn)
        governor = tick.Governor(self.roots.config(), tracker=fake,
                                 clock=self.clock)
        try:
            report = governor.run_tick()
        finally:
            governor.close()
        self.assertEqual(report.schema["state"], "opened")
        recorded = [json.loads(row["payload"])
                    for row in conn.execute(
                        "SELECT payload FROM events WHERE entity_type='page'")]
        self.assertEqual(len(recorded), 1)
        self.assertEqual(recorded[0]["comment_id"], entries[0]["comment_id"])
        self.assertEqual(pages.spilled(str(self.roots.state))[0], [])


class Record(GovernorCase):
    """AC26: the record names the revision, before and after an update."""

    def test_the_record_names_the_revision_across_an_update(self):
        """Red when the record is unnamed, or a cache prefix is set."""
        first = self.run_tick()
        records = tick_events(self.conn)
        self.assertEqual(len(records), 1, records)
        self.assertEqual(records[0]["release_revision"], gov_kit.REVISION)
        self.assertIsNone(records[0]["previous_release_revision"])
        self.assertEqual(records[0]["schema_version"],
                         state_schema.CONTROL_VERSION)
        self.assertTrue(records[0]["bytecode"]["dont_write"])
        self.assertIsNone(records[0]["bytecode"]["cache_prefix"])
        self.assertGreater(records[0]["comparison"]["elapsed_ns"], 0)
        board = json.loads((Path(self.roots.state) / "snapshot.json")
                           .read_text(encoding="utf-8"))
        self.assertEqual(board["tick"], first.tick,
                         "the record names the tick the board carries")

        self.roots.write_release("r-2", {"gov/tick.py": "the next tick\n"})
        self.roots.authorize("r-2")
        second = self.run_tick()
        records = tick_events(self.conn)
        self.assertEqual(len(records), 2)
        self.assertEqual(records[1]["release_revision"], "r-2")
        self.assertEqual(records[1]["previous_release_revision"],
                         gov_kit.REVISION)
        self.assertGreater(second.tick, first.tick)

    def test_a_cache_prefix_refuses_the_tick(self):
        """R22: bytecode outside the lock is not run."""
        os.environ["PYTHONPYCACHEPREFIX"] = str(self.roots.tmp / "pycache")
        with self.assertRaises(tick.GovRefused) as caught:
            self.run_tick()
        self.assertEqual(caught.exception.code, ifc.POLICY_REFUSED)
        self.assertIn("PYTHONPYCACHEPREFIX", caught.exception.detail)

    def test_a_changed_file_stops_and_pages(self):
        """STO-1: a changed release file is not a pass; the tick pages it."""
        (self.roots.release / "gov" / "tick.py").write_text("changed\n",
                                                           encoding="utf-8")
        report = self.run_tick()
        self.assertFalse(report.release["ok"])
        self.assertEqual(report.release["changed"], ["gov/tick.py"])
        self.assertEqual(len(report.pages), 1, report.pages)
        self.assertEqual(report.pages[0]["state"], "delivered")


class Killed(GovCase):
    """Row 664: a kill after the page's write leaves one object and one row."""

    class Dies(adapter_doubles.StrictTracker):
        """Writes the comment, then dies the way a killed governor does."""

        die = True

        def comment(self, key, body, intent_key):
            delivery = super().comment(key, body, intent_key)
            if self.die:
                type(self).die = False
                raise KeyboardInterrupt("the governor was killed after the write")
            return delivery

    def test_a_kill_after_each_write_leaves_one_object_one_row(self):
        """Red when the retry writes a second object: the key must find it."""
        fake = self.Dies()
        conn = self.roots.store()
        self.addCleanup(conn.close)
        gov_kit.Roots.mark_incidents_migrated(conn)
        governor = tick.Governor(self.roots.config(),
                                 tracker=gov_kit.gated(fake, conn),
                                 clock=self.clock)
        (self.roots.release / "gov" / "tick.py").write_text("changed\n",
                                                           encoding="utf-8")
        try:
            report = governor.run_tick()
            self.fail("the kill did not happen; the tick reported %r"
                      % (report.pages,))
        except KeyboardInterrupt:
            pass
        finally:
            governor.close()
        comments = fake.read_comments(adapter_doubles.TICKET)
        self.assertEqual(len(comments), 1, "the write landed before the kill")

        governor = tick.Governor(self.roots.config(),
                                 tracker=gov_kit.gated(fake, conn),
                                 clock=self.clock)
        try:
            report = governor.run_tick()
        finally:
            governor.close()
        self.assertFalse(report.release["ok"])
        comments = fake.read_comments(adapter_doubles.TICKET)
        self.assertEqual(len(comments), 1,
                         "a second page was written for one intent")
        intents = conn.execute("SELECT * FROM remote_write_intents").fetchall()
        self.assertEqual(len(intents), 1)
        self.assertEqual(intents[0]["state"], "CONFIRMED")
        results = conn.execute("SELECT * FROM remote_write_results").fetchall()
        self.assertEqual(len(results), 1)
        self.assertEqual(results[0]["outcome"], "LANDED")
        events = [json.loads(row["payload"]) for row in conn.execute(
            "SELECT payload FROM events WHERE entity_type='page'")]
        self.assertEqual(len(events), 1, events)
        self.assertEqual(events[0]["comment_id"], comments[0].comment_id)


class Session(GovernorCase):
    """The session-end pair: capture(final=True) first, then the close."""

    LOG = ('{"type": "context.append_message", "message": {"role": "user", '
           '"id": "m-1", "content": "an owner message"}}\n')

    def _marker(self, sid, log, trace):
        self.conn.execute(
            "INSERT INTO sessions(sid, name, state) VALUES(?, ?, 'active')",
            (sid, ">> s7a/test"))
        folder = Path(self.roots.state) / "ended"
        folder.mkdir(parents=True, exist_ok=True)
        (folder / ("%s.json" % sid)).write_text(json.dumps(
            {"sid": sid, "log": str(log), "trace": str(trace)}),
            encoding="utf-8")

    def test_capture_final_comes_before_the_close_and_the_copy_is_one_folder(self):
        """Red when the close runs first: the count then mismatches (1, not 0).

        The close counts the store against the copy of the host log; the message
        is in the log and only the final capture stores it, so the order is shown
        by `mismatch` rather than by mocking either call.
        """
        sid = "sess-1"
        log = self.roots.tmp / "session-1" / "wire.jsonl"
        log.parent.mkdir(parents=True, exist_ok=True)
        log.write_text(self.LOG, encoding="utf-8")
        trace = log.parent / "trace.db"
        trace_conn = state_schema.open_trace(trace, create=True)
        trace_conn.close()
        self._marker(sid, log, trace)

        report = self.run_tick()
        self.assertEqual(len(report.sessions), 1, report.sessions)
        closed = report.sessions[0]
        self.assertEqual(closed["state"], "closed", closed)
        self.assertEqual(closed["comparison"]["match"], True, closed)
        # the one custody folder, compared the way Windows spells it: the runner's
        # TEMP may be an extended (`\\?\`) path while the copy is written plain
        self.assertTrue(_plain(closed["copy"]["path"]).startswith(
            _plain(self.roots.custody) + os.sep), closed["copy"])
        self.assertTrue(os.path.isabs(closed["copy"]["path"]))
        self.assertTrue(closed["at"].endswith("+00:00"), closed["at"])
        stored = self.conn.execute(
            "SELECT * FROM session_counts WHERE sid=?", (sid,)).fetchone()
        self.assertIsNotNone(stored)
        self.assertEqual(stored["mismatch"], 0)
        self.assertFalse((Path(self.roots.state) / "ended"
                          / ("%s.json" % sid)).exists(),
                         "a finished session leaves no marker")

    def test_a_half_done_marker_is_finished_by_the_next_tick(self):
        """A tick that dies after the capture must leave the close to the next."""
        sid = "sess-2"
        log = self.roots.tmp / "session-2" / "wire.jsonl"
        log.parent.mkdir(parents=True, exist_ok=True)
        log.write_text(self.LOG, encoding="utf-8")
        trace = log.parent / "trace.db"
        state_schema.open_trace(trace, create=True).close()
        self._marker(sid, log, trace)

        governor = self.governor()
        try:
            broken = governor.end_session
            governor.end_session = lambda *a, **k: (_ for _ in ()).throw(
                ifc.InterfaceRefused("owner_count", "close_session",
                                     ifc.LOCK_HELD, "the store was busy"))
            first = governor._end_sessions()
        finally:
            governor.close()
        self.assertEqual(first[0]["state"], "failed")
        self.assertTrue((Path(self.roots.state) / "ended"
                         / ("%s.json" % sid)).exists())
        second = self.run_tick()
        self.assertEqual(second.sessions[0]["state"], "closed")


class Lock(GovernorCase):
    """GOV-6/STO-2: one governor at a time, by the OS."""

    CHILD = (
        "import sys, time\n"
        "sys.path.insert(0, sys.argv[1])\n"
        "sys.path.insert(0, sys.argv[2])\n"
        "import tick\n"
        "lock = tick.GovernorLock()\n"
        "print('held' if lock.acquire() else 'refused', flush=True)\n"
        "time.sleep(float(sys.argv[3]))\n"
    )

    def test_two_governors_at_once_is_impossible(self):
        """Red when the lock is a file or a promise: the second tick would run."""
        first = tick.GovernorLock()
        self.assertTrue(first.acquire())
        second = tick.GovernorLock()
        self.assertFalse(second.acquire(),
                         "a second instance of the mutex was granted")
        self.assertTrue(first.release())

        script = self.roots.tmp / "holder.py"
        script.write_text(self.CHILD, encoding="utf-8")
        child = subprocess.Popen(
            [sys.executable, "-X", "utf8", str(script),
             str(gov_kit.PKG), str(gov_kit.GOV), "10"],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        self.addCleanup(_stop, child)
        line = child.stdout.readline().strip()
        if line != "held":            # read the error only when there is one:
            self.fail("the child did not take the mutex: %r %r"
                      % (line, child.stderr.read()))   # waiting on a pipe blocks
        probe = tick.GovernorLock()
        self.assertFalse(probe.acquire(),
                         "the child process does not hold the mutex")
        self.addCleanup(probe.release)
        with self.assertRaises(tick.GovRefused) as caught:
            self.run_tick()
        self.assertEqual(caught.exception.code, ifc.LEASE_HELD)
        self.assertIn("another governor", str(caught.exception))


def _stop(process):
    try:
        if process.poll() is None:
            process.kill()
        process.wait(timeout=10)
    except Exception:
        pass
    for stream in (process.stdout, process.stderr):
        try:
            if stream is not None:
                stream.close()
        except Exception:
            pass


class Normal(GovernorCase):
    """The ordinary way: a real request, the real stores, one whole tick."""

    def test_the_ordinary_way_end_to_end(self):
        import ledger as ledger_module
        ledger_module.Ledger(conn=self.conn).create_ticket(
            self.conn, adapter_doubles.TICKET, "the seeded ticket",
            at="2026-12-24T00:00:00+00:00")
        gov_kit.write_request(self.roots, "sess-lead", "req-1", "reconcile",
                              payload={"ticket_key": adapter_doubles.TICKET})
        report = self.run_tick()
        self.assertEqual(report.spool["answers"], 1, report.named)
        self.assertEqual(report.spool["named"], 0, report.named)
        answer = gov_kit.answer(self.roots, "sess-lead", "req-1")
        self.assertIsNotNone(answer, "the answer file is the sender's only reply")
        self.assertTrue(answer.ok, answer)
        row = self.conn.execute("SELECT * FROM spool_requests WHERE "
                                "sid='sess-lead' AND request_id='req-1'").fetchone()
        self.assertNotEqual(row["state"], "received")
        snapshot = json.loads((Path(self.roots.state)
                               / "snapshot.json").read_text(encoding="utf-8"))
        self.assertEqual(snapshot["tick"], report.tick)
        self.assertIn(adapter_doubles.TICKET, snapshot["payload"]["tickets"])
        self.assertEqual(len(tick_events(self.conn)), 1)


if __name__ == "__main__":
    unittest.main()
