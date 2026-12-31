#!/usr/bin/env python3
"""LED-6 R20 (G-6): the governor's prompts to child sessions are recorded too.

A child's order and the word to its parent are sent by `gov/child_sessions.py`
through the same host, so they are the governor's own prompts: they are recorded
before the send and marked sent after it, by the same functions a lane's start and
wake use. Without that record the child's order is another holder's message when
its session closes.

This node runs the real `Governor.tick()`: one lane starts, a child request opens
a child and tells the parent, and the child's session is closed through a marker.
"""
import json
import sys
import time
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

from gov_kit import GovCase  # noqa: E402

import adapter_doubles  # noqa: E402
import interfaces as ifc  # noqa: E402
import test_wire_readiness as kit  # noqa: E402

TICKET = adapter_doubles.TICKET
LANE = "s7a/lane-a"
ORDER = "Do the one subtask: read the fixture and answer with its key.\n"


def world(case):
    class Harness(GovCase):
        def runTest(self):
            pass

    made = Harness()
    made.setUp()
    case.addCleanup(made._tidy)
    return made


def prompt_rows(case, sid):
    rows = []
    for row in case.conn.execute(
            "SELECT payload FROM events WHERE entity_type='prompt' "
            "ORDER BY seq"):
        try:
            body = json.loads(row["payload"] or "{}")
        except ValueError:
            continue
        if isinstance(body, dict) and body.get("sid") == sid:
            rows.append(body)
    return rows


def sent(rows, prompt_id):
    return [one for one in rows if one.get("prompt_id") == prompt_id
            and one.get("state") == "sent"]


class AChildPromptIsRecorded(unittest.TestCase):
    """The child's order and the parent's notice stand in the record."""

    def test_the_childs_order_and_the_parents_notice_are_recorded_and_counted(self):
        import owner_input
        import state_schema
        case = world(self)
        governor = case.governor(project=kit.project())
        kit.seed_owner_plan(case, governor)
        started = [one for one in case.tick(governor).dispatch.get("started")
                   or () if one.get("lane") == LANE][0]
        parent = started["session_id"]
        import state_service
        request = ifc.StateRequest(
            request_id="r-child-1", sid=parent, verb="child",
            register_revision=0, ticket_key=TICKET,
            payload={"parent": parent, "purpose": "one subtask",
                     "order": ORDER},
            requested_at=governor.now(), resume_hash=None)
        state_service.write_request(governor.spool, request)
        opened = [one for one in case.tick(governor).spool.get("children") or ()
                  if one.get("state") == "opened"][0]
        child_sid = opened["child_sid"]
        order_id = "child-order-%s" % child_sid
        notice_id = "child-%s" % child_sid
        child_rows = prompt_rows(case, child_sid)
        self.assertEqual(sorted(one.get("state") for one in child_rows),
                         ["about_to_send", "sent"], child_rows)
        child_sent = sent(child_rows, order_id)
        self.assertEqual(len(child_sent), 1, child_rows)
        self.assertEqual(child_sent[0].get("text_sha256"),
                         owner_input.text_hash(ORDER), child_sent)
        parent_rows = prompt_rows(case, parent)
        notice = sent(parent_rows, notice_id)
        self.assertEqual(len(notice), 1, parent_rows)
        self.assertTrue(notice[0].get("text_sha256"), notice)
        # the child's own close counts its order as the governor's prompt
        later = int(time.time() * 1000) + 60000
        folder = case.roots.tmp / child_sid
        folder.mkdir(parents=True, exist_ok=True)
        log = folder / "wire.jsonl"
        log.write_text(json.dumps(
            {"type": "context.append_message", "time": later,
             "message": {"role": "user", "id": order_id,
                         "content": ORDER}}) + "\n", encoding="utf-8")
        trace = folder / "trace.db"
        state_schema.open_trace(trace, create=True).close()
        marker = Path(case.roots.state) / "ended" / ("%s.json" % child_sid)
        marker.parent.mkdir(parents=True, exist_ok=True)
        marker.write_text(json.dumps({"sid": child_sid, "log": str(log),
                                      "trace": str(trace)}), encoding="utf-8")
        case.tick(governor)
        self.assertFalse(marker.exists(), "the child was not closed")
        counts = dict(case.conn.execute(
            "SELECT owner_messages, governor_prompts, unattributed, mismatch "
            "FROM session_counts WHERE sid=? ORDER BY rowid DESC LIMIT 1",
            (child_sid,)).fetchone())
        self.assertEqual(counts["governor_prompts"], 1, counts)
        self.assertEqual(counts["unattributed"], 0, counts)


if __name__ == "__main__":
    unittest.main()
