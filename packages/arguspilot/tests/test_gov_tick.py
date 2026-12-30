#!/usr/bin/env python3
"""gov/tick.py: the session-end pair, one governor per root, the ordinary way.

The rows this file keeps (the schema refusal and the release stop are the
driver's, `test_gov_accept.py`): `capture(final=True)` before `close_session`
and one close only, the two-process lock, and one real spool request answered
through the shipped path.

Run: python -m unittest discover -s packages/arguspilot/tests -p "test_gov_tick.py" -v
"""
import json
import os
import subprocess
import sys
import unittest
from pathlib import Path

_HERE = Path(__file__).resolve().parent
if str(_HERE) not in sys.path:
    sys.path.insert(0, str(_HERE))

import gov_kit  # noqa: E402
from gov_kit import GovCase  # noqa: E402

import adapter_doubles  # noqa: E402
import interfaces as ifc  # noqa: E402
import state_schema  # noqa: E402
import tick  # noqa: E402

LOG = ('{"type": "context.append_message", "message": {"role": "user", '
       '"id": "m-1", "content": "an owner message"}}\n')


class Session(GovCase):
    """The session-end pair: capture first, then one close, one earlier folder."""

    def _session(self, sid):
        log = self.roots.tmp / sid / "wire.jsonl"
        log.parent.mkdir(parents=True, exist_ok=True)
        log.write_text(LOG, encoding="utf-8")
        trace = log.parent / "trace.db"
        state_schema.open_trace(trace, create=True).close()
        self.conn.execute("INSERT INTO sessions(sid, name, state, lane) VALUES("
                          "?, ?, 'active', ?)",
                          (sid, ">> s7a/lane-a", "s7a/lane-a"))
        self.conn.commit()
        folder = Path(self.roots.state) / "ended"
        folder.mkdir(parents=True, exist_ok=True)
        (folder / ("%s.json" % sid)).write_text(json.dumps(
            {"sid": sid, "log": str(log), "trace": str(trace)}), encoding="utf-8")
        return log, trace

    def test_capture_final_comes_before_the_close(self):
        """Red when the close runs first: the comparison then mismatches."""
        sid = "sess-1"
        self._session(sid)
        report = self.tick(self.governor())
        closed = report.sessions[0]
        self.assertEqual(closed["state"], "closed", closed)
        self.assertEqual(closed["comparison"]["match"], True, closed)
        self.assertTrue(gov_kit.plain(closed["copy"]["path"]).startswith(
            gov_kit.plain(self.roots.custody) + os.sep), closed["copy"])
        self.assertTrue(closed["at"].endswith("Z"))
        row = self.conn.execute("SELECT * FROM session_counts WHERE sid=?",
                                (sid,)).fetchone()
        self.assertEqual(row["mismatch"], 0)

    def test_a_second_close_is_not_run(self):
        """Red without the check: the next tick would close the session twice."""
        sid = "sess-2"
        self._session(sid)
        governor = self.governor()
        first = self.tick(governor)
        self.assertEqual(first.sessions[0]["state"], "closed")
        again = governor.end_session(sid, first.sessions[0]["log"],
                                     first.sessions[0]["trace"])
        self.assertEqual(again["state"], "already_closed")
        rows = self.conn.execute("SELECT COUNT(*) FROM session_counts WHERE "
                                 "sid=?", (sid,)).fetchone()[0]
        self.assertEqual(rows, 1)


