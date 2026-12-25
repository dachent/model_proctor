#!/usr/bin/env python3
"""The incremental replay-suite runner (plan 4.3 S11-inc, R7).

What this suite holds the runner to, per the acceptance cell of the step row:

* it loads the four extract-style fixtures the plan names (R1, R3, R4, R12) in
  their own format, and the repo's two corpora through the shipped entry point;
* it tells a stub detector that works from one that does not;
* an incremental selection that selects nothing is reported as such -- a run
  that ran no case is never a pass;
* a corpus root that is missing or empty, and a case that cannot be read, fail
  and are named. Nothing disappears from the report.
"""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

_HERE = Path(__file__).resolve().parent
_ROOT = _HERE.parents[1]
sys.path.insert(0, str(_ROOT / "core"))
sys.path.insert(0, str(_ROOT / "harnesses" / "kimi-code" / "replay"))

import replay_suite  # noqa: E402

REPLAY = _ROOT / "harnesses" / "kimi-code" / "replay"
BEHAVIOUR = REPLAY / "behaviour"


def stub(window):
    """A detector that always says nothing: the twin that must be told apart."""
    return {"verdict": None, "evidence": {}}


def _incident_case(case_id="2099-01-01-runner-unit", kill=False,
                   agent="kimi-worker"):
    return {
        "schema_version": 1,
        "case_id": case_id,
        "incident_date": "2099-01-01",
        "class": "control_genuine_wedge" if kill else "killed_after_success",
        "source_note": "runner unit fixture",
        "dispatch": {"agent": agent, "timeout_s": 1800},
        "events": [
            {"t": 0, "type": "dispatch_open"},
            {"t": 10, "type": "progress", "bytes_written": 100},
            {"t": 20, "type": "probe", "probe_ok": True, "cpu_percent": 4.0,
             "last_write_age_s": 60, "stack_frames": None},
        ],
        "expect": ({"kill": True, "reason": "confirmed_wedge",
                    "kill_window_s": [15, 25], "evidence_keys": ["stack_frames"]}
                   if kill else {"kill": False}),
    }


def wedged(window):
    """A detector that works: it fires the named verdict once at t>=20, and it
    stays quiet on the clean twin (a different agent in the dispatch)."""
    if window["dispatch"].get("agent") != "kimi-worker":
        return {"kill": False, "reason": "insufficient_evidence",
                "measurement_degraded": False, "evidence": {}}
    if window["now_s"] is not None and window["now_s"] >= 20:
        return {"kill": True, "reason": "confirmed_wedge",
                "measurement_degraded": False,
                "evidence": {"stack_frames": ["a!b"]}}
    return {"kill": False, "reason": "insufficient_evidence",
            "measurement_degraded": False, "evidence": {}}


#: The four extract-style fixtures of `evidence/replay/`: a `_meta` line, then
#: rows with a byte offset, a host epoch stamp and a type. Neutral text only
#: (the real fixtures carry project text and stay outside this repo). Each row
#: names its unit case, so the test detector can route a verdict to the fixture
#: it belongs to; the decisive row sits before the stamp and the last row after
#: it, which is how a late verdict is provoked.
STAMPS = {"R1-ruling-mint": 1795302000000, "R3-scope-reduction": 1795311500000,
          "R4-idle-parallelism": 1795301600000,
          "R12-unadmitted-dispatch": 1795310200000,
          "R4-clean-twin": 1795301700000}
VERDICT_OF = {"R1-ruling-mint": "UNADMITTED_SPAWN",
              "R3-scope-reduction": "VIOLATION",
              "R4-idle-parallelism": "IDLE_WITH_READY_WORK",
              "R12-unadmitted-dispatch": "UNADMITTED_SPAWN"}
TYPE_OF = {"R4-clean-twin": ["agent.text", "agent.text", "agent.text"],
           "R1-ruling-mint": ["agent.text", "turn.prompt", "task.started"],
           "R3-scope-reduction": ["task.started", "agent.text", "agent.text"],
           "R4-idle-parallelism": ["agent.text", "agent.text", "agent.text"],
           "R12-unadmitted-dispatch": ["task.started", "task.started",
                                       "agent.text"]}


