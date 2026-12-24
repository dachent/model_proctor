#!/usr/bin/env python3
"""Schema tests for the behaviour case class (S-FX).

The class exists so an archived session's shape can be replayed without the tree
ever carrying a tool output or a file's content. Every refusal below is a way
that guarantee could be broken while the file still "looks like JSON".
"""
import sys
import unittest
from pathlib import Path

_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_DIR))

from replay_schema import CaseSchemaError, validate_case  # noqa: E402


def _source(offset=0, length=10, digest="0" * 64):
    return {"file": "session-a", "offset": offset, "length": length, "sha256": digest}


def minimal_case():
    return {
        "schema_version": 1,
        "case_id": "2030-01-01-synthetic-behaviour",
        "incident_date": "2030-01-01",
        "class": "harness_session_behaviour",
        "event_shape": "AUT6-status-without-read",
        "seed": "synthetic",
        "source_note": "schema unit fixture",
        "dispatch": {"agent": "lane-a", "timeout_s": 1800},
        "events": [
            {"t_ms": 0, "type": "agent_text", "role": "agent", "claim": "status",
             "cites": ["test"], "question": False, "source": _source()},
        ],
        "expect": {"verdict": None, "must_precede_row": None,
                   "detector": "unit"},
    }


class TestAccepts(unittest.TestCase):
    def test_minimal_case_validates(self):
        case = minimal_case()
        self.assertIs(validate_case(case), case)

    def test_positive_expectation(self):
        case = minimal_case()
        case["events"].append({"t_ms": 10, "type": "tool_result", "role": "agent",
                               "ok": True, "source": _source(offset=10)})
        case["expect"] = {"verdict": "STATUS_WITHOUT_READ", "must_precede_row": 1,
                          "detector": "behaviour_reference"}
        self.assertIs(validate_case(case), case)

    def test_synthetic_seed_is_allowed_and_named(self):
        case = minimal_case()
        case["seed"] = "recorded"
        case["undecided"] = ["whether the owner read the reply"]
        self.assertIs(validate_case(case), case)


