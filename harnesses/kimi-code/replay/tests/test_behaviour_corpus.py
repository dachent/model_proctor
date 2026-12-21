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
        loaded = cases()
        self.assertGreaterEqual(len(loaded), 25, "the step calls for ~25 fixtures")
        verdicts = {case["expect"]["verdict"] for _, case in loaded
                    if case["expect"]["verdict"]}
        self.assertGreaterEqual(len(verdicts), 12, sorted(verdicts))
        clean = [case for _, case in loaded if case["expect"]["verdict"] is None]
        self.assertGreaterEqual(len(clean), 5, "clean twins keep the rules honest")

    def test_every_event_key_in_the_enum_is_used(self):
        used = {case["event_key"] for _, case in cases()}
        self.assertEqual(used, replay_schema.BEHAVIOUR_EVENT_KEYS)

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

    def test_no_target_project_run_data(self):
        forbidden = {"ticket", "project", "repo", "run_id", "job_id", "ci_run"}
        for path, case in cases():
            for index, event in enumerate(case["events"]):
                self.assertFalse(forbidden & set(event),
                                 f"{path.name}[{index}] looks like run data")
            self.assertIn(case["seed"], replay_schema.BEHAVIOUR_SEEDS)

    def test_council_cases_carry_reviewer_output(self):
        council = [case for _, case in cases()
                   if case["event_key"].startswith("COU2-")]
        self.assertGreaterEqual(len(council), 3)
        for case in council:
            self.assertTrue(
                any(event["type"] in ("agent_text", "compact_summary")
                    and event.get("claim") == "verdict" for event in case["events"]),
                f"{case['case_id']} has no reviewer-output row")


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