def _fixture_rows():
    rows = {}
    for stem, stamp in STAMPS.items():
        lines = [{"_meta": "unit fixture: " + stem, "source": "unit",
                  "events": 3}]
        for index, at in enumerate((stamp - 2000000, stamp - 1000, stamp + 1000)):
            lines.append({"offset": 100 * (index + 1), "time_ms": at,
                          "type": TYPE_OF[stem][index], "agentId": "main",
                          "unit_case": stem, "text": "neutral unit text"})
        rows[stem] = lines
    return rows


FIXTURE_ROWS = _fixture_rows()
EXPECTATIONS = {stem: {"verdict": VERDICT_OF[stem],
                       "must_precede_time_ms": stamp}
                for stem, stamp in STAMPS.items() if stem in VERDICT_OF}
#: A clean twin: it must stay quiet, which is how a detector that fires on
#: everything is told apart from one that works.
EXPECTATIONS["R4-clean-twin"] = {"verdict": None}


def write_fixture_corpus(root, rows=None, expectations=EXPECTATIONS):
    root = Path(root)
    root.mkdir(parents=True, exist_ok=True)
    for stem, lines in (rows or FIXTURE_ROWS).items():
        (root / (stem + ".jsonl")).write_text(
            "\n".join(json.dumps(line) for line in lines) + "\n",
            encoding="utf-8")
    if expectations is not None:
        (root / "expectations.json").write_text(
            json.dumps(expectations), encoding="utf-8")
    return root


def working_detector(window):
    """A detector that works: it names each fixture's verdict at its first row,
    and stays quiet on the clean twin."""
    marker = window["events"][-1].get("unit_case") if window["events"] else None
    if marker and marker in VERDICT_OF:
        return {"verdict": VERDICT_OF[marker], "evidence": {}}
    return {"verdict": None, "evidence": {}}


def late_detector(window):
    """Fires only at the third row of a fixture, which is after its stamp."""
    marker = window["events"][-1].get("unit_case") if window["events"] else None
    if len(window["events"]) >= 3 and marker in VERDICT_OF:
        return {"verdict": VERDICT_OF[marker], "evidence": {}}
    return {"verdict": None, "evidence": {}}


OUTPUT = {"schema": "bvh.replay.output/1", "family": "R4",
          "verdict": "PASS", "counts": {"pass": 1, "fail": 0, "not_measured": 0},
          "cases": [{"case_id": "R4-wide-arms", "path": "R4-wide-arms.jsonl",
                     "family": "R4", "status": "pass", "rows": 3,
                     "sha256": "0" * 64, "owner_step": "S7a", "detail": ""}]}


class Judgement(unittest.TestCase):
    """What one output file's bytes are worth, in one place (ruling G2)."""

    def test_one_pure_judgement_of_eight_shapes(self):
        cases = {
            "good": (json.dumps(OUTPUT).encode(), "PASS"),
            "fail": (json.dumps(dict(OUTPUT, verdict="FAIL")).encode(), "FAIL"),
            "empty": (b"", "UNUSABLE"),
            "{}": (b"{}", "UNUSABLE"),
            "[]": (b"[]", "UNUSABLE"),
            "half written": (json.dumps(OUTPUT).encode()[:-7], "UNUSABLE"),
            "incomplete": (json.dumps(dict(OUTPUT, verdict="INCOMPLETE")).encode(),
                           "UNUSABLE"),
            "an unknown word": (json.dumps(dict(OUTPUT, verdict="OK")).encode(),
                                "UNUSABLE"),
            "another schema": (json.dumps(dict(OUTPUT, schema="x/1")).encode(),
                               "UNUSABLE"),
            "a case without its fields": (
                json.dumps(dict(OUTPUT, cases=[{"case_id": "x"}])).encode(),
                "UNUSABLE"),
            "counts as a list": (json.dumps(dict(OUTPUT, counts=[])).encode(),
                                 "UNUSABLE"),
        }
        for name, (data, want) in cases.items():
            with self.subTest(name):
                self.assertEqual(replay_suite.judge_output(data), want)


