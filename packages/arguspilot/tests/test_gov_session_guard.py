#!/usr/bin/env python3
"""One session's fault is that session's, and one stage's fault is that stage's.

STO-4 r18 (`judge/second-s4c.md` findings 1-4): a close that cannot be made, a
marker whose session id is not one path component, and a stage that fails for an
exception type nobody listed must not end the tick — the asks, the closing stage,
the backup, the board and the beats still run — and the condition is paged once,
cleared by the first tick it is not true. Every test here runs the shipped tick
over the `fake` adapter family and a real control store.

  * `CloseRefused` — one marker whose log cannot be read as a session and one
    that closes: the tick completes, the good one closes, the bad one is a named
    row, one page, no repeat page, and the condition clears when it is gone;
  * `BadId` — a marker whose `sid` is `../escape` is set aside and named, nothing
    is written outside the custody root, and the tick goes on;
  * `StageFaults` — a `RuntimeError` (not a typed refusal) from the cap reading,
    the planner, the lease sweep and the page writer leaves each stage with its
    own named answer and the tick alive.

Run: python -m unittest discover -s packages/arguspilot/tests -p "test_gov_session_guard.py" -v
"""
import json
import sys
import unittest
from pathlib import Path

_HERE = Path(__file__).resolve().parent
if str(_HERE) not in sys.path:
    sys.path.insert(0, str(_HERE))

import gov_kit  # noqa: E402
from gov_kit import GovCase  # noqa: E402

import pages  # noqa: E402
import state_schema  # noqa: E402

LANE = "s7a/lane-a"
LOG = ('{"type": "context.append_message", "message": {"role": "user", '
       '"id": "m-1", "content": "an owner message"}}\n')


class Base(GovCase):
    def marker(self, sid, text=LOG, lane=LANE, body=None):
        """A session's row, its log and trace, and the end marker the tick reads."""
        log = self.roots.tmp / sid / "wire.jsonl"
        log.parent.mkdir(parents=True, exist_ok=True)
        log.write_text(text, encoding="utf-8")
        trace = log.parent / "trace.db"
        state_schema.open_trace(trace, create=True).close()
        self.conn.execute(
            "INSERT INTO sessions(sid, name, state, lane) VALUES(?, ?, 'active', "
            "?)", (sid, ">> %s" % LANE, lane))
        self.conn.commit()
        folder = Path(self.roots.state) / "ended"
        folder.mkdir(parents=True, exist_ok=True)
        document = body if body is not None else {
            "sid": sid, "log": str(log), "trace": str(trace)}
        target = folder / ("%s.json" % sid)
        target.write_text(json.dumps(document), encoding="utf-8")
        return target, log

    def ended(self):
        folder = Path(self.roots.state) / "ended"
        return sorted(one.name for one in folder.glob("*")) if \
            folder.is_dir() else []

    def page_events(self, key):
        row = self.conn.execute(
            "SELECT COUNT(*) FROM events WHERE entity_type='page' AND "
            "entity_id=?", (key,)).fetchone()
        return row[0]


class CloseRefused(Base):
    """One session that cannot be closed is a row, a page, and nothing more."""

    def test_one_unclosable_session_does_not_end_the_tick(self):
        good, _ = self.marker("sess-good")
        bad, _ = self.marker("sess-bad", text="")
        governor = self.governor()
        report = self.tick(governor)
        # the bad one is its own row, with the code its refusal carried
        rows = {one.get("sid"): one for one in report.sessions}
        self.assertEqual(rows["sess-bad"]["state"], "failed", rows)
        self.assertTrue(rows["sess-bad"]["code"], rows["sess-bad"])
        # the good one closed, and the stages after the session stage ran
        self.assertEqual(rows["sess-good"]["state"], "closed", rows)
        self.assertFalse(report.refused, report.refused)
        self.assertTrue(report.dispatch, "the dispatch stage did not run")
        self.assertTrue(report.backup, "the backup stage did not run")
        self.assertTrue(report.anchor, "the anchor stage did not run")
        self.assertTrue(report.heartbeat, "the beat did not run")
        # one page, and the next tick does not post a second one
        first = [one for one in report.pages
                 if one.get("code") == "session_close_refused"]
        self.assertEqual(len(first), 1, report.pages)
        key = first[0]["key"]
        self.assertEqual(self.page_events(key), 1, "the page was not recorded")
        again = self.tick(governor)
        second = [one for one in again.pages
                  if one.get("code") == "session_close_refused"]
        self.assertEqual(len(second), 1, again.pages)
        self.assertEqual(second[0]["key"], key, "a second page was posted")
        self.assertEqual(self.page_events(key), 1, "a second page event")
        # the condition clears once the marker is gone (and the close is not tried)
        bad.unlink()
        third = self.tick(governor)
        closed = [one for one in third.conditions
                  if one.get("state") == "closed"]
        self.assertTrue(closed, third.conditions)


