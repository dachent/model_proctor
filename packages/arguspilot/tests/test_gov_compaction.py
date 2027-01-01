#!/usr/bin/env python3
"""R096 — compaction resume: the next prompt is the LEDGER's, never a summary.

The plan's R096 lists "compaction resume" among the boundaries the governor keeps
(`PLN-3`, `GOV-5`, `E2E-1`), and the host log the product reads carries **no
compaction record** (`core/host_log.py`'s facts F1..F7 name messages, turns,
notices and activations; none of the nine fixture logs under
`harnesses/kimi-code/wirewatch/tests/fixtures/wire/` holds a record of any such
type). So nothing keys on a compaction event: the design must be — and is —
context-agnostic, rebuilt from the store on every prompt.

This file holds that promise at the shipped path, through the real tick and the
kit's smoke host:

  * the wake after an ended turn names the order **file and digest** and says to
    read it if the context was lost: the ledger's text, not a summary;
  * the same prompt carries the **standing rules** again — the block the order
    carries, from the tick's own read of the register, so a lane that lost its
    context is held by the same rules;
  * nothing already done is done twice: one start note for one lane, the same
    reason does not wake twice, and a later wake names the same order digest.

Take the rules out of `lane_order.wake_text` and the first two turn red.
"""
import hashlib
import json
import sys
import unittest
from pathlib import Path

_HERE = Path(__file__).resolve().parent
if str(_HERE) not in sys.path:
    sys.path.insert(0, str(_HERE))

import gov_kit  # noqa: E402
from gov_kit import GovCase  # noqa: E402

import adapter_doubles  # noqa: E402
import test_gov_lane_order as orders  # noqa: E402

TICKET = adapter_doubles.TICKET
LANE = "s7a/lane-a"


class Compaction(GovCase):
    """One lane, started; its turn ends; the wake is what the lane reads next."""

    def started(self):
        """The kit's own world (gov_kit's project), one start: the order on disk."""
        governor = self.governor()
        report = self.tick(governor)
        rows = [one for one in report.dispatch.get("started") or ()
                if one.get("lane") == LANE]
        self.assertTrue(rows, report.dispatch)
        return governor, rows[0]

    def prompts(self, governor, sid):
        """Every text the governor sent into this session, in order."""
        one = governor.host.fake.sessions[sid]
        turns = list(one.get("turns") or ())
        if one.get("turn"):
            turns.append(one["turn"])
        texts = []
        for turn in turns:
            for item in turn.get("items") or ():
                if item.get("text"):
                    texts.append(item["text"])
        return texts

    def order_file(self, governor):
        return Path(governor.state) / "orders" / TICKET / "order.md"

    def wake(self, governor, row):
        """End the running turn; the next tick wakes the lane for that reason."""
        sid = row["session_id"]
        self.host(governor).finish(sid)
        report = self.tick(governor)
        woken = [one for one in report.dispatch.get("woken") or ()
                 if one.get("session_id") == sid]
        self.assertTrue(woken, report.dispatch)
        return woken[0], self.prompts(governor, sid)[-1]

    def test_the_wake_names_the_order_and_carries_the_rules_again(self):
        governor, row = self.started()
        woken, text = self.wake(governor, row)
        self.assertEqual(woken.get("reason"), "turn_ended", woken)
        # the ledger's own text, named for a lane that has lost its context
        order_file = self.order_file(governor)
        self.assertTrue(order_file.is_file())
        self.assertIn(str(order_file), text)
        self.assertIn(row["prompt"]["order_digest"], text)
        self.assertIn("if you have lost your context", text)
        # the rules come again, from the tick's own read of the register — the
        # same block the order carries, not a pointer to a summary
        order_text = order_file.read_text(encoding="utf-8")
        self.assertIn("## The rules that hold you", order_text)
        self.assertIn("## The rules that hold you", text)
        self.assertIn("LANGUAGE:", text, "the standing block, none: LANGUAGE only")
        # and the order itself is not sent a second time as a start
        # S4-O21 (r42, G-4): the start writes its note and then its `sent`
        # completion under the same prompt with a `:sent` id; the note is not the
        # send, so the start is counted once, by its own id
        starts = [one for one in gov_kit.events(self.conn, "prompt")
                  if json.loads(one["payload"]).get("kind") == "start"
                  and not str(one["id"]).endswith(":sent")]
        self.assertEqual(len(starts), 1, [one["id"] for one in starts])

    def test_nothing_already_done_is_done_twice(self):
        governor, row = self.started()
        self.wake(governor, row)
        # one reason wakes once
        again = self.tick(governor)
        self.assertEqual(again.dispatch.get("woken"), [], again.dispatch)
        # a second ended turn is a second reason, and it names the same order:
        # the ledger's digest does not change because the context was lost
        _woken, text = self.wake(governor, row)
        self.assertIn(row["prompt"]["order_digest"], text)
        file_text = self.order_file(governor).read_text(encoding="utf-8")
        self.assertEqual(
            hashlib.sha256(file_text.encode("utf-8")).hexdigest(),
            row["prompt"]["order_digest"])
        # S4-O21 (r42, G-4): the start writes its note and then its `sent`
        # completion under the same prompt with a `:sent` id; the note is not the
        # send, so the start is counted once, by its own id
        starts = [one for one in gov_kit.events(self.conn, "prompt")
                  if json.loads(one["payload"]).get("kind") == "start"
                  and not str(one["id"]).endswith(":sent")]
        self.assertEqual(len(starts), 1, [one["id"] for one in starts])


if __name__ == "__main__":
    unittest.main()