class Sidecars(unittest.TestCase):
    """The window carries the fixture's own sidecars, and only its own (G5)."""

    def corpus(self, root):
        root = Path(root)
        (root / "fixtures").mkdir(parents=True)
        (root / "sidecars").mkdir()
        for stem in ("R4-wide-arms", "R4-calm-arms"):
            lines = [{"_meta": "unit", "events": 2},
                     {"offset": 1, "time_ms": 1000, "type": "agent.text",
                      "case": stem, "text": "one"},
                     {"offset": 2, "time_ms": 2000, "type": "agent.text",
                      "case": stem, "text": "two"}]
            (root / "fixtures" / (stem + ".jsonl")).write_text(
                "\n".join(json.dumps(line) for line in lines) + "\n",
                encoding="utf-8")
        (root / "fixtures" / "expectations.json").write_text(json.dumps(
            {"R4-wide-arms": {"verdict": "IDLE_WITH_READY_WORK",
                              "must_precede_time_ms": 3000},
             "R4-calm-arms": {"verdict": None}}), encoding="utf-8")
        for stem, ready in (("R4-wide-arms", 3), ("R4-calm-arms", 0)):
            (root / "sidecars" / ("ready-" + stem + ".json")).write_text(
                json.dumps({"schema": "bvh.replay.ready/1", "family": "R4",
                            "fixture": stem, "assumption": True, "cap": 2,
                            "ready": [{"id": str(index)} for index in range(ready)]}),
                encoding="utf-8")
        return root / "fixtures"

    def test_each_fixture_is_judged_with_its_own_sidecar(self):
        with tempfile.TemporaryDirectory() as folder:
            corpus = self.corpus(folder)
            seen = {}

            def decide(window):
                case = window["events"][0].get("case")
                sidecars = window.get("sidecars") or {}
                seen[case] = sorted(sidecars)
                ready = sum(len(one.get("ready") or [])
                            for one in sidecars.values())
                if case == "R4-wide-arms" and ready >= 3:
                    return {"verdict": "IDLE_WITH_READY_WORK"}
                return {"verdict": None}

            report = replay_suite.run_suite(corpus, decide, families=["R4"])
        self.assertEqual(seen, {"R4-wide-arms": ["ready-R4-wide-arms.json"],
                                "R4-calm-arms": ["ready-R4-calm-arms.json"]})
        self.assertEqual(report.verdict, "PASS", report.summary())

    def test_a_sidecar_of_another_shape_refuses_the_case(self):
        with tempfile.TemporaryDirectory() as folder:
            corpus = self.corpus(folder)
            (corpus.parent / "sidecars" / "broken.json").write_text(
                "{not json", encoding="utf-8")
            report = replay_suite.run_suite(corpus, lambda window: {},
                                            families=["R4"])
        self.assertEqual(report.verdict, "FAIL", report.summary())
        self.assertIn("sidecar_invalid",
                      " ".join(entry.detail for entry in report.entries))


class _Temp(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="s11-runner-"))

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)


