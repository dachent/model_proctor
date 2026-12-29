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
import hashlib
import json
import os
import sys
import time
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
import owner_count  # noqa: E402
import state_schema  # noqa: E402
import tick  # noqa: E402

LANE = "s7a/lane-a"
LOG = ('{"type": "context.append_message", "message": {"role": "user", '
       '"id": "m-1", "content": "an owner message"}}\n')


def synthetic():
    """A provider-key shape, assembled at run time: no literal in this file."""
    tail = uuid.uuid4().hex + uuid.uuid4().hex[:8]
    return "".join(["s", "k", "-", "live", "-"]) + tail


def staging_folder(custody):
    """STO-4: inside this project's own custody root, on custody's own volume."""
    return Path(custody) / owner_count.STAGING_DIR


def staged_files(custody):
    folder = staging_folder(custody)
    return sorted(one.name for one in folder.glob("*.log")) if \
        folder.is_dir() else []


def custody_files(custody):
    folder = Path(custody)
    if not folder.is_dir():
        return []
    return sorted(str(one) for one in folder.rglob("*") if one.is_file())


class Base(GovCase):
    def session(self, sid, text, lane=LANE):
        """A session's log, its trace, its row, and the end marker the tick reads."""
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
        (folder / ("%s.json" % sid)).write_text(json.dumps(
            {"sid": sid, "log": str(log), "trace": str(trace)}), encoding="utf-8")
        return log

    def store_folder(self):
        return str(Path(self.roots.db).parent)

    def event(self, sid, prefix):
        row = self.conn.execute(
            "SELECT payload FROM events WHERE entity_type='session' AND "
            "entity_id=? AND id LIKE ? ORDER BY seq DESC LIMIT 1",
            (sid, prefix)).fetchone()
        return "" if row is None else str(row["payload"])


class Scan(Base):
    """A hit in the staged bytes opens one incident, and nothing enters custody."""

    def test_a_synthetic_key_opens_one_incident_and_blocks_the_lane(self):
        sid = "sess-scan-hit"
        key = synthetic()
        log = self.session(sid, LOG + '{"text":"key %s"}\n' % key)
        governor = self.governor()
        report = self.tick(governor)
        closed = report.sessions[0]
        self.assertEqual(closed["state"], "closed", closed)
        scan = closed["scan"]
        self.assertEqual(scan["state"], "incident", scan)
        self.assertTrue(scan["rules"], scan)
        # STO-4: the scan ran BEFORE custody -- the copy is withheld, names the
        # host's own log and its digest, and custody holds no byte of it
        copy = closed["copy"]
        self.assertEqual(copy["state"], "withheld", copy)
        self.assertEqual(gov_kit.plain(copy["path"]), gov_kit.plain(log), copy)
        self.assertEqual(copy["incident"], scan["incident"], copy)
        self.assertEqual(copy["sha256"], hashlib.sha256(log.read_bytes()).hexdigest(),
                         copy)
        self.assertEqual(custody_files(self.roots.custody), [], "custody is not "
                         "empty after a hit")
        self.assertEqual(staged_files(self.roots.custody), [],
                         "the staging file stays behind")
        # the close still happened, and the owner-message comparison too
        self.assertIn("match", closed["comparison"], closed["comparison"])
        # the event says what was withheld, and never the hit's text
        event = self.event(sid, "session_end:%")
        self.assertNotIn(key, event, "the hit's text is in the event")
        self.assertNotIn(key, json.dumps(incidents.open_incidents(
            self.store_folder(), lane=LANE)), "the hit's text is in the incident")

        rows = incidents.open_incidents(self.store_folder(), lane=LANE)
        self.assertEqual(len(rows), 1, rows)
        self.assertEqual(rows[0]["id"], scan["incident"])
        self.assertEqual(rows[0]["session"], sid)
        # the incident names the host's own log: a removed staging file would
        # block nothing
        self.assertEqual(gov_kit.plain(rows[0]["target"]), gov_kit.plain(log),
                         rows)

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

    def test_the_start_sweeps_a_dead_closes_staged_file(self):
        """Finding 6: what a killed close left is swept by the start; a running
        close's file (young) is not, and a hit leaves none of its own."""
        folder = staging_folder(self.roots.custody)
        folder.mkdir(parents=True, exist_ok=True)
        dead = folder / ("dead-session.1-aaaa.log")
        dead.write_bytes(b"a killed close's bytes")
        old = time.time() - 2 * owner_count.STAGING_AGE_S
        os.utime(dead, (old, old))
        live = folder / ("live-session.2-bbbb.log")
        live.write_bytes(b"a close writing now")
        self.governor()
        self.assertFalse(dead.exists(), "the start did not sweep")
        self.assertTrue(live.is_file(), "a live close's file was swept")

    def test_a_scan_that_could_not_be_made_withholds_the_copy_too(self):
        """STO-4: custody of something that could not be scanned is not allowed."""
        sid = "sess-scan-unreadable"
        log = self.session(sid, LOG)
        governor = self.governor()
        # a policy the engine refuses: the scan is not made, and is not 'clean'
        original = type(governor).page_policy
        self.addCleanup(setattr, type(governor), "page_policy", original)
        type(governor).page_policy = property(lambda _self: {"scan": "no-engine"})
        closed = self.tick(governor).sessions[0]
        self.assertEqual(closed["state"], "closed", closed)
        self.assertEqual(closed["scan"]["state"], "refused", closed["scan"])
        self.assertEqual(closed["copy"]["state"], "withheld", closed["copy"])
        self.assertEqual(custody_files(self.roots.custody), [])
        rows = incidents.open_incidents(self.store_folder(), lane=LANE)
        self.assertEqual(len(rows), 1, rows)
        self.assertEqual(rows[0]["rules"], ["scan_refused"], rows)


