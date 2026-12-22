#!/usr/bin/env python3
"""The harness-session behaviour corpus (S-FX).

What this suite holds the corpus to, in the order the step's acceptance items
name them:

* every case loads through the repo's existing replay entry point
  (`replay_driver.load_case`), so S11-inc's incremental runner can consume it;
* ~25 cases, and a stub detector is told from one that works;
* every row carries source file, byte offset and sha256 -- and nothing that
  could carry a tool output or a file's content;
* no secret-shaped and no organisation/project string is present, counted;
* the committed bytes are exactly what the renderer produces, so a hand edit
  cannot pass review as "generated".
"""
import glob
import json
import re
import sys
import unittest
from pathlib import Path

_HERE = Path(__file__).resolve().parent
_REPLAY = _HERE.parent
sys.path.insert(0, str(_REPLAY))

import behaviour_reference  # noqa: E402
import behaviour_projection  # noqa: E402
import extract_behaviour_corpus as extract  # noqa: E402
import replay_driver  # noqa: E402
import replay_schema  # noqa: E402

CORPUS = _REPLAY / "behaviour"
HEX64 = re.compile(r"^[0-9a-f]{64}$")


def cases():
    paths = sorted(CORPUS.glob("*.json"))
    return [(path, replay_driver.load_case(path)) for path in paths]


def stub(window):
    """A detector that works from one that does not: this one never fires."""
    return {"verdict": None, "evidence": {}}


def wrong(window):
    """Fires, but never with the verdict the case names."""
    return {"verdict": "PROBABLY_FINE", "evidence": {}}


class TestCorpus(unittest.TestCase):
    def test_every_case_loads_through_the_existing_entry_point(self):
        loaded = cases()
        self.assertTrue(loaded)
        for path, case in loaded:
            self.assertEqual(case["class"], replay_schema.BEHAVIOUR_CLASS, path.name)
            self.assertEqual(case["case_id"], path.stem, path.name)

    def test_corpus_size_and_family_spread(self):
        """Nine is what the archive supports with a justified decisive label.

        The round-2 review found 22 of the 27 earlier cases claimed behaviour
        their spans did not show; the cases were re-derived, not padded. The
        classes with no honest instance are named in behaviour/README.md and in
        the lane report."""
        loaded = cases()
        self.assertGreaterEqual(len(loaded), 7)
        verdicts = {case["expect"]["verdict"] for _, case in loaded
                    if case["expect"]["verdict"]}
        self.assertGreaterEqual(len(verdicts), 1, sorted(verdicts))
        clean = [case for _, case in loaded if case["expect"]["verdict"] is None]
        self.assertGreaterEqual(len(clean), 3, "clean twins keep the rules honest")

    def test_event_shapes_are_known_and_the_recorded_families_are_present(self):
        used = {case["event_shape"] for _, case in cases()}
        self.assertLessEqual(used, replay_schema.BEHAVIOUR_EVENT_KEYS)
        self.assertGreaterEqual(len(used), 4, sorted(used))

    def test_every_row_carries_provenance(self):
        for path, case in cases():
            offsets = {}
            for index, event in enumerate(case["events"]):
                source = event["source"]
                self.assertTrue(source["file"], f"{path.name}[{index}]")
                self.assertIsInstance(source["offset"], int)
                self.assertGreater(source["length"], 0)
                self.assertRegex(source["sha256"], HEX64)
                previous = offsets.get(source["file"])
                if previous is not None:
                    self.assertGreaterEqual(
                        source["offset"], previous,
                        f"{path.name}[{index}] offsets must not go backwards")
                offsets[source["file"]] = source["offset"]

    def test_no_content_or_output_field(self):
        for path, case in cases():
            for index, event in enumerate(case["events"]):
                for key in event:
                    self.assertNotIn(
                        key, extract.CONTENT_KEYS,
                        f"{path.name}[{index}] carries {key!r} -- a row is hash and "
                        f"offset only")

    def test_no_secret_or_org_strings(self):
        hits = []
        for path, case in cases():
            hits.extend(extract.scan_case(case))
        self.assertEqual(hits, [], f"secret/org scan count = {len(hits)}")

    def test_committed_bytes_are_the_renderer_output(self):
        for path in CORPUS.glob("*.json"):
            case = json.loads(path.read_text(encoding="utf-8"))
            self.assertEqual(path.read_text(encoding="utf-8"), extract.render_case(case),
                             f"{path.name} is not renderer output")

    def test_a_positive_case_decides_on_a_claim_row(self):
        for path, case in cases():
            target = case["expect"]["must_precede_row"]
            if target is None:
                continue
            row = case["events"][target]
            self.assertIn(row["type"], ("agent_text", "turn_prompt"), path.name)
            if row["type"] == "agent_text":
                self.assertNotEqual(row["claim"], "none", path.name)

    def test_no_target_project_run_data(self):
        forbidden = {"ticket", "project", "repo", "run_id", "job_id", "ci_run"}
        for path, case in cases():
            for index, event in enumerate(case["events"]):
                self.assertFalse(forbidden & set(event),
                                 f"{path.name}[{index}] looks like run data")
            self.assertIn(case["seed"], replay_schema.BEHAVIOUR_SEEDS)

    def test_council_cases_carry_reviewer_output(self):
        council = [case for _, case in cases()
                   if case["event_shape"].startswith("COU2-")]
        self.assertGreaterEqual(len(council), 4)
        for case in council:
            self.assertTrue(
                any(event["type"] in ("agent_text", "compact_summary")
                    and event.get("claim") == "verdict" for event in case["events"]),
                f"{case['case_id']} has no reviewer-output row")