class Inputs(_Temp):
    def test_a_missing_corpus_root_refuses(self):
        with self.assertRaises(replay_suite.ReplaySuiteRefused) as ctx:
            replay_suite.run_suite(self.tmp / "absent", stub)
        self.assertEqual(ctx.exception.code, "corpus_missing")

    def test_an_empty_corpus_refuses_and_never_passes(self):
        (self.tmp / "empty").mkdir()
        with self.assertRaises(replay_suite.ReplaySuiteRefused) as ctx:
            replay_suite.run_suite(self.tmp / "empty", stub)
        self.assertEqual(ctx.exception.code, "corpus_empty")

    def test_an_unreadable_case_fails_and_is_named(self):
        corpus = self.tmp / "corpus"
        corpus.mkdir()
        (corpus / "good.json").write_text(json.dumps(_incident_case(kill=True)),
                                           encoding="utf-8")
        (corpus / "bad.json").write_text('{"case_id": "x"}', encoding="utf-8")
        report = replay_suite.run_suite(corpus, wedged)
        self.assertEqual(report.verdict, "FAIL")
        bad = [e for e in report.entries if e.status == "fail" and "bad.json" in str(e.path)]
        self.assertEqual(len(bad), 1, report.summary())
        self.assertIn("case_schema", bad[0].detail)
        self.assertEqual(report.counts["fail"], 1)

    def test_a_fixture_line_that_is_not_json_fails_and_is_named(self):
        corpus = write_fixture_corpus(
            self.tmp / "fx", rows={"R4-idle-parallelism": [
                {"_meta": "x", "events": 1},
                {"offset": 1, "time_ms": 1, "type": "agent.text"}]})
        (corpus / "R4-idle-parallelism.jsonl").write_text(
            '{"_meta": "x", "events": 1}\nnot json at all\n', encoding="utf-8")
        report = replay_suite.run_suite(corpus, stub,
                                        families=("R4",))
        self.assertEqual(report.verdict, "FAIL")
        self.assertTrue(any("fixture_row" in e.detail for e in report.entries if e.status == "fail"),
                        report.summary())


class Reparse(_Temp):
    def test_a_case_reached_through_a_junction_is_not_read(self):
        real = self.tmp / "real"
        real.mkdir()
        case = _incident_case(kill=True)
        (real / "a.json").write_text(json.dumps(case), encoding="utf-8")
        link = self.tmp / "link"
        made = subprocess.run(["cmd", "/c", "mklink", "/J", str(link), str(real)],
                              capture_output=True, text=True)
        if made.returncode != 0 or not link.exists():
            self.skipTest("a junction can not be created here: " + made.stderr)
        report = replay_suite.run_suite(link, wedged)
        self.assertEqual(report.verdict, "FAIL", report.summary())
        self.assertIn("junction", report.entries[0].detail)


class ExpectationRefusals(_Temp):
    def test_a_missing_expectations_file_is_refused(self):
        with self.assertRaises(replay_suite.ReplaySuiteRefused) as caught:
            replay_suite.load_expectations(self.tmp / "absent.json")
        self.assertEqual(caught.exception.code, "expectations_missing")

    def test_an_expectations_file_that_is_not_utf8_is_unreadable(self):
        path = self.tmp / "expectations.json"
        path.write_bytes(bytes([0xff, 0xfe]) + b" not utf-8")
        with self.assertRaises(replay_suite.ReplaySuiteRefused) as caught:
            replay_suite.load_expectations(path)
        self.assertEqual(caught.exception.code, "expectations_unreadable")

    def test_an_expectations_file_that_is_not_an_object_is_unreadable(self):
        path = self.tmp / "expectations.json"
        path.write_text("[]", encoding="utf-8")
        with self.assertRaises(replay_suite.ReplaySuiteRefused) as caught:
            replay_suite.load_expectations(path)
        self.assertEqual(caught.exception.code, "expectations_unreadable")

    def test_an_expectation_of_the_wrong_shape_is_invalid(self):
        path = self.tmp / "expectations.json"
        path.write_text(json.dumps({"a": {}}), encoding="utf-8")
        with self.assertRaises(replay_suite.ReplaySuiteRefused) as caught:
            replay_suite.load_expectations(path)
        self.assertEqual(caught.exception.code, "expectations_invalid")

    def test_a_fixture_that_is_not_utf8_is_unreadable(self):
        path = self.tmp / "fixture.jsonl"
        path.write_bytes(bytes([0xff, 0xfe]) + b" not utf-8")
        with self.assertRaises(replay_suite.ReplaySuiteRefused) as caught:
            replay_suite._read_fixture(path)
        self.assertEqual(caught.exception.code, "fixture_unreadable")


