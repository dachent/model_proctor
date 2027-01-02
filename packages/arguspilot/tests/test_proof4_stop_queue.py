#!/usr/bin/env python3
"""GOV-4#2: the queue in the read-back is the host's own answer, by its ids.

GOV-4 R20 (plan row 59): after the cancel, the read-back is "activity idle, no
queued prompt left". The earlier nodes read a host that drops its queue on the
cancel and a host that ignores the cancel with no queued prompt, so neither
could tell whether the `queued` field came back from the host or was the
reader's own empty tuple. This node makes the queue the **only** thing standing:

  * the lane's turn ends, so the session is idle and nothing else is left;
  * the host's own queue then holds one prompt -- read back over the host's HTTP
    endpoint, `governor.host.prompts(sid).queued`, before the tick that reads it;
  * the cancel is answered but not honoured (`ignore_cancel`), so the stop moves
    on with the queue still there;
  * the pass's read-back must carry that id (`["p-9"]`), the stop must not close,
    and the final answer is `given_up` naming a queued prompt.

A read-back that returns an empty queue no matter what the host says reports the
lane quiet and closes it: both assertions go red.

Run: python -m unittest discover -s packages/arguspilot/tests -p "test_proof4_stop_queue.py" -v
"""
import json
import sys
import time
import unittest
from pathlib import Path

_HERE = Path(__file__).resolve().parent
if str(_HERE) not in sys.path:
    sys.path.insert(0, str(_HERE))

import test_gov_upkeep as upkeep_tests  # noqa: E402
from gov_kit import GovCase  # noqa: E402

QUEUED = "p-9"


def last_stop_event(conn):
    row = conn.execute(
        "SELECT payload FROM events WHERE entity_type='stop' "
        "ORDER BY seq DESC LIMIT 1").fetchone()
    return json.loads(row[0]) if row is not None else {}


def stop_rows(conn):
    out = []
    for row in conn.execute(
            "SELECT payload FROM events WHERE entity_type='stop' "
            "ORDER BY seq DESC").fetchall():
        try:
            body = json.loads(row[0] or "{}")
        except ValueError:
            continue
        if isinstance(body, dict):
            out.append(body)
    return out


class Base(GovCase):
    """The upkeep suite's own steps, bound by name (no base outside this file)."""

    lane_with_a_queue = upkeep_tests.Base.lane_with_a_queue
    cancel = upkeep_tests.Base.cancel
    answer = upkeep_tests.Base.answer
    queued = upkeep_tests.Base.queued


class HostQueue(Base):
    def test_the_queued_prompt_in_the_read_back_is_the_host_s_own(self):
        governor = self.governor()
        sid = self.lane_with_a_queue(governor, queued=False)
        governor.host.fake.ignore_cancel = True
        request = self.cancel(governor, request_id="stop-queue-1")
        one = self.tick(governor)                     # pass 0: abort
        self.assertEqual((one.stops or {}).get("still_open"), [upkeep_tests.LANE],
                         one.stops)
        time.sleep(2.1)                               # GOV-4's own wait
        one_state = governor.host.fake.sessions[sid]
        one_state.update({"activity": "idle", "turn": None, "active": None,
                          "queued": [{"prompt_id": QUEUED,
                                      "content": [{"type": "text",
                                                   "text": "late work"}],
                                      "status": "queued"}]})
        self.assertEqual(tuple(governor.host.prompts(sid).queued), (QUEUED,),
                         "the fixture's host does not report its own queue")
        two = self.tick(governor)                     # pass 1: cancel + read-back
        three = self.tick(governor)                   # pass 2: the lane's step
        final = last_stop_event(self.conn)
        self.assertEqual(final.get("state"), "given_up",
                         "the stop closed while the host reported a queued "
                         "prompt: %r" % (final,))
        self.assertFalse((final.get("proven") or {}).get("quiet"), final)
        passes = [row for row in stop_rows(self.conn)
                  if row.get("stepped") == "cancel" and row.get("readback")]
        self.assertTrue(passes, "the cancel pass has no read-back: %r"
                                % (stop_rows(self.conn),))
        cancel_pass = passes[0]
        self.assertIn(sid,
                      [str(one) for one in
                       (cancel_pass.get("proven") or {}).get(
                           "with_a_queued_prompt") or ()],
                      "the proof does not name the session with a queued "
                      "prompt: %r" % (cancel_pass,))
        readback = (cancel_pass.get("readback") or {}).get(sid) or {}
        self.assertEqual(list(readback.get("queued") or ()), [QUEUED],
                         "the read-back's queue is not the host's own: %r"
                         % (readback,))
        self.assertEqual(readback.get("activity"), "idle", readback)
        self.assertTrue(self.answer(governor, request).ok)


if __name__ == "__main__":
    unittest.main()
