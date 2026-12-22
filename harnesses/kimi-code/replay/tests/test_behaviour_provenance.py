#!/usr/bin/env python3
"""The extraction script and the provenance recompute (S-FX).

The archive lives outside the repo, so CI cannot recompute the committed corpus
from it. What CI *can* prove, and does here, is that the machinery which did that
recompute actually recomputes:

* the extractor builds a case from an archive and renders it byte-identically
  twice (the generator is deterministic);
* the verifier accepts the case it just built;
* flipping one byte of the archive makes the verifier fail that row;
* editing a label in the case makes the verifier fail on the projection;
* a row that smuggles text is refused both by the schema and by the scan.
"""
import json
import sys
import tempfile
import unittest
from pathlib import Path

_HERE = Path(__file__).resolve().parent
_REPLAY = _HERE.parent
sys.path.insert(0, str(_REPLAY))
sys.path.insert(0, str(_HERE))

import behaviour_synthetic  # noqa: E402
import extract_behaviour_corpus as extract  # noqa: E402
import replay_schema  # noqa: E402
import verify_behaviour_provenance as verify  # noqa: E402


class _ArchiveCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.archive, self.id_map = behaviour_synthetic.write_archive(self.root / "archive")
        self.corpus = self.root / "corpus"
        self.custody = self.root / "custody"
        self.corpus.mkdir()
        self.custody.mkdir()

    def tearDown(self):
        self._tmp.cleanup()

    def build(self, spec=None, out=None):
        spec = spec or behaviour_synthetic.SPEC
        tree = extract.read_archive({"old": self.archive}, json.loads(
            self.id_map.read_text(encoding="utf-8")))
        series = {file_id: extract.project_file(entries, family)
                  for file_id, (family, _path, entries) in tree.items()}
        case, window, _decisive = extract.build_case(spec, series[spec["file"]], "2030-01-01")
        extract.check_case(case)
        target = (out or self.corpus)
        target.mkdir(parents=True, exist_ok=True)
        target = target / f"{case['case_id']}.json"
        target.write_text(extract.render_case(case), encoding="utf-8", newline="\n")
        return case, window, target


class TestExtraction(_ArchiveCase):
    def test_case_builds_and_validates(self):
        case, window, _ = self.build()
        replay_schema.validate_case(case)
        self.assertEqual(case["seed"], "synthetic")
        self.assertEqual(case["expect"]["verdict"], "RETRY_NOT_CLASSIFIED")
        self.assertTrue(window)

    def test_generator_is_deterministic(self):
        first = self.build(out=self.root / "one")[2].read_bytes()
        second = self.build(out=self.root / "two")[2].read_bytes()
        self.assertEqual(first, second)

    def test_custody_keeps_the_raw_span_out_of_the_corpus(self):
        case, window, _ = self.build()
        path = extract.write_custody(self.custody, behaviour_synthetic.SPEC, window, case,
                                     {"old": self.archive}, behaviour_synthetic.LINKS)
        lines = [json.loads(line) for line in
                 path.read_text(encoding="utf-8").splitlines()]
        self.assertEqual(len(lines), len(case["events"]))
        self.assertIn("record", lines[0], "custody is where the raw text lives")
        for event in case["events"]:
            self.assertNotIn("text", event)
        self.assertEqual(extract.write_manifest(self.custody), 1)

    def test_a_case_is_dated_from_its_own_records(self):
        # The synthetic records are dated 2030-01-01; a stale fallback must not
        # win, or a spike case would carry another session's day.
        spec = behaviour_synthetic.SPEC
        tree = extract.read_archive({"old": self.archive}, behaviour_synthetic.LINKS)
        series = extract.project_file(tree["session-alpha"][2])
        case, _window, _decisive = extract.build_case(spec, series, "1999-01-01")
        self.assertEqual(case["incident_date"], "2030-01-01")

    def test_case_with_a_wrong_expectation_is_refused(self):
        spec = dict(behaviour_synthetic.SPEC,
                    expect={"verdict": "STATUS_WITHOUT_READ"})
        tree = extract.read_archive({"old": self.archive}, behaviour_synthetic.LINKS)
        series = extract.project_file(tree["session-alpha"][2])
        case, _window, _decisive = extract.build_case(spec, series, "2030-01-01")
        with self.assertRaises(extract.ExtractionError):
            extract.check_case(case)


class TestProvenance(_ArchiveCase):
    def test_verifier_accepts_the_generated_case(self):
        case, _, path = self.build()
        loaded, problems = verify.verify_case(path, {"old": self.archive},
                                              behaviour_synthetic.LINKS, {})
        self.assertEqual(problems, [])
        self.assertEqual(len(loaded["events"]), len(case["events"]))

    def test_flipped_archive_byte_fails_the_row(self):
        _, _, path = self.build()
        target = self.archive / behaviour_synthetic.LINKS["session-alpha"]["path"]
        raw = bytearray(target.read_bytes())
        needle = b"exceeds maximum allowed tokens"
        at = bytes(raw).index(needle)
        raw[at] = ord("R")
        target.write_bytes(bytes(raw))
        _, problems = verify.verify_case(path, {"old": self.archive},
                                        behaviour_synthetic.LINKS, {})
        self.assertTrue(problems)
        self.assertIn("sha256", problems[0][1])

    def test_relabelled_row_fails_the_projection(self):
        case, _, path = self.build()
        payload = json.loads(path.read_text(encoding="utf-8"))
        changed = False
        for event in payload["events"]:
            if event["type"] == "tool_result":
                event["ok"] = not event["ok"]
                changed = True
        self.assertTrue(changed, "the synthetic case must show a result row")
        path.write_text(json.dumps(payload, indent=2, sort_keys=True) + "\n",
                        encoding="utf-8", newline="\n")
        _, problems = verify.verify_case(path, {"old": self.archive},
                                         behaviour_synthetic.LINKS, {})
        self.assertTrue(problems)
        self.assertTrue(any("projection drifted" in detail or "ok" in detail
                            for _, detail in problems), problems)

    def test_smuggled_text_is_refused_and_counted(self):
        case, _, path = self.build()
        payload = json.loads(path.read_text(encoding="utf-8"))
        payload["events"][0]["text"] = "the tool printed something"
        with self.assertRaises(replay_schema.CaseSchemaError):
            replay_schema.validate_case(payload)
        hits = extract.scan_case(payload)
        self.assertTrue(any(kind == "content_field" for kind, _ in hits), hits)

    def test_scan_counts_a_secret_and_an_org_string(self):
        case, _, _ = self.build()
        payload = json.loads(extract.render_case(case))
        payload["source_note"] = "key sk-" + "A" * 24 + " in an example-org run"
        hits = extract.scan_text(extract.render_case(payload))
        kinds = {kind for kind, _ in hits}
        self.assertIn("secret", kinds)
        self.assertNotIn("org", kinds, "example-org is the neutral placeholder")

    def test_custody_may_not_live_in_the_repo(self):
        with self.assertRaises(SystemExit):
            extract.main(["--archive-root", str(self.archive),
                          "--id-map", str(self.id_map),
                          "--out", str(self.corpus),
                          "--custody", str(_REPLAY / "custody")])


if __name__ == "__main__":
    unittest.main()