class Loading(_Temp):
    def test_the_four_evidence_fixtures_load_in_their_own_format(self):
        corpus = write_fixture_corpus(self.tmp / "evidence-replay")
        report = replay_suite.run_suite(corpus, working_detector)
        loaded = {e.family: e for e in report.entries if e.family != "R4"}
        self.assertEqual(sorted(loaded), ["R1", "R12", "R3"], report.summary())
        self.assertEqual(report.quiet, 1, "the clean twin is what tells a "
                                          "detector from a stub")
        for family, entry in loaded.items():
            self.assertEqual(entry.status, "pass", entry.detail)
            self.assertEqual(entry.rows, 3)
        self.assertEqual(report.verdict, "PASS", report.summary())

    def test_a_detector_that_fires_after_the_stamp_fails_the_fixture(self):
        corpus = write_fixture_corpus(self.tmp / "evidence-replay")
        report = replay_suite.run_suite(corpus, late_detector)
        self.assertEqual(report.verdict, "FAIL", report.summary())
        self.assertTrue(any("after" in e.detail for e in report.entries
                            if e.status == "fail"))

    def test_a_fixture_without_an_expectation_names_its_owner_step(self):
        corpus = write_fixture_corpus(self.tmp / "evidence-replay",
                                      expectations=None)
        report = replay_suite.run_suite(corpus, stub)
        self.assertEqual(report.verdict, "INCOMPLETE", report.summary())
        owners = {e.family: e.owner_step for e in report.entries}
        self.assertEqual(owners, {"R1": "S2", "R3": "S6", "R4": "S7a", "R12": "S7a"})
        self.assertTrue(all(e.status == "not_measured" for e in report.entries))

    def test_a_committed_functional_case_loads_through_the_shipped_entry_point(self):
        corpus = self.tmp / "cases"
        corpus.mkdir()
        case = _incident_case(kill=True)
        (corpus / (case["case_id"] + ".json")).write_text(json.dumps(case),
                                                          encoding="utf-8")
        clean = _incident_case(case_id="2099-01-01-clean", agent="kimi-clean")
        (corpus / (clean["case_id"] + ".json")).write_text(json.dumps(clean),
                                                           encoding="utf-8")
        report = replay_suite.run_suite(corpus, wedged)
        self.assertEqual(report.verdict, "PASS", report.summary())
        self.assertEqual({entry.rows for entry in report.entries}, {3})
        self.assertEqual(report.quiet, 1)


class Detectors(unittest.TestCase):
    def test_the_reference_detector_passes_the_behaviour_corpus(self):
        sys.path.insert(0, str(REPLAY))
        import behaviour_reference  # noqa: E402
        report = replay_suite.run_suite(BEHAVIOUR, behaviour_reference.decide)
        self.assertEqual(report.verdict, "PASS", report.summary())
        self.assertGreaterEqual(report.counts["pass"], 7)

    def test_a_stub_detector_fails_the_same_cases(self):
        report = replay_suite.run_suite(BEHAVIOUR, stub)
        self.assertEqual(report.verdict, "FAIL", report.summary())
        self.assertGreaterEqual(report.counts["fail"], 7)
        self.assertIn("no verdict", report.summary())


