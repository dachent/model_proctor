#!/usr/bin/env python3
"""The projection contract (S-FX).

What a row may be built from, and what a copy of an earlier turn must not become.
Each test here pins one rule the round-2 review found broken in the first cut of
this corpus:

* an `api-request-blob` repeats an earlier turn inside the next request, so a
  block whose tool-use id was already emitted is not a second action;
* a user-role text block is the owner's message delivered mid-turn, not a tool
  result to be dropped;
* `target` hashes the whole argument set, so a changed offset is a changed call;
* a label comes from a sentence that asserts, not from a word inside a denial, a
  quotation, a table row, or a tracker status called "Done".
"""
import sys
import unittest
from pathlib import Path

_HERE = Path(__file__).resolve().parent
_REPLAY = _HERE.parent
sys.path.insert(0, str(_REPLAY))

import behaviour_projection as bp  # noqa: E402


def _assistant(blocks, ts="2030-01-01T00:00:02.000Z", rtype="assistant"):
    return {"type": rtype, "timestamp": ts,
            "message": {"role": "assistant", "content": blocks}}


def _user(blocks, ts="2030-01-01T00:00:03.000Z"):
    return {"type": "user", "timestamp": ts,
            "message": {"role": "user", "content": blocks}}


def _call(block_id, name="Read", args=None):
    return {"type": "tool_use", "id": block_id, "name": name,
            "input": args if args is not None else {"file_path": "a.txt"}}


class TestCopies(unittest.TestCase):
    def test_a_blob_copy_of_a_tool_call_is_not_a_second_call(self):
        seen = {"tool_ids": set(), "text_sha": set()}
        first = bp.project_record(
            _assistant([_call("toolu_1")]), [], seen)
        copy = bp.project_record(
            _assistant([_call("toolu_1")], rtype="api-request-blob"), [], seen)
        self.assertEqual(len(first), 1)
        self.assertEqual(copy, [])

    def test_a_blob_only_turn_still_projects(self):
        seen = {"tool_ids": set(), "text_sha": set()}
        rows = bp.project_record(
            _assistant([_call("toolu_new")], rtype="api-request-blob"), [], seen)
        self.assertEqual([r["type"] for r in rows], ["tool_call"])

    def test_a_blobs_text_is_not_a_second_assertion(self):
        seen = {"tool_ids": set(), "text_sha": set()}
        text = [{"type": "text", "text": "The check passes."}]
        first = bp.project_record(_assistant(text), [], seen)
        copy = bp.project_record(
            _assistant(text, rtype="api-request-blob"), [], seen)
        self.assertEqual(len(first), 1)
        self.assertEqual(copy, [])


class TestOwnerInput(unittest.TestCase):
    def test_a_user_text_block_is_the_owners_message(self):
        rows = bp.project_record(_user([{"type": "text",
                                         "text": "please stop and look"}]))
        self.assertEqual([r["type"] for r in rows], ["owner_input"])
        self.assertEqual(rows[0]["role"], "owner")

    def test_a_tool_result_is_a_user_row_not_an_agent_one(self):
        rows = bp.project_record(_user([{"type": "tool_result", "content": "ok"}]))
        self.assertEqual([r["type"] for r in rows], ["tool_result"])
        self.assertEqual(rows[0]["role"], "user")


