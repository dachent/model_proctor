#!/usr/bin/env python3
"""The session-end close scans the custody copy it took (STO-4, R11).

`incidents.scan_transcript` is the one entry point STO-4 names and, until the
tick called it, nothing in the product did: custody was copied on every close and
never read, so a synthetic key in a session's transcript opened no incident and
blocked no lane. Every test here runs the **shipped tick** over the `fake` adapter
family and a real control store:

  * `Scan` — a synthetic key in the transcript gives one incident on the
    session's lane, the custody copy is the file scanned, the shipped
    `outbound_gate.lane_refusal` (the call dispatch makes before a start and
    before a wake) refuses that lane, the incident is paged once on the next
    tick, and a third tick opens no second incident;
  * `Clean` — the same close over a transcript with no key reports `clean`,
    opens no incident and leaves the lane unblocked.

The key is built by concatenation, as the incidents suite builds it: no key
literal is written in this file.

Run: python -m unittest discover -s packages/arguspilot/tests -p "test_gov_incident_scan.py" -v
"""
import json
import os
import sys
import unittest
import uuid
from pathlib import Path

_HERE = Path(__file__).resolve().parent
if str(_HERE) not in sys.path:
    sys.path.insert(0, str(_HERE))

import gov_kit  # noqa: E402
from gov_kit import GovCase  # noqa: E402

import incidents  # noqa: E402
import outbound_gate  # noqa: E402
import state_schema  # noqa: E402

LANE = "s7a/lane-a"
LOG = ('{"type": "context.append_message", "message": {"role": "user", '
       '"id": "m-1", "content": "an owner message"}}\n')


def synthetic():
    """A provider-key shape, assembled at run time: no literal in this file."""
    tail = uuid.uuid4().hex + uuid.uuid4().hex[:8]
    return "".join(["s", "k", "-", "live", "-"]) + tail


class Base(GovCase):
    def session(self, sid, text):
        """A session's log, its trace, its row, and the end marker the tick reads."""
        log = self.roots.tmp / sid / "wire.jsonl"
        log.parent.mkdir(parents=True, exist_ok=True)
        log.write_text(text, encoding="utf-8")
        trace = log.parent / "trace.db"
        state_schema.open_trace(trace, create=True).close()
        self.conn.execute(
            "INSERT INTO sessions(sid, name, state, lane) VALUES(?, ?, 'active', "
            "?)", (sid, ">> %s" % LANE, LANE))
        self.conn.commit()
        folder = Path(self.roots.state) / "ended"
        folder.mkdir(parents=True, exist_ok=True)
        (folder / ("%s.json" % sid)).write_text(json.dumps(
            {"sid": sid, "log": str(log), "trace": str(trace)}), encoding="utf-8")
        return log

    def store_folder(self):
        return str(Path(self.roots.db).parent)


class Scan(Base):
    """A hit in the custody copy is one incident, and the lane is refused."""

    def test_a_synthetic_key_opens_one_incident_and_blocks_the_lane(self):
        sid = "sess-scan-hit"
        self.session(sid, LOG + '{"text":"key %s"}\n' % synthetic())
        governor = self.governor()
        report = self.tick(governor)
        closed = report.sessions[0]
        self.assertEqual(closed["state"], "closed", closed)
        scan = closed["scan"]
        self.assertEqual(scan["state"], "incident", scan)
        self.assertTrue(scan["rules"], scan)
        # the file scanned is the custody copy this close took
        self.assertTrue(gov_kit.plain(closed["copy"]["path"]).startswith(
            gov_kit.plain(self.roots.custody) + os.sep), closed["copy"])

        rows = incidents.open_incidents(self.store_folder(), lane=LANE)
        self.assertEqual(len(rows), 1, rows)
        self.assertEqual(rows[0]["id"], scan["incident"])
        self.assertEqual(rows[0]["session"], sid)

        # the call dispatch makes before a start or a wake: the lane is blocked
        blocked = outbound_gate.lane_refusal(self.conn, LANE, op="decide",
                                            target="t-1")
        self.assertIsNotNone(blocked, "the lane is not blocked")
        self.assertEqual(blocked.code, outbound_gate.LANE_BLOCKED)
        self.assertEqual(blocked.incident_ids, (scan["incident"],))

        # one page for the incident, on the tick after it opened
        nxt = self.tick(governor)
        pages = [one for one in nxt.pages if one.get("code") == "open_incident"]
        self.assertEqual(len(pages), 1, nxt.pages)
        self.assertEqual(pages[0]["state"], "delivered", pages)

        # and a further tick opens no second incident for the same session
        self.tick(governor)
        self.assertEqual(len(incidents.open_incidents(self.store_folder(),
                                                      lane=LANE)), 1)


class Clean(Base):
    """The twin: a transcript with no key opens nothing and blocks nothing."""

    def test_a_clean_transcript_is_reported_clean_and_blocks_no_lane(self):
        sid = "sess-scan-clean"
        self.session(sid, LOG)
        governor = self.governor()
        report = self.tick(governor)
        closed = report.sessions[0]
        self.assertEqual(closed["state"], "closed", closed)
        self.assertEqual(closed["scan"]["state"], "clean", closed["scan"])
        self.assertEqual(incidents.open_incidents(self.store_folder(),
                                                  lane=LANE), [])
        self.assertIsNone(outbound_gate.lane_refusal(self.conn, LANE,
                                                     op="decide", target="t-1"))