class Restart(GovCase):
    """GOV-1#4: a governor started again continues where it stopped.

    R10 puts the restart in the scheduled task's setting, and nothing here
    claims the task fired: what this shows is what the governor owes *when* it
    does — the same root and store, the next tick number, one close per session
    and a completed tick's beat — so a stale-tick page is answered by a working
    governor rather than by a second one starting from nothing.
    """

    def test_a_restarted_governor_continues_the_ledger_and_closes_once(self):
        sid = "sess-restart"
        log = self.roots.tmp / sid / "wire.jsonl"
        log.parent.mkdir(parents=True, exist_ok=True)
        log.write_text(LOG, encoding="utf-8")
        trace = log.parent / "trace.db"
        state_schema.open_trace(trace, create=True).close()
        self.conn.execute("INSERT INTO sessions(sid, name, state, lane) VALUES("
                          "?, ?, 'active', ?)", (sid, ">> s7a/lane-a",
                                                 "s7a/lane-a"))
        self.conn.commit()
        folder = Path(self.roots.state) / "ended"
        folder.mkdir(parents=True, exist_ok=True)
        (folder / ("%s.json" % sid)).write_text(json.dumps(
            {"sid": sid, "log": str(log), "trace": str(trace)}), encoding="utf-8")
        first = self.governor()
        before = self.conn.execute("SELECT COUNT(*) FROM events").fetchone()[0]
        one = self.tick(first)
        self.assertEqual(one.sessions[0]["state"], "closed", one.sessions)
        first.close()
        # the same root, started again: the lock released, the state continued
        second = self.governor()
        two = self.tick(second)
        self.assertGreater(two.tick, one.tick,
                           "the restarted governor started the tick count again")
        self.assertEqual(
            self.conn.execute("SELECT COUNT(DISTINCT tick) FROM snapshots")
            .fetchone()[0], two.tick,
            "a restart wrote a second snapshot for one tick")
        self.assertGreater(
            self.conn.execute("SELECT COUNT(*) FROM events").fetchone()[0],
            before, "the restart wrote nothing")
        # the beat's content, not only its presence: one completed tick's line,
        # the restarted tick's own number, in the file the dead-man reads
        beat = two.heartbeat or {}
        local = beat.get("local") or {}
        self.assertEqual(local.get("state"), "written", beat)
        self.assertEqual(int(local.get("tick") or 0), two.tick, beat)
        path = Path(local.get("path") or "")
        self.assertTrue(path.is_file(), beat)
        lines = [line for line in path.read_text(encoding="utf-8").splitlines()
                 if line.strip()]
        last = json.loads(lines[-1])
        self.assertEqual(int(last.get("tick")), two.tick, last)
        self.assertEqual(last.get("stage"), "tick_complete", last)
        self.assertTrue(str(last.get("ts") or "").endswith("Z"), last)
        self.assertEqual(int(last.get("pid")), os.getpid(), last)
        rows = self.conn.execute("SELECT COUNT(*) FROM session_counts WHERE "
                                 "sid=?", (sid,)).fetchone()[0]
        self.assertEqual(rows, 1, "the session was closed twice")
        self.assertFalse([one for one in two.sessions
                          if one.get("state") not in ("closed", "already_closed")],
                         two.sessions)


class Lock(GovCase):
    """B5: a second process on one root is refused, another root is not."""

    CHILD = (
        "import sys, json\n"
        "sys.path.insert(0, sys.argv[1])\n"
        "sys.path.insert(0, sys.argv[2])\n"
        "import tick\n"
        "try:\n"
        "    tick.Governor(json.loads(sys.argv[3]))\n"
        "    print('started', flush=True)\n"
        "except tick.GovRefused as exc:\n"
        "    print('refused ' + exc.code, flush=True)\n")

    def test_a_second_process_is_refused_and_another_root_is_not(self):
        self.governor()
        script = self.roots.tmp / "second.py"
        script.write_text(self.CHILD, encoding="utf-8")
        env = gov_kit.child_env()
        child = subprocess.run(
            [sys.executable, "-X", "utf8", str(script), str(gov_kit.PKG),
             str(gov_kit.GOV), json.dumps(self.roots.config())],
            capture_output=True, text=True, timeout=180, env=env)
        self.assertEqual(child.stdout.strip(), "refused lease_held",
                         child.stderr[-500:])
        other = gov_kit.Roots()
        self.addCleanup(other.close)
        conn = other.migrated_store()
        self.addCleanup(conn.close)
        second = tick.Governor(other.config())
        self.addCleanup(second.close)
        self.assertEqual(second.run_tick().schema["state"], "opened")


class Normal(GovCase):
    """The ordinary way: one real request, the board, the record."""

    def test_the_ordinary_way_end_to_end(self):
        import ledger as ledger_module
        import state_service
        ledger_module.Ledger(conn=self.conn).create_ticket(
            self.conn, adapter_doubles.TICKET, "the seeded ticket", at="")
        request = ifc.StateRequest(
            request_id="req-1", sid="sess-lead", verb="reconcile",
            register_revision=0, payload={"ticket_key": adapter_doubles.TICKET})
        state_service.write_request(self.roots.spool, request)
        report = self.tick(self.governor())
        self.assertEqual(report.spool["answers"], 1, report.spool["named"])
        answer = state_service.read_answer(self.roots.spool, "sess-lead", "req-1")
        self.assertTrue(answer.ok, answer)
        board = json.loads((Path(self.roots.state) / "snapshot.json")
                           .read_text(encoding="utf-8"))
        self.assertEqual(board["tick"], report.tick)
        self.assertIn(adapter_doubles.TICKET, board["payload"]["tickets"])
        self.assertEqual(len(gov_kit.events(self.conn, "tick")), 1)


if __name__ == "__main__":
    unittest.main()