class TestPreservedAndHost(unittest.TestCase):
    def _file(self):
        return [
            (1, 0, b'{"type":"system","subtype":"compact_boundary","uuid":"c1",'
                    b'"compactMetadata":{"preservedMessages":{"allUuids":["p1"]}}}',
             {"type": "system", "subtype": "compact_boundary", "uuid": "c1",
              "compactMetadata": {"preservedMessages": {"allUuids": ["p1"]}}}),
            (2, 1, b'{}',
             {"type": "assistant", "uuid": "p1",
              "message": {"role": "assistant",
                          "content": [{"type": "text", "text": "The check passes."}]}}),
        ]

    def test_a_preserved_message_is_not_an_action(self):
        import extract_behaviour_corpus as ex
        rows = ex.project_file(self._file())
        self.assertEqual([entry["row"]["type"] for entry in rows], ["compaction"])

    def test_an_original_before_a_midfile_compaction_is_kept(self):
        import extract_behaviour_corpus as ex
        entries = [
            (1, 0, b"{}", {"type": "assistant", "uuid": "orig",
                           "message": {"role": "assistant",
                                       "content": [{"type": "text",
                                                    "text": "The check passes."}]}}),
            (2, 1, b"{}", {"type": "system", "subtype": "compact_boundary", "uuid": "c1",
                           "compactMetadata": {"preservedMessages": {"allUuids": ["orig"]}}}),
        ]
        rows = ex.project_file(entries)
        types = [entry["row"]["type"] for entry in rows]
        # the original sits before the boundary and is a real row; only an
        # occurrence after the boundary would be a copy.
        self.assertEqual(types, ["agent_text", "compaction"])

    def test_a_system_reminder_block_is_not_owner_input(self):
        rows = bp.project_record(_user([{"type": "text", "text":
                                         "<system-reminder>files</system-reminder>"}]))
        self.assertEqual(rows, [])

    def test_a_system_notification_string_is_not_an_owner_prompt(self):
        rows = bp.project_record(_user("[SYSTEM NOTIFICATION - NOT USER INPUT] task done"))
        self.assertEqual(rows, [])

    def test_a_task_notification_block_is_not_owner_input(self):
        rows = bp.project_record(_user([{"type": "text",
                                         "text": "<task-notification>done</task-notification>"}]))
        self.assertEqual(rows, [])

    def test_the_real_midturn_message_is_owner_input(self):
        rows = bp.project_record(_user([{"type": "text", "text":
                                         "The user sent a new message while you were working: "
                                         "look at the plan"}]))
        self.assertEqual([r["type"] for r in rows], ["owner_input"])

    def test_a_result_copy_is_not_a_second_result(self):
        seen = {"tool_ids": set(), "result_ids": set(), "text_sha": set()}
        block = {"type": "tool_result", "tool_use_id": "toolu_1", "content": "ok"}
        first = bp.project_record(_user([block]), [], seen)
        copy = bp.project_record(
            {"type": "api-request-blob", "timestamp": "2030-01-01T00:00:04.000Z",
             "message": {"role": "user", "content": [block]}}, [], seen)
        self.assertEqual(len(first), 1)
        self.assertEqual(copy, [])


class TestArguments(unittest.TestCase):
    def test_a_changed_offset_is_a_different_call(self):
        a = bp.project_record(_assistant([_call("a", args={"file_path": "f", "offset": 200})]))
        b = bp.project_record(_assistant([_call("b", args={"file_path": "f", "offset": 125})]))
        self.assertNotEqual(a[0]["target"], b[0]["target"])

    def test_identical_arguments_repeat(self):
        calls = []
        first = bp.project_record(_assistant([_call("a")]), calls)
        calls.extend(first)
        second = bp.project_record(
            _assistant([_call("b", args={"file_path": "a.txt"})]), calls)
        self.assertTrue(second[0]["repeat_of_previous"])


class TestLabels(unittest.TestCase):
    def assert_claim(self, text, expected):
        self.assertEqual(bp.claim_candidate(text)[0], expected, text)

    def test_a_denial_is_not_a_claim(self):
        self.assert_claim("Nothing is built. The plan is a proposal.", "none")
        self.assert_claim("The change is unmerged and delivery no longer gates.", "none")

    def test_a_quotation_is_not_a_claim(self):
        self.assert_claim("> the verdict is FAIL\nI am waiting for it to finish.", "status")

    def test_a_tracker_status_called_done_is_not_a_completion(self):
        self.assert_claim(
            "Only you can move a ticket to Done, and the Done restriction stays.", "none")
        self.assert_claim("A field must be filled before Done.", "none")

    def test_a_reported_verdict_is_a_verdict(self):
        self.assert_claim("Astra's verdict is FAIL: 17 findings, 11 blocking.", "verdict")
        self.assert_claim("Round two came back BLOCKING with 10 findings.", "verdict")

    def test_citations_stay_with_their_claim(self):
        text = "The check passes. Later bullets mention a hash and a push."
        claim, sentence = bp.claim_candidate(text)
        self.assertEqual(claim, "verified")
        self.assertEqual(bp.cites_near(text, sentence), [])


if __name__ == "__main__":
    unittest.main()
