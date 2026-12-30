#!/usr/bin/env python3
"""P4 (S7a-A): the dead-man page (GOV-1, 4.3a item 2).

The delivery is recorded as the fixture's read-back and `assured` is False: the
rule that delivers it off the machine is switched on in the owner's W1 sitting
(ruling Q8), so this test proves the page's own path and says so. The restart
belongs to the scheduled task (P6) and is only recorded here.

Run: python -m unittest discover -s packages/arguspilot/tests -v
"""
import hashlib
import json
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

from _support import PKG, REPO_ROOT

sys.path.insert(0, str(REPO_ROOT / "core"))
sys.path.insert(0, str(PKG / "gov"))

import deadman  # noqa: E402


def heartbeat_line(epoch, **over):
    record = {"v": 1, "ts": "2026-12-24T00:00:00", "epoch": epoch, "pid": 4242,
              "seq": 1, "stage": "tick"}
    record.update(over)
    return json.dumps(record)


class Tracker:
    """The page channel: a comment written, and read back by its id."""

    def __init__(self, answers=True, edit_body=False):
        self.comments = {}
        self.seq = 0
        self.answers = answers
        self.edit_body = edit_body
        self.delivered = []

    def deliver(self, payload):
        self.seq += 1
        comment_id = "c-%03d" % self.seq
        body = payload["body"]
        stored = hashlib.sha256(
            ("edited " + body if self.edit_body else body).encode("utf-8")
        ).hexdigest()
        self.comments[comment_id] = {"id": comment_id, "body_sha256": stored}
        self.delivered.append(payload)
        return {"comment_id": comment_id,
                "body_sha256": payload["body_sha256"]}

    def by_id(self, comment_id):
        if not self.answers:
            return {}
        return self.comments.get(comment_id)


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="bvh-s7a-deadman-"))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.path = self.tmp / "governor-heartbeat.jsonl"

    def write(self, *lines):
        self.path.write_text("\n".join(lines) + "\n", encoding="utf-8")


class Page(Base):
    def test_a_stale_governor_pages_and_restarts(self):
        self.write(heartbeat_line(1000.0))
        record, status = deadman.read_heartbeat(self.path)
        self.assertEqual(status, "ok")
        self.assertIsNone(deadman.decide(record, status, 1899.0)["page"],
                          "the page came before the window")
        decision = deadman.decide(record, status, 1901.0)
        self.assertEqual(decision["page"], "governor_stale")
        self.assertEqual(decision["silent_s"], 901.0)
        tracker = Tracker()
        page = deadman.page(decision, issue="issue-of-record",
                            at="2026-12-24T00:15:01+00:00",
                            deliver=tracker.deliver,
                            read_back=tracker.by_id)
        self.assertEqual(page["delivery"], "read_back",
                         "the page was not read back by its id")
        self.assertIn(page["comment_id"], tracker.comments)
        self.assertFalse(page["assured"],
                         "the delivery is shown although W1 has not run")
        self.assertEqual(page["restart"], "scheduled_task")
        self.assertIn("not written a heartbeat", tracker.delivered[0]["body"])

    def test_a_page_without_its_read_back_is_not_delivered(self):
        self.write(heartbeat_line(1000.0))
        decision = deadman.decide({"epoch": 1000.0}, "ok", 1901.0)
        quiet = Tracker(answers=False)
        no_read = deadman.page(decision, issue="i",
                               at="2026-12-24T00:15:01+00:00",
                               deliver=quiet.deliver)
        self.assertEqual(no_read["delivery"], "written",
                         "a written page counted as delivered")
        edited = Tracker(edit_body=True)
        changed = deadman.page(decision, issue="i",
                               at="2026-12-24T00:15:01+00:00",
                               deliver=edited.deliver, read_back=edited.by_id)
        self.assertEqual(changed["delivery"], "mismatch",
                         "a comment whose body changed read as delivered")
        silent = deadman.page(decision, issue="i",
                              at="2026-12-24T00:15:01+00:00",
                              deliver=lambda payload: {})
        self.assertEqual(silent["delivery"], "unknown")
        self.assertIsNone(silent["comment_id"])
        unanswered = Tracker(answers=False)
        unread = deadman.page(decision, issue="i",
                              at="2026-12-24T00:15:01+00:00",
                              deliver=unanswered.deliver,
                              read_back=unanswered.by_id)
        self.assertEqual(unread["delivery"], "unknown",
                         "a page whose read-back answered nothing counted as "
                         "delivered")


class Heartbeat(Base):
    def test_a_beat_row_carrying_a_separator_is_the_last_beat(self):
        """r45 (1): a U+2028 inside the last row does not hide it."""
        line = json.dumps({"v": 1, "epoch": 2000.0, "note": "a\u2028b"},
                          ensure_ascii=False)
        self.write(heartbeat_line(1000.0), line)
        record, status = deadman.read_heartbeat(self.path)
        self.assertEqual(status, "ok")
        self.assertEqual(record["epoch"], 2000.0,
                         "the row after the separator was read as an older beat")

    def test_a_half_last_line_is_read_and_a_missing_one_is_unknown(self):
        self.write(heartbeat_line(1000.0), '{"v": 1, "epoch":')
        record, status = deadman.read_heartbeat(self.path)
        self.assertEqual(status, "ok")
        self.assertEqual(record["epoch"], 1000.0)
        empty = self.tmp / "none.jsonl"
        record, status = deadman.read_heartbeat(empty)
        self.assertEqual(status, "absent")
        verdict = deadman.decide(record, status, 9e9)
        self.assertEqual(verdict["page"], deadman.PAGE_UNKNOWN,
                         "an absent heartbeat stayed silent")
        self.assertIsNone(verdict["stale"])
        self.write("not json at all")
        record, status = deadman.read_heartbeat(self.path)
        self.assertEqual(status, "corrupt")
        self.assertEqual(deadman.decide(record, status, 9e9)["page"],
                         deadman.PAGE_UNKNOWN)
        for record in ({"epoch": float("nan")}, {"epoch": 1e18},
                       {"epoch": "soon"}):
            self.assertEqual(deadman.decide(record, "ok", 9e9)["page"],
                             deadman.PAGE_UNKNOWN, record)


class BigEpoch(unittest.TestCase):
    def test_a_huge_or_odd_epoch_is_unknown_not_a_traceback(self):
        for record in ({"epoch": 10 ** 400}, {"epoch": float("inf")},
                       {"epoch": float("nan")}, {"epoch": -1 * 10 ** 400}):
            verdict = deadman.decide(record, "ok", 9e9)
            self.assertEqual(verdict["page"], deadman.PAGE_UNKNOWN, record)
