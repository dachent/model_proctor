#!/usr/bin/env python3
"""The Kimi wire adapter (S-FX).

Each test pins one mapping the round-5 review found wrong or untested: the role
of a prompt comes from its origin, a background-task notification is the host's
row and not a steer, an abort says who aborted it and whether the prompt was
queued, and every row carries the record's own time.
"""
import sys
import unittest
from pathlib import Path

_HERE = Path(__file__).resolve().parent
_REPLAY = _HERE.parent
sys.path.insert(0, str(_REPLAY))

import kimi_wire_projection as kw  # noqa: E402


def _prompt(prompt_id="p1", origin=None, trigger="normal", turn=0, time=1000):
    return {"type": "turn.prompt", "agentId": "main", "promptId": prompt_id,
            "turnId": turn, "trigger": trigger, "time": time,
            "origin": origin if origin is not None else {"kind": "user"},
            "input": [{"type": "text", "text": "hello"}]}


def _steer(message_id="p2", active="p1", time=1100):
    return {"type": "prompt.steered", "agentId": "main", "messageId": message_id,
            "activePromptId": active, "promptIds": [message_id], "time": time,
            "content": [{"type": "text", "text": "steer"}]}


class TestRoles(unittest.TestCase):
    def test_a_user_prompt_is_the_owners_row(self):
        rows = kw.project_event(_prompt())
        self.assertEqual(rows[0]["type"], "turn_prompt")
        self.assertEqual(rows[0]["role"], "owner")
        self.assertEqual(rows[0]["origin_kind"], "user")

    def test_a_task_prompt_is_the_hosts_row(self):
        rows = kw.project_event(_prompt(origin={"kind": "task", "taskId": "b1",
                                                 "status": "completed"}))
        self.assertEqual(rows[0]["role"], "host")
        self.assertEqual(rows[0]["origin_kind"], "task")

    def test_a_notify_trigger_is_the_hosts_row_even_with_a_user_origin(self):
        rows = kw.project_event(_prompt(trigger="notify"))
        self.assertEqual(rows[0]["role"], "host")
        self.assertEqual(rows[0]["origin_kind"], "notify")

    def test_a_task_notification_steer_is_the_hosts_row(self):
        rows = kw.project_event(_steer(message_id="task:bash-x:completed"))
        self.assertEqual(rows[0]["type"], "prompt_steered")
        self.assertEqual(rows[0]["role"], "host")
        self.assertEqual(rows[0]["origin_kind"], "task")

    def test_a_persons_steer_is_the_owners_row(self):
        rows = kw.project_event(_steer(message_id="s3-c2-steer3"))
        self.assertEqual(rows[0]["role"], "owner")
        self.assertEqual(rows[0]["origin_kind"], "user")


class TestMapping(unittest.TestCase):
    def test_every_control_event_maps_to_its_row(self):
        cases = (
            ({"type": "turn.cancel", "turnId": 3, "reason": "user_cancelled", "time": 1},
             "turn_cancel", {"cancel_reason": "user_cancelled"}),
            ({"type": "interruptionReminder.recorded", "turnId": 3, "time": 2},
             "interruption_recorded", {"turn": 3}),
            ({"type": "turn.ended", "turnId": 3, "reason": "cancelled", "time": 3},
             "turn_ended", {"end_reason": "cancelled"}),
        )
        for record, row_type, expected in cases:
            rows = kw.project_event(record)
            self.assertEqual(rows[0]["type"], row_type)
            for key, value in expected.items():
                self.assertEqual(rows[0][key], value)

    def test_loop_events_carry_the_record_time(self):
        record = {"type": "context.append_loop_event", "time": 4242,
                  "event": {"type": "content.part",
                            "part": {"type": "text", "text": "The check passes."}}}
        rows = kw.project_event(record)
        self.assertEqual(rows[0]["type"], "agent_text")
        self.assertEqual(rows[0]["ts"], 4242)

    def test_tool_call_and_result_rows(self):
        call = {"type": "context.append_loop_event", "time": 7,
                "event": {"type": "tool.call", "name": "Bash", "args": {"command": "ls"}}}
        result = {"type": "context.append_loop_event", "time": 8,
                  "event": {"type": "tool.result", "content": "boom", "isError": True}}
        rows = kw.project_event(call)
        self.assertEqual(rows[0]["tool"], "bash")
        self.assertEqual(rows[0]["ts"], 7)
        rows = kw.project_event(result)
        self.assertEqual(rows[0]["type"], "tool_result")
        self.assertFalse(rows[0]["ok"])
        self.assertEqual(rows[0]["ts"], 8)

    def test_a_prompt_message_is_not_a_second_row(self):
        seen = kw.new_seen()
        first = kw.project_event(_prompt(prompt_id="p1"), seen)
        again = kw.project_event(
            {"type": "context.append_message", "time": 1001,
             "message": {"role": "user", "id": "p1", "origin": {"kind": "user"},
                         "content": [{"type": "text", "text": "hello"}]}}, seen)
        self.assertEqual(len(first), 1)
        self.assertEqual(again, [])

    def test_an_injected_message_is_dropped(self):
        rows = kw.project_event(
            {"type": "context.append_message", "time": 5,
             "message": {"role": "user", "id": "i1",
                         "origin": {"kind": "injection"},
                         "content": [{"type": "text", "text": "x"}]}})
        self.assertEqual(rows, [])


class TestAborts(unittest.TestCase):
    def _file(self):
        """A queued prompt aborted, then a cancel that aborts the running one."""
        seen = kw.new_seen()
        rows = []
        rows += kw.project_event(_prompt("p-running", turn=1, time=1000), seen)
        rows += kw.project_event({"type": "turn.cancel", "turnId": 1,
                                  "reason": "user_cancelled", "time": 2000}, seen)
        rows += kw.project_event({"type": "prompt.aborted", "promptId": "p-running",
                                  "time": 2001}, seen)
        rows += kw.project_event({"type": "prompt.aborted", "promptId": "p-queued",
                                  "time": 1999}, seen)
        return rows

    def test_the_running_prompts_abort_is_the_cancel(self):
        rows = self._file()
        abort = [r for r in rows if r["type"] == "prompt_aborted"][0]
        self.assertEqual(abort["aborted_by"], "turn_cancel")
        self.assertFalse(abort["queued"])

    def test_a_queued_prompts_abort_is_the_caller_dropping_it(self):
        rows = self._file()
        abort = [r for r in rows if r["type"] == "prompt_aborted"][1]
        self.assertEqual(abort["aborted_by"], "queue_abort")
        self.assertTrue(abort["queued"])


if __name__ == "__main__":
    unittest.main()
