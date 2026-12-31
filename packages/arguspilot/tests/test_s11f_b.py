#!/usr/bin/env python3
"""S11f-B: the two inputs the plan gives S11f — the PUB-1a count corpus and the
CTL-6 calibration record — through the paths that ship them.

PUB-1a (5 #22, R11): a count script is registered only after it returns the known
totals on a control corpus holding a duplicate, a contrary and an unclassifiable
row. The corpus is `docs/controls/count-corpus`, the script
`scripts/count_rows.py`, and the publish gate refuses a permission when the
config at main names a count corpus and the run carries no typed count.
CTL-6 (5 #49, R9): only a calibrated blocking gate blocks. The record is
`docs/controls/calibration.json`, built by `scripts/build_calibration.py` from
`docs/controls/calibration-corpus`, and read by `core/control_registry.py
--check`.
"""
import hashlib
import json
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
PKG = HERE.parent
ROOT = HERE.parents[2]
CORE = ROOT / "core"
for _path in (PKG, CORE, ROOT / "scripts"):
    if str(_path) not in sys.path:
        sys.path.insert(0, str(_path))

import build_calibration  # noqa: E402
import control_registry  # noqa: E402
import counts  # noqa: E402
import gate_calibration  # noqa: E402
import publish_gate  # noqa: E402

CORPUS = ROOT / "docs" / "controls" / "count-corpus"
COUNT_SCRIPT = ROOT / "scripts" / "count_rows.py"
RECORD = ROOT / "docs" / "controls" / "calibration.json"
CASES = ROOT / "docs" / "controls" / "calibration-corpus" / "cases.json"
SCAN = {"scan": "secret-engine/v1", "fail_closed": True}
ARTIFACT = '{"report": "sprint summary", "rows": 8}\n'
ARTIFACT_SHA = hashlib.sha256(ARTIFACT.encode("utf-8")).hexdigest()


def run_counts(argv):
    """The shipped counts CLI, in this process; (exit code, report)."""
    import contextlib
    import io
    buffer = io.StringIO()
    with contextlib.redirect_stdout(buffer):
        code = counts.main(argv)
    return code, json.loads(buffer.getvalue().strip())


def copy_corpus(target):
    shutil.copytree(str(CORPUS), str(target))
    return target