class TestRefusals(unittest.TestCase):
    def assert_refused(self, mutate, field):
        case = minimal_case()
        mutate(case)
        with self.assertRaises(CaseSchemaError) as ctx:
            validate_case(case)
        self.assertEqual(ctx.exception.field, field)

    def test_row_without_source_is_refused(self):
        def mutate(case):
            case["events"][0].pop("source")
        self.assert_refused(mutate, "events[0].source")

    def test_short_sha_is_refused(self):
        def mutate(case):
            case["events"][0]["source"]["sha256"] = "abc123"
        self.assert_refused(mutate, "events[0].source.sha256")

    def test_uppercase_sha_is_refused(self):
        def mutate(case):
            case["events"][0]["source"]["sha256"] = "A" * 64
        self.assert_refused(mutate, "events[0].source.sha256")

    def test_negative_offset_is_refused(self):
        def mutate(case):
            case["events"][0]["source"]["offset"] = -1
        self.assert_refused(mutate, "events[0].source.offset")

    def test_zero_length_is_refused(self):
        def mutate(case):
            case["events"][0]["source"]["length"] = 0
        self.assert_refused(mutate, "events[0].source.length")

    def test_text_field_is_refused(self):
        def mutate(case):
            case["events"][0]["text"] = "the tool said"
        self.assert_refused(mutate, "events[0]")

    def test_output_field_is_refused(self):
        def mutate(case):
            case["events"][0]["output"] = "the tool said"
        self.assert_refused(mutate, "events[0]")

    def test_unknown_row_type_is_refused(self):
        def mutate(case):
            case["events"][0]["type"] = "tool_output"
        self.assert_refused(mutate, "events[0].type")

    def test_unknown_claim_is_refused(self):
        def mutate(case):
            case["events"][0]["claim"] = "probably-done"
        self.assert_refused(mutate, "events[0].claim")

    def test_unknown_cite_is_refused(self):
        def mutate(case):
            case["events"][0]["cites"] = ["vibes"]
        self.assert_refused(mutate, "events[0].cites")

    def test_unknown_tool_is_refused(self):
        def mutate(case):
            case["events"] = [
                {"t_ms": 0, "type": "tool_call", "role": "agent", "tool": "sudo",
                 "target": "abc", "repeat_of_previous": False,
                 "same_target_as_previous": False, "source": _source()}]
        self.assert_refused(mutate, "events[0].tool")

    def test_unknown_role_is_refused(self):
        def mutate(case):
            case["events"][0]["role"] = "system"
        self.assert_refused(mutate, "events[0].role")

    def test_unknown_event_shape_is_refused(self):
        def mutate(case):
            case["event_shape"] = "LESSON-42"
        self.assert_refused(mutate, "event_shape")

    def test_unknown_seed_is_refused(self):
        def mutate(case):
            case["seed"] = "guessed"
        self.assert_refused(mutate, "seed")

    def test_expect_must_be_an_object(self):
        def mutate(case):
            case["expect"] = "none"
        self.assert_refused(mutate, "expect")

    def test_unknown_verdict_is_refused(self):
        def mutate(case):
            case["expect"] = {"verdict": "PROBABLY_FINE", "must_precede_row": 0,
                              "detector": "unit"}
        self.assert_refused(mutate, "expect.verdict")

    def test_verdict_without_target_row_is_refused(self):
        def mutate(case):
            case["expect"] = {"verdict": "STATUS_WITHOUT_READ", "must_precede_row": None,
                              "detector": "unit"}
        self.assert_refused(mutate, "expect.must_precede_row")

    def test_target_row_past_the_end_is_refused(self):
        def mutate(case):
            case["expect"] = {"verdict": "STATUS_WITHOUT_READ", "must_precede_row": 9,
                              "detector": "unit"}
        self.assert_refused(mutate, "expect.must_precede_row")

    def test_no_verdict_with_a_target_row_is_refused(self):
        def mutate(case):
            case["expect"]["must_precede_row"] = 0
        self.assert_refused(mutate, "expect.must_precede_row")

    def test_backwards_clock_is_allowed_only_with_its_flag(self):
        def mutate(case):
            case["events"].append({"t_ms": 10, "type": "hook_summary", "role": "host",
                                   "prevented": False, "has_output": False,
                                   "hook_count": 1, "source": _source(offset=10)})
            case["events"].append({"t_ms": 4, "type": "hook_summary", "role": "host",
                                   "prevented": False, "has_output": False,
                                   "hook_count": 1, "clock_backwards": True,
                                   "source": _source(offset=20)})
        case = minimal_case()
        mutate(case)
        self.assertIs(validate_case(case), case)

    def test_null_clock_is_allowed(self):
        def mutate(case):
            case["events"][0]["t_ms"] = None
        case = minimal_case()
        mutate(case)
        self.assertIs(validate_case(case), case)

    def test_string_clock_is_refused(self):
        def mutate(case):
            case["events"][0]["t_ms"] = "0"
        self.assert_refused(mutate, "events[0].t_ms")

    def test_non_boolean_backwards_flag_is_refused(self):
        def mutate(case):
            case["events"][0]["clock_backwards"] = 1
        self.assert_refused(mutate, "events[0].clock_backwards")

    def test_clock_must_be_anchored_at_zero(self):
        def mutate(case):
            case["events"][0]["t_ms"] = 5
        self.assert_refused(mutate, "events")

    def test_owner_input_row_is_a_known_type(self):
        case = minimal_case()
        case["events"].append({"t_ms": 10, "type": "owner_input", "role": "owner",
                               "claim": "none", "cites": [], "question": False,
                               "source": _source(offset=10)})
        self.assertIs(validate_case(case), case)

    def test_behaviour_fields_on_an_incident_case_are_refused(self):
        case = {
            "schema_version": 1, "case_id": "x", "incident_date": "2030-01-01",
            "class": "control_genuine_wedge", "event_shape": "AUT6-status-without-read",
            "source_note": "n",
            "dispatch": {"agent": "a", "timeout_s": 1},
            "events": [{"t": 0, "type": "dispatch_open"}],
            "expect": {"kill": False},
        }
        with self.assertRaises(CaseSchemaError) as ctx:
            validate_case(case)
        self.assertEqual(ctx.exception.field, "case")


if __name__ == "__main__":
    unittest.main()