class BadId(Base):
    """A marker whose id is not one path component is set aside, never used."""

    def test_a_marker_with_a_parent_id_is_set_aside_and_named(self):
        marker, _ = self.marker("sess-id", body={
            "sid": "../escape",
            "log": str(self.roots.tmp / "sess-id" / "wire.jsonl"),
            "trace": str(self.roots.tmp / "sess-id" / "trace.db")})
        governor = self.governor()
        report = self.tick(governor)
        rows = [one for one in report.sessions if one.get("sid") == "../escape"]
        self.assertEqual(len(rows), 1, report.sessions)
        self.assertEqual(rows[0]["state"], "refused", rows)
        self.assertEqual(rows[0]["code"], "request_invalid", rows)
        self.assertNotIn(marker.name, self.ended(),
                         "the marker is still where the tick reads it")
        self.assertFalse((self.roots.tmp / "escape" / "wire.jsonl").exists(),
                         "a path was written from the id")
        self.assertFalse((Path(self.roots.custody).parent / "escape").exists(),
                         "a copy was written outside custody")
        paged = [one for one in report.pages
                 if one.get("code") == "session_close_refused"]
        self.assertEqual(len(paged), 1, report.pages)
        # and nothing is open for it on the tick after
        again = self.tick(governor)
        self.assertEqual([one for one in again.sessions
                          if one.get("sid") == "../escape"], [], again.sessions)


class StageFaults(Base):
    """A `RuntimeError` from a stage is that stage's answer, not the tick's end."""

    def fault(self, module, name, message="an unlisted fault"):
        original = getattr(module, name)

        def boom(*args, **kwargs):
            raise RuntimeError(message)
        setattr(module, name, boom)
        self.addCleanup(setattr, module, name, original)

    def test_the_cap_reading_of_an_unlisted_type_is_named(self):
        import tick as tick_module
        self.fault(tick_module, "reading_now")
        report = self.tick(self.governor())
        self.assertEqual(report.cap.get("state"), "refused", report.cap)
        self.assertTrue(report.heartbeat, "the tick did not reach its beat")

    def test_the_planner_of_an_unlisted_type_is_named(self):
        import planner
        self.fault(planner, "run")
        report = self.tick(self.governor())
        self.assertEqual(report.planner.get("state"), "refused", report.planner)
        self.assertTrue(report.heartbeat, "the tick did not reach its beat")

    def test_the_lease_sweep_of_an_unlisted_type_is_named(self):
        governor = self.governor()
        leases = governor.leases()
        original = type(leases).sweep_trash
        self.addCleanup(setattr, type(leases), "sweep_trash", original)

        def boom(self, days):
            raise RuntimeError("an unlisted fault")
        type(leases).sweep_trash = boom
        report = self.tick(governor)
        self.assertEqual(report.sweep.get("state"), "refused", report.sweep)
        self.assertTrue(report.heartbeat, "the tick did not reach its beat")

    def test_a_page_writer_of_an_unlisted_type_is_named(self):
        """A stage that pages keeps its answer; the page is the named fault."""
        # a marker that is not a marker: moved aside and paged
        self.marker("sess-page", body={"sid": "sess-page", "log": "", "trace": ""})
        self.fault(pages, "page")
        report = self.tick(self.governor())
        named = [one for one in report.named if "page" in one]
        self.assertTrue(named, report.named)
        self.assertEqual(named[0]["code"], "RuntimeError", named)
        self.assertTrue(report.heartbeat, "the tick did not reach its beat")


if __name__ == "__main__":
    unittest.main()