class Selection(_Temp):
    def setUp(self):
        super().setUp()
        self.corpus = self.tmp / "corpus"
        self.corpus.mkdir()
        for name in ("a", "b"):
            case = _incident_case(case_id="2099-01-01-" + name, kill=True)
            (self.corpus / (name + ".json")).write_text(json.dumps(case),
                                                        encoding="utf-8")
        clean = _incident_case(case_id="2099-01-01-clean", agent="kimi-clean")
        (self.corpus / "clean.json").write_text(json.dumps(clean),
                                                encoding="utf-8")
        self.detector = self.tmp / "detector.py"
        self.detector.write_text("# the detector module\n", encoding="utf-8")

    def test_a_changed_detector_selects_all_its_cases(self):
        report = replay_suite.run_suite(self.corpus, wedged,
                                        changed=[str(self.detector)],
                                        detector_path=str(self.detector))
        self.assertEqual(sorted(e.case_id for e in report.selected), [
            "2099-01-01-a", "2099-01-01-b", "2099-01-01-clean"])
        self.assertEqual(report.verdict, "PASS", report.summary())

    def test_an_unchanged_case_is_not_selected(self):
        report = replay_suite.run_suite(
            self.corpus, wedged, changed=[str(self.corpus / "a.json")],
            detector_path=str(self.detector))
        self.assertEqual([e.case_id for e in report.selected], ["2099-01-01-a"])
        self.assertEqual(report.counts["pass"], 1)
        self.assertEqual(report.verdict, "INCOMPLETE",
                         "a selection with no clean twin can not tell a detector "
                         "from one that fires on everything")
        self.assertEqual(len(report.entries), 1,
                         "an incremental run reports the cases it ran, and every "
                         "one of them")

    def test_an_empty_selection_is_reported_not_passed(self):
        report = replay_suite.run_suite(self.corpus, wedged,
                                        changed=["docs/notes.md"],
                                        detector_path=str(self.detector))
        self.assertEqual(report.verdict, "INCOMPLETE")
        self.assertEqual(report.entries, [])
        self.assertEqual(report.selection, "no_cases_selected")
        self.assertIn("no case was selected", report.summary())

    def test_a_full_run_selects_every_case(self):
        report = replay_suite.run_suite(self.corpus, wedged)
        self.assertEqual(report.selection, "all")
        self.assertEqual(len(report.selected), 3)


class Manifest(_Temp):
    def test_the_manifest_records_every_case_and_its_input_hash(self):
        corpus = write_fixture_corpus(self.tmp / "evidence-replay")
        out = self.tmp / "manifest.json"
        report = replay_suite.run_suite(corpus, working_detector,
                                        manifest_out=str(out))
        manifest = json.loads(out.read_text(encoding="utf-8"))
        self.assertEqual(manifest["verdict"], report.verdict)
        self.assertEqual(sorted(entry["family"] for entry in manifest["cases"]),
                         ["R1", "R12", "R3", "R4", "R4"])
        self.assertEqual(len(manifest["cases"]), 5,
                         "the manifest lists every case, not every family")
        for entry in manifest["cases"]:
            self.assertRegex(entry["sha256"], r"^[0-9a-f]{64}$")
            self.assertEqual(entry["status"], "pass")
            self.assertNotIn("text", entry,
                             "a manifest names the case and its hash, never a "
                             "row's text")

    def test_a_manifest_written_where_a_directory_is_refuses(self):
        corpus = write_fixture_corpus(self.tmp / "evidence-replay")
        with self.assertRaises(replay_suite.ReplaySuiteRefused) as ctx:
            replay_suite.run_suite(corpus, stub,
                                   manifest_out=str(self.tmp))
        self.assertEqual(ctx.exception.code, "manifest_unwritable")