class Corpus(unittest.TestCase):
    """PUB-1a: the control corpus and the shipped script."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="s11f-corpus-"))

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_the_shipped_corpus_is_fit_and_registers_the_shipped_script(self):
        code, report = run_counts(["--corpus", str(CORPUS), "--script",
                                   str(COUNT_SCRIPT), "--register",
                                   str(self.tmp / "row.json")])
        self.assertEqual(code, 0, report)
        self.assertTrue(report["registered"])
        self.assertEqual((report["rows"], report["duplicate"], report["contrary"],
                          report["unclassifiable"], report["total"]),
                         (10, 2, 1, 3, 4))
        self.assertTrue((self.tmp / "row.json").is_file())

    def test_a_corpus_that_disagrees_with_its_own_rows_is_refused(self):
        corpus = copy_corpus(self.tmp / "corpus")
        expected = json.loads((corpus / "expected.json").read_text(encoding="utf-8"))
        expected["duplicate"] = 0
        (corpus / "expected.json").write_text(json.dumps(expected), encoding="utf-8",
                                              newline="\n")
        code, report = run_counts(["--corpus", str(corpus), "--script",
                                   str(COUNT_SCRIPT)])
        self.assertEqual(code, 1)
        self.assertEqual(report["code"], "count_corpus_unfit")

    def test_a_corpus_whose_rows_disagree_with_its_answer_is_refused(self):
        """PUB-1a (audit-ja): the corpus's own marks are counted, not trusted.

        One plain row marked `duplicate` keeps every total adding up (rows 8,
        accounted 8) and only the per-shape count can refuse it — so a
        per-shape check that is skipped cannot hide here.
        """
        corpus = copy_corpus(self.tmp / "corpus")
        rows = (corpus / "rows.jsonl").read_text(encoding="utf-8").splitlines()
        # a row changed under the same answer: c4 loses its second result, so the
        # contrary is gone and the corpus's own answer no longer holds (r28: the
        # marks are a reader's labels; the rows are what is counted)
        rows = [line for line in rows if '"c4"' not in line]
        (corpus / "rows.jsonl").write_text("\n".join(rows) + "\n",
                                           encoding="utf-8", newline="\n")
        code, report = run_counts(["--corpus", str(corpus), "--script",
                                   str(COUNT_SCRIPT)])
        self.assertEqual(code, 1, report)
        self.assertEqual(report["code"], "count_corpus_unfit")

    def test_a_script_that_mis_totals_is_not_registered(self):
        wrong = self.tmp / "wrong.py"
        wrong.write_text(
            "import json, sys\n"
            "classes = [line.strip() for line in open(sys.argv[2], encoding='utf-8')"
            " if line.strip()]\n"
            "print(json.dumps({'rows': 8, 'per_class': {'unit': 2, 'integration': 1},\n"
            "  'duplicate': 2, 'contrary': 1, 'unclassifiable': 2, 'total': 4}))\n",
            encoding="utf-8", newline="\n")
        code, report = run_counts(["--corpus", str(CORPUS), "--script", str(wrong)])
        self.assertEqual(code, 1)
        self.assertEqual(report["code"], "count_mis_total")


class Shop:
    """A checkout-shaped folder: an artifact, a corpus, the count script."""

    def __init__(self):
        self.dir = Path(tempfile.mkdtemp(prefix="s11f-publish-"))
        self.corpus = copy_corpus(self.dir / "controls" / "corpus")
        self.script = self.dir / "controls" / "count_rows.py"
        shutil.copyfile(str(COUNT_SCRIPT), str(self.script))
        self.artifact = self.dir / "dist" / "report.json"
        self.artifact.parent.mkdir(parents=True, exist_ok=True)
        self.artifact.write_text(ARTIFACT, encoding="utf-8", newline="\n")
        self.run_path = self.dir / "run.json"

    def close(self):
        shutil.rmtree(self.dir, ignore_errors=True)

    def config(self, with_count=True):
        publish = {"stage": "publish", "credential": "PUBLISH_TOKEN",
                   "gates": ["suite", "counts"]}
        if with_count:
            publish["count"] = "controls/corpus"
        document = {"schema": "bvh.publish.pipeline/1", "publish": publish}
        return publish_gate.validate_config(document), document

    def project_rows(self):
        """The project's own rows: never the control corpus's own file (r28)."""
        path = self.dir / "project-rows.jsonl"
        path.write_text('{"id": "p1", "class": "unit", "result": "pass"}\n'
                        '{"id": "p2", "class": "integration", "result": "fail"}\n',
                        encoding="utf-8", newline="\n")
        return path

    def count_record(self, corpus=None):
        """A `bvh.counts.record/1`: the script's answer on the project's rows."""
        folder = Path(corpus or self.corpus)
        # the classes come from the shop's own corpus copy; the record names the
        # folder under test, which the gate judges by its content
        _f, classes, _corpus_rows, _expected = counts.read_corpus(self.corpus)
        rows = self.project_rows()
        lines = rows.read_text(encoding="utf-8").splitlines()
        answer = counts.count_rows(lines, classes)
        return {"schema": counts.RECORD_SCHEMA,
                "script": {"path": str(self.script)},
                "corpus": {"path": str(folder)},
                "rows": str(rows),
                "classes": list(classes),
                "total": answer["total"], "per_class": answer["per_class"],
                "duplicate": answer["duplicate"],
                "contrary": answer["contrary"],
                "unclassifiable": answer["unclassifiable"]}

    def document(self, with_count=None, config_sha=None, **over):
        run = {"schema": "bvh.publish.run/1", "run_id": "run-1",
               "trigger": "push", "ref": "refs/heads/main", "target": "docs-site",
               "at": "2026-12-20T00:00:00Z",
               "gates": {name: {"status": "pass",
                                "artifact_sha256": ARTIFACT_SHA}
                         for name in ("suite", "counts")},
               "artifact": {"path": str(self.artifact), "bytes": len(ARTIFACT),
                            "sha256": ARTIFACT_SHA, "written": True,
                            "complete": True},
               "ticket": {"key": "PROJ-11", "state": "open"}}
        if with_count is not None:
            run["count"] = with_count
        run.update(over)
        run["config_sha256"] = config_sha or self.config_sha
        return run

    def decide(self, config, document):
        run = publish_gate.validate_run(document, str(self.run_path))
        return publish_gate.decide(config, "0" * 40, self.config_sha, run,
                                   str(self.run_path), SCAN)


class PublishCount(unittest.TestCase):
    """PUB-1a: the publish gate judges the typed count before publishing."""

    def setUp(self):
        self.shop = Shop()
        self.config, self.config_document = self.shop.config()
        self.shop.config_sha = hashlib.sha256(
            json.dumps(self.config_document, sort_keys=True).encode("utf-8")
        ).hexdigest()

    def tearDown(self):
        self.shop.close()

    def test_a_config_that_names_a_count_gets_no_permission_without_one(self):
        with self.assertRaises(publish_gate.Refused) as caught:
            self.shop.decide(self.config, self.shop.document())
        self.assertEqual(caught.exception.code, "publish_count_unchecked")

    def test_a_typed_count_on_the_named_corpus_publishes(self):
        record = self.shop.count_record()
        publish, parked, code, _detail, permission = self.shop.decide(
            self.config, self.shop.document(with_count=record))
        self.assertTrue(publish)
        self.assertFalse(parked)
        self.assertEqual(code, "publish_allowed")
        self.assertEqual(permission["count"]["total"], 2)
        self.assertEqual(permission["count"]["rows"], 2)

    def test_a_corpus_of_other_content_is_refused_by_name(self):
        """r30: one corpus, by content — a copy of it is fine, another is not."""
        import shutil
        other = copy_corpus(self.shop.dir / "elsewhere" / "corpus")
        rows = (other / "rows.jsonl").read_text(encoding="utf-8").splitlines()
        rows.append('{"id": "c9", "class": "unit", "result": "pass"}')
        (other / "rows.jsonl").write_text("\n".join(rows) + "\n",
                                          encoding="utf-8", newline="\n")
        record = self.shop.count_record(corpus=other)
        with self.assertRaises(publish_gate.Refused) as caught:
            self.shop.decide(self.config, self.shop.document(with_count=record))
        self.assertEqual(caught.exception.code, "publish_count_unchecked")
        self.assertIn("not this harness's control corpus",
                      caught.exception.detail)
        # the pinned corpus itself, copied elsewhere, is still the one corpus
        same = shutil.copytree(str(CORPUS), str(self.shop.dir / "copy"))
        row = self.shop.count_record(corpus=Path(same))
        publish, _parked, code, _detail, permission = self.shop.decide(
            self.config, self.shop.document(with_count=row))
        self.assertTrue(publish)
        self.assertEqual(code, "publish_allowed")
        self.assertEqual(permission["count"]["total"], 2)

    def test_a_count_whose_totals_the_script_does_not_agree_with_is_refused(self):
        record = self.shop.count_record()
        record["total"] = 99
        with self.assertRaises(publish_gate.Refused) as caught:
            self.shop.decide(self.config, self.shop.document(with_count=record))
        self.assertEqual(caught.exception.code, "publish_count_unchecked")
        self.assertIn("count_mis_total", caught.exception.detail)

    def test_a_count_that_is_not_a_record_is_invalid(self):
        with self.assertRaises(publish_gate.Refused) as caught:
            publish_gate.validate_run(self.shop.document(with_count="8"))
        self.assertEqual(caught.exception.code, "publish_invalid")

    def test_a_config_that_names_no_count_publishes_without_one(self):
        config, document = self.shop.config(with_count=False)
        config_sha = hashlib.sha256(
            json.dumps(document, sort_keys=True).encode("utf-8")).hexdigest()
        run = publish_gate.validate_run(
            self.shop.document(config_sha=config_sha), str(self.shop.run_path))
        publish, _parked, code, _detail, permission = publish_gate.decide(
            config, "0" * 40, config_sha, run, str(self.shop.run_path), SCAN)
        self.assertTrue(publish)
        self.assertEqual(code, "publish_allowed")
        self.assertNotIn("count", permission)

class Calibration(unittest.TestCase):
    """CTL-6: the record the builder measures and the check that reads it."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="s11f-cal-"))

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_the_shipped_record_is_exactly_what_the_builder_measures(self):
        import contextlib
        import io
        out = self.tmp / "calibration.json"
        with contextlib.redirect_stdout(io.StringIO()):
            code = build_calibration.main(["--root", str(ROOT), "--out", str(out)])
        self.assertEqual(code, 0)
        self.assertEqual(out.read_text(encoding="utf-8"),
                         RECORD.read_text(encoding="utf-8"),
                         "the record is stale: run scripts/build_calibration.py")

    def test_the_shipped_record_calibrates_its_blocking_gate(self):
        records = gate_calibration.load(str(RECORD), base_dir=str(ROOT))
        verdict = gate_calibration.evaluate_all(records, base_dir=str(ROOT))
        self.assertTrue(verdict["ok"], verdict)
        self.assertEqual(verdict["blocking"], 1)
        self.assertEqual(verdict["calibrated"], 1)
        blocking = [one for one in verdict["verdicts"] if one["blocking"]][0]
        self.assertEqual(blocking["gate"], "outbound-scan")
        self.assertGreaterEqual(blocking["counts"]["agreed_accepted"], 1)
        self.assertGreaterEqual(blocking["counts"]["agreed_rejected"], 1)

    def test_the_advisory_gate_names_why_it_blocks_nothing(self):
        records = gate_calibration.load(str(RECORD), base_dir=str(ROOT))
        advisory = [one for one in records if not one["blocking"]]
        self.assertEqual(len(advisory), 1)
        self.assertTrue(advisory[0]["reason"].strip())
        self.assertEqual(advisory[0]["samples"], [])

    def test_a_gate_that_passes_what_the_platform_rejected_is_not_calibrated(self):
        records = gate_calibration.load(str(RECORD), base_dir=str(ROOT))
        for record in records:
            for sample in record["samples"]:
                if sample["platform"] == "rejected":
                    sample["local"] = "accepted"
                    break
        verdicts = [gate_calibration.evaluate(one, base_dir=str(ROOT))
                    for one in records]
        blocked = [one for one in verdicts if one["blocking"]][0]
        self.assertFalse(blocked["calibrated"])
        self.assertEqual(blocked["code"], "calibration_missed_rejection")

    def test_the_builder_refuses_a_corpus_whose_expected_answer_drifted(self):
        gates, cases = build_calibration._read(str(CASES))
        drifted = [dict(one, local_expected="accepted")
                   if one["id"] == "secret-aws" else dict(one) for one in cases]
        with self.assertRaises(build_calibration.Refused) as caught:
            build_calibration.measure(gates, drifted, str(ROOT))
        self.assertEqual(caught.exception.code, "calibration_input_drift")

    def tree(self, record):
        """A minimal tree the registry check accepts, with one calibration record."""
        tree = self.tmp / ("tree-" + hashlib.sha256(
            json.dumps(record).encode("utf-8")).hexdigest()[:8])
        (tree / "core" / "tests").mkdir(parents=True)
        (tree / "docs" / "controls" / "registry").mkdir(parents=True)
        (tree / "docs" / "controls" / "exempt").mkdir(parents=True)
        (tree / "tool.py").write_text(
            'CONTROLS = ("ctl-x-one",)\n\n\ndef main():\n    return 0\n\n\n'
            'if __name__ == "__main__":\n    raise SystemExit(main())\n',
            encoding="utf-8", newline="")
        (tree / "core" / "tests" / "test_stub.py").write_text(
            "import unittest\n\n\nclass Stub(unittest.TestCase):\n"
            "    def test_ok(self):\n        pass\n", encoding="utf-8", newline="")
        entry = {"id": "ctl-x-one", "requirement": "CTL-1", "owner_step": "S4",
                 "module": "tool.py", "state": "live",
                 "entry_point": ["python", "{repo}/tool.py"],
                 "seed": {"files": {"data.json": "BAD"},
                          "args": ["{tree}/data.json"], "expect_exit": 1,
                          "expect_code": "refused"},
                 "twin": {"files": {"data.json": "GOOD"},
                          "args": ["{tree}/data.json"], "expect_exit": 0},
                 "acceptance_test": "core/tests/test_stub.py::Stub::test_ok"}
        (tree / "docs" / "controls" / "registry" / "tool.json").write_text(
            json.dumps({"schema": "bvh.controls.registry/1", "module": "tool.py",
                        "controls": [entry]}, indent=2), encoding="utf-8",
            newline="")
        (tree / "docs" / "controls" / "retired.json").write_text(
            json.dumps({"schema": "bvh.controls.retired/1", "controls": []}),
            encoding="utf-8", newline="")
        # S4-O27 (L-2): the record is measured over the shipped corpus and the
        # module the checker runs, so the tree carries both
        shutil.copytree(str(ROOT / "docs" / "controls" / "calibration-corpus"),
                        str(tree / "docs" / "controls" / "calibration-corpus"))
        shutil.copyfile(str(CORE / "scan_engine.py"),
                        str(tree / "core" / "scan_engine.py"))
        (tree / "docs" / "controls" / "calibration.json").write_text(
            json.dumps(record, indent=2) + "\n", encoding="utf-8", newline="")
        return tree

    def record(self, local):
        """The shipped blocking record, its one rejected sample's `local` set.

        S4-O27 (L-2): a record is measured over the shipped corpus, so the
        fixture cannot invent a gate; it takes the shipped blocking record and
        moves the column the early check reads.
        """
        records = gate_calibration.load(str(RECORD), base_dir=str(ROOT))
        body = json.loads(json.dumps([one for one in records if one["blocking"]][0]))
        for sample in body["samples"]:
            if sample["platform"] == "rejected":
                sample["local"] = local
                break
        return [body]

    def test_the_registry_check_refuses_an_empty_record(self):
        report = control_registry.check(root=str(self.tree([])), local=True)
        self.assertFalse(report["ok"])
        self.assertEqual(report["code"], "records_none")

    def test_the_registry_check_refuses_an_uncalibrated_record(self):
        report = control_registry.check(root=str(self.tree(self.record("accepted"))),
                                        local=True)
        self.assertFalse(report["ok"])
        self.assertEqual(report["code"], "calibration_missed_rejection")

    def test_the_registry_check_passes_a_calibrated_record(self):
        report = control_registry.check(root=str(self.tree(self.record("rejected"))),
                                        local=True)
        self.assertTrue(report["ok"], report["problems"])
        self.assertEqual(report["code"], None)


if __name__ == "__main__":
    unittest.main()