class NoLane(Base):
    """STO-4 r17 finding 4: a session with no lane is scanned all the same.

    A clean copy goes into custody as any other close's; a hit has no lane to
    block, so it is opened on `tick.NO_LANE` — visible on the incident page,
    which lists every open incident — and the copy is withheld.
    """

    def test_a_clean_lane_less_log_goes_into_custody(self):
        sid = "sess-no-lane-clean"
        log = self.session(sid, LOG, lane=None)
        closed = self.tick(self.governor()).sessions[0]
        self.assertEqual(closed["state"], "closed", closed)
        self.assertEqual(closed["scan"]["state"], "clean", closed["scan"])
        self.assertNotEqual(closed["copy"].get("state"), "withheld",
                            closed["copy"])
        placed = Path(closed["copy"]["path"])
        self.assertTrue(placed.is_file(), closed["copy"])
        self.assertEqual(hashlib.sha256(placed.read_bytes()).hexdigest(),
                         closed["copy"]["sha256"])
        self.assertEqual(len(custody_files(self.roots.custody)), 1)

    def test_a_hit_in_a_lane_less_session_is_paged_and_withheld(self):
        key = synthetic()
        sid = "sess-no-lane-hit"
        log = self.session(sid, LOG + '{"text":"key %s"}\n' % key, lane=None)
        governor = self.governor()
        closed = self.tick(governor).sessions[0]
        self.assertEqual(closed["scan"]["state"], "incident", closed["scan"])
        self.assertEqual(closed["copy"]["state"], "withheld", closed["copy"])
        rows = incidents.open_incidents(self.store_folder())
        self.assertEqual(len(rows), 1, rows)
        self.assertEqual(rows[0]["lane"], tick.NO_LANE, rows)
        self.assertEqual(rows[0]["id"], closed["scan"]["incident"], rows)
        self.assertEqual(custody_files(self.roots.custody), [])
        self.assertEqual(staged_files(self.roots.custody), [])
        self.assertNotIn(key, self.event(sid, "session_end:%"))
        # visible: the incident page names it on the next tick
        nxt = self.tick(governor)
        pages = [one for one in nxt.pages if one.get("code") == "open_incident"]
        self.assertEqual(len(pages), 1, nxt.pages)
        self.assertEqual(pages[0]["state"], "delivered", pages)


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