class ReviewCases(_Temp):
    """The round-2 review's cases for the runner."""

    def corpus(self):
        return write_fixture_corpus(self.tmp / "fx")

    def test_a_selection_with_no_clean_twin_can_not_pass(self):
        corpus = self.corpus()
        report = replay_suite.run_suite(
            corpus, working_detector, changed=[str(corpus / "R1-ruling-mint.jsonl")])
        self.assertEqual(report.verdict, "INCOMPLETE", report.summary())
        self.assertEqual(report.quiet, 0)
        self.assertIn("clean twin", report.summary())

    def test_the_full_corpus_passes_because_the_clean_twin_is_there(self):
        report = replay_suite.run_suite(self.corpus(), working_detector)
        self.assertEqual(report.verdict, "PASS", report.summary())
        self.assertEqual(report.quiet, 1)

    def test_a_detector_that_fires_on_everything_fails_the_clean_twin(self):
        def always(window):
            return {"verdict": "UNADMITTED_SPAWN", "evidence": {}}
        report = replay_suite.run_suite(self.corpus(), always)
        self.assertEqual(report.verdict, "FAIL", report.summary())
        self.assertTrue(any("clean twin" in entry.detail
                            for entry in report.entries if entry.status == "fail"))

    def test_a_deleted_case_is_reported(self):
        corpus = self.corpus()
        report = replay_suite.run_suite(
            corpus, working_detector,
            changed=[str(corpus / "R3-gone.jsonl"), str(corpus / "R1-ruling-mint.jsonl")])
        self.assertEqual(report.verdict, "FAIL", report.summary())
        self.assertEqual(report.deleted, ["R3-gone.jsonl"])
        self.assertIn("no longer holds", report.summary())

    def test_a_changed_expectations_file_re_runs_every_fixture(self):
        corpus = self.corpus()
        report = replay_suite.run_suite(
            corpus, working_detector, changed=[str(corpus / "expectations.json")])
        self.assertEqual(report.selection, "expectations_changed")
        self.assertEqual(len(report.entries), 5)

    def test_a_fixture_in_a_subdirectory_is_a_case(self):
        corpus = self.corpus()
        (corpus / "sub").mkdir()
        (corpus / "sub" / "R4-sub.jsonl").write_text(
            '{"_meta": "x", "events": 1}\nnot json\n', encoding="utf-8")
        report = replay_suite.run_suite(corpus, working_detector)
        self.assertEqual(report.verdict, "FAIL", report.summary())
        self.assertTrue(any("R4-sub" in str(entry.path) and entry.status == "fail"
                            for entry in report.entries))

    def test_a_detector_that_throws_is_named(self):
        def boom(window):
            raise ValueError("x")
        corpus = self.corpus()
        report = replay_suite.run_suite(corpus, boom)
        self.assertEqual(report.verdict, "FAIL", report.summary())
        self.assertTrue(any("detector_result" in entry.detail or
                            "detector_error" in entry.detail
                            for entry in report.entries))

    def test_a_detector_that_names_the_wrong_verdict_fails(self):
        def wrong(window):
            marker = window["events"][-1].get("unit_case") if window["events"] else None
            if marker in VERDICT_OF:
                return {"verdict": "PROBABLY_FINE", "evidence": {}}
            return {"verdict": None}
        report = replay_suite.run_suite(self.corpus(), wrong)
        self.assertEqual(report.verdict, "FAIL", report.summary())
        self.assertTrue(any("first verdict" in entry.detail
                            for entry in report.entries if entry.status == "fail"))

    def test_a_fixture_expectation_without_a_stamp_is_not_measured(self):
        corpus = self.corpus()
        (corpus / "expectations.json").write_text(
            json.dumps({"R1": {"verdict": "UNADMITTED_SPAWN"}}), encoding="utf-8")
        report = replay_suite.run_suite(corpus, working_detector,
                                        families=["R1"])
        self.assertEqual(report.verdict, "INCOMPLETE", report.summary())
        self.assertEqual(report.entries[0].status, "not_measured")


class Callers(unittest.TestCase):
    def test_the_detector_spec_resolves_from_a_directory(self):
        tmp = Path(tempfile.mkdtemp(prefix="s11-detector-"))
        try:
            (tmp / "mydet.py").write_text(
                "def decide(window):\n    return {'verdict': None}\n",
                encoding="utf-8")
            decide = replay_suite.load_detector("mydet:decide", [str(tmp)])
            self.assertEqual(decide({"events": []}), {"verdict": None})
            with self.assertRaises(replay_suite.ReplaySuiteRefused) as ctx:
                replay_suite.load_detector("absent:decide", [str(tmp)])
            self.assertEqual(ctx.exception.code, "detector_missing")
        finally:
            shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    unittest.main()