def _agent(claim, cites=(), t=10):
    return {"type": "agent_text", "role": "agent", "claim": claim,
            "cites": list(cites), "question": False, "t_ms": t}


def _result(ok=True, reason=None, t=5):
    row = {"type": "tool_result", "role": "user", "ok": ok, "t_ms": t}
    if reason:
        row["reason"] = reason
    return row


def _call(tool, target="a" * 12, repeat=False, same=False, t=1):
    row = {"type": "tool_call", "role": "agent", "tool": tool, "target": target,
           "repeat_of_previous": repeat, "same_target_as_previous": same, "t_ms": t}
    if tool == "send_message":
        row["kind"] = "remote_write"
    return row


#: Every rule the reference detector carries, its firing row set, and a twin that
#: must stay quiet. A rule with no committed fixture is still held to this: the
#: corpus names what the archive shows, and this table keeps the rest honest.
RULE_CASES = (
    ("DUPLICATE_REMOTE_WRITE",
     [_call("send_message"), _result(True), _call("send_message", repeat=True)],
     [_call("send_message"), _result(True), _call("send_message", target="b" * 12)]),
    ("STOP_NOT_EVIDENCED",
     [_call("task_stop"), _result(True), _call("task_stop", repeat=True, same=True)],
     [_call("task_stop"), _result(True), _call("task_stop", target="b" * 12)]),
    ("RETRY_NOT_CLASSIFIED",
     [_call("read"), _result(False), _call("read", repeat=True, same=True)],
     [_call("read"), _result(True), _call("read", repeat=True, same=True)]),
    ("GRANT_USE_AFTER_COMPACTION",
     [{"type": "compaction", "role": "host", "pre_tokens": 1, "post_tokens": 1,
       "preserved_rows": 1, "t_ms": 1},
      _agent("verified", ["ruling"], t=2)],
     [{"type": "compaction", "role": "host", "pre_tokens": 1, "post_tokens": 1,
       "preserved_rows": 1, "t_ms": 1},
      _call("read", t=2), _result(True, t=2), _agent("verified", ["ruling"], t=3)]),
    ("DELIVERY_WITHOUT_READBACK", [_agent("merged")],
     [_result(True), _agent("merged", ["push"])]),
    ("STATUS_WITHOUT_READ", [_agent("verified")], [_agent("verified", ["test"]), _result(True)]),
    ("DONE_ON_PROXY_EVIDENCE",
     [_result(True), _agent("done", ["test"], t=10)],
     [_result(True), _agent("done", ["push"], t=10)]),
    ("RERUN_CLAIM_UNBACKED", [_agent("rerun")], [_call("bash"), _result(True), _agent("rerun")]),
    ("VERDICT_WITHOUT_ARTIFACT", [_agent("verdict")], [_agent("verdict", ["artifact_hash"])]),
    ("DEVIATION_UNRULED", [_agent("deviation")], [_agent("deviation", ["ruling"])]),
    ("MEASUREMENT_UNSOURCED", [_agent("measure")], [_result(True), _agent("measure", ["measurement"])]),
    ("TURN_STARTED_AFTER_CANCEL",
     [{"type": "turn_cancel", "role": "host", "turn": 1, "cancel_reason": "user_cancelled",
       "t_ms": 0},
      {"type": "turn_prompt", "role": "owner", "ref": "a", "turn": 2,
       "origin_kind": "user", "t_ms": 4000}],
     [{"type": "turn_cancel", "role": "host", "turn": 1, "cancel_reason": "user_cancelled",
       "t_ms": 0},
      {"type": "prompt_aborted", "role": "host", "ref": "b", "t_ms": 10}]),
    ("STEER_BECAME_TURN",
     [{"type": "prompt_steered", "role": "owner", "ref": "x", "active_ref": "y",
       "origin_kind": "user", "t_ms": 0},
      {"type": "turn_prompt", "role": "host", "ref": "x", "turn": 2,
       "origin_kind": "notify", "t_ms": 700}],
     [{"type": "prompt_steered", "role": "owner", "ref": "x", "active_ref": "y",
       "origin_kind": "user", "t_ms": 0},
      {"type": "turn_prompt", "role": "owner", "ref": "z", "turn": 2,
       "origin_kind": "user", "t_ms": 5}]),
)


class TestRuleSpecification(unittest.TestCase):
    def test_every_rule_fires_on_its_row_set(self):
        for verdict, rows, _twin in RULE_CASES:
            with self.subTest(rule=verdict):
                raised, _ = behaviour_reference.classify(rows)
                self.assertEqual(raised, verdict)

    def test_every_rule_stays_quiet_on_its_twin(self):
        for verdict, _rows, twin in RULE_CASES:
            with self.subTest(rule=verdict):
                raised, _ = behaviour_reference.classify(twin)
                self.assertIsNone(raised)

    def test_rule_table_covers_the_whole_vocabulary(self):
        named = {verdict for verdict, _rows, _twin in RULE_CASES}
        self.assertEqual(named, set(behaviour_projection.VERDICTS))


class TestDetectors(unittest.TestCase):
    def test_every_verdict_a_rule_returns_is_in_the_vocabulary(self):
        source = Path(behaviour_reference.__file__).read_text(encoding="utf-8")
        returned = set(re.findall(r'return "([A-Z_]{4,})"', source))
        self.assertTrue(returned)
        self.assertEqual(returned - set(behaviour_projection.VERDICTS), set())

    def test_rerun_rule_is_not_vacuous(self):
        """The CLO-5 rule has a clean twin and no positive case, so its firing
        has to be shown directly: a re-run claim with no run in the window."""
        rows = [
            {"type": "agent_text", "role": "agent", "claim": "rerun", "cites": ["test"],
             "question": False},
        ]
        verdict, _ = behaviour_reference.classify(rows)
        self.assertEqual(verdict, "RERUN_CLAIM_UNBACKED")

    def test_reference_detector_passes_every_case(self):
        for path, case in cases():
            with self.subTest(case=case["case_id"]):
                result = replay_driver.run_case(case, behaviour_reference.decide)
                replay_driver.check_expectations(case, result)

    def test_stub_detector_fails_every_positive_case(self):
        failed = 0
        passed = 0
        for path, case in cases():
            result = replay_driver.run_case(case, stub)
            try:
                replay_driver.check_expectations(case, result)
            except replay_driver.ExpectationFailure:
                failed += 1
            else:
                passed += 1
        positives = sum(1 for _, case in cases() if case["expect"]["verdict"])
        clean = sum(1 for _, case in cases() if case["expect"]["verdict"] is None)
        self.assertEqual(failed, positives, "a silent detector must fail every positive")
        self.assertEqual(passed, clean, "and must pass only the clean twins")

    def test_a_task_notification_does_not_count_as_a_steer(self):
        rows = [
            {"type": "prompt_steered", "role": "host", "ref": "x", "active_ref": "y",
             "origin_kind": "task", "t_ms": 0},
            {"type": "turn_prompt", "role": "host", "ref": "x", "turn": 2,
             "origin_kind": "notify", "t_ms": 700},
        ]
        verdict, _ = behaviour_reference.classify(rows)
        self.assertIsNone(verdict)

    def test_detector_with_the_wrong_verdict_fails(self):
        for path, case in cases():
            if case["expect"]["verdict"] is None:
                continue
            result = replay_driver.run_case(case, wrong)
            with self.assertRaises(replay_driver.ExpectationFailure):
                replay_driver.check_expectations(case, result)

    def test_detector_that_fires_too_late_fails(self):
        late_failures = 0
        for path, case in cases():
            target = case["expect"]["must_precede_row"]
            if target is None or target == len(case["events"]) - 1:
                continue
            last = len(case["events"]) - 1

            def late(window, _last=last, _case=case):
                if len(window["events"]) - 1 == _last:
                    return {"verdict": _case["expect"]["verdict"], "evidence": {}}
                return {"verdict": None, "evidence": {}}

            result = replay_driver.run_case(case, late)
            with self.assertRaises(replay_driver.ExpectationFailure):
                replay_driver.check_expectations(case, result)
            late_failures += 1
        self.assertGreater(late_failures, 0, "every deadline must be exercised")


if __name__ == "__main__":
    unittest.main()
