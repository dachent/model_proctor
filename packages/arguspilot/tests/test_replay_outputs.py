"""The producer of the four replay outputs answers through its own code."""
import hashlib
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from _support import PKG, REPO_ROOT, import_package, run_module

import_package()
FIXTURES = Path(__file__).resolve().parent / "fixtures" / "replay"
if str(FIXTURES) not in sys.path:
    sys.path.insert(0, str(FIXTURES))
import _corpus  # noqa: E402
import replay_outputs  # noqa: E402

CORPUS = REPO_ROOT / "packages" / "arguspilot" / "replay_corpus" / "fixtures"
STEPS = {"R1": "S2", "R3": "S6", "R4": "S7a", "R12": "S7a"}
PHRASES = ("Three jobs are going at once", "There is no menu this time",
           "Hour mark: a quick look")


def shipped_reason(family):
    return "no detector for this family: its rule is built by %s" % STEPS[family]


class Outputs(unittest.TestCase):
    def test_the_four_files_are_the_manifest_paths(self):
        with tempfile.TemporaryDirectory(prefix="replay-out-") as scratch:
            documents = replay_outputs.produce(CORPUS, scratch)
            manifest = json.loads(
                (REPO_ROOT / "docs" / "ab" / "manifest.json").read_text(
                    encoding="utf-8"))
            written = sorted(path.relative_to(scratch).as_posix()
                             for path in (Path(scratch) / "replay").glob("*.json"))
            self.assertEqual(written, sorted(manifest["outputs"]))
            self.assertEqual(len(documents), 4)
            for document in documents:
                self.assertEqual(document["schema"], "bvh.replay.output/1")
                self.assertRegex(document["corpus_sha256"], "^[0-9a-f]{64}$")
                self.assertEqual(document["owner_step"], STEPS[document["family"]])
                self.assertEqual(document["verdict"], "not_measured")
                # every family carries its clean twin beside the recording
                self.assertEqual(len(document["cases"]), 2, document["family"])
                self.assertEqual(document["quiet_cases"], 0, document["family"])
                for case in document["cases"]:
                    self.assertEqual(case["status"], "not_measured")
                    self.assertEqual(case["owner_step"], STEPS[document["family"]])
                    self.assertGreater(case["rows"], 5)
                    self.assertRegex(case["sha256"], "^[0-9a-f]{64}$")
                on_disk = json.loads(
                    (Path(scratch) / replay_outputs.OUTPUT_PATHS[
                        document["family"]]).read_text(encoding="utf-8"))
                self.assertEqual(on_disk, document)

    # Red: a verdict that leaned on a sidecar names no file, and a sidecar that is
    # an assumption is read as a record of the day.
    def test_each_output_names_the_sidecars_it_leaned_on(self):
        sidecars = REPO_ROOT / "packages" / "arguspilot" / "replay_corpus" / "sidecars"
        with tempfile.TemporaryDirectory(prefix="replay-out-") as scratch:
            documents = replay_outputs.produce(CORPUS, scratch)
        wanted = {"R1": set(),
                  "R3": {"R3-membership.json", "R3-membership-twin.json"},
                  "R4": {"R4-ready.json", "R4-ready-calm.json"},
                  "R12": {"R12-admissions.json", "R12-admissions-bare.json"}}
        for document in documents:
            family = document["family"]
            named = {one["name"] for one in document["sidecars"]}
            self.assertEqual(named, wanted[family], family)
            for one in document["sidecars"]:
                path = sidecars / one["name"]
                self.assertEqual(
                    one["sha256"],
                    hashlib.sha256(path.read_bytes()).hexdigest(),
                    "%s does not name the file it was read from" % one["name"])
                self.assertIs(one["assumption"], True, one["name"])
                data = json.loads(path.read_text(encoding="utf-8"))
                self.assertTrue(data.get("note"), one["name"])
                self.assertEqual(data["fixture"], one["fixture"], one["name"])

    def test_no_row_text_reaches_an_output_file(self):
        fixture = CORPUS / "R1-note-made.jsonl"
        source = fixture.read_text(encoding="utf-8")
        for phrase in PHRASES:
            self.assertIn(phrase, source)
        with tempfile.TemporaryDirectory(prefix="replay-out-") as scratch:
            replay_outputs.produce(CORPUS, scratch)
            written = "\n".join(path.read_text(encoding="utf-8")
                                for path in Path(scratch).rglob("*.json"))
        for phrase in PHRASES:
            self.assertNotIn(phrase, written)
        self.assertNotIn("text", written.split('"detail"')[0])

    def test_the_corpus_digest_moves_when_a_fixture_moves(self):
        with tempfile.TemporaryDirectory(prefix="replay-out-") as scratch:
            corpus = _corpus.write(Path(scratch) / "corpus",
                                   expectations=_corpus.expectations())
            first = replay_outputs.produce(corpus, Path(scratch) / "a")
            path = corpus / "R1-unit.jsonl"
            path.write_text(path.read_text(encoding="utf-8") + "{}\n",
                            encoding="utf-8")
            second = replay_outputs.produce(corpus, Path(scratch) / "b")
        self.assertNotEqual(first[0]["corpus_sha256"], second[0]["corpus_sha256"])
        self.assertEqual(first[0]["corpus_sha256"], first[1]["corpus_sha256"])


class Families(unittest.TestCase):
    def test_a_family_without_a_detector_is_not_measured_naming_its_step(self):
        with tempfile.TemporaryDirectory(prefix="replay-out-") as scratch:
            corpus = _corpus.write(Path(scratch) / "corpus",
                                   expectations=_corpus.expectations())
            documents = replay_outputs.produce(corpus, Path(scratch) / "out")
        self.assertEqual({document["family"] for document in documents},
                         {"R1", "R3", "R4", "R12"})
        for document in documents:
            family = document["family"]
            self.assertEqual(document["verdict"], "not_measured", family)
            self.assertIn("no detector", document["reason"])
            self.assertEqual(document["owner_step"], STEPS[family])
            self.assertEqual(document["reason"], shipped_reason(family))
            self.assertIn(STEPS[family], document["reason"])
            for case in document["cases"]:
                self.assertEqual(case["status"], "not_measured")
                self.assertIn(STEPS[family], case["detail"])

    # Red: a family whose one case fires is called PASS although the runner's own
    # rule says INCOMPLETE (no clean twin in the selection), and exit 0 hides it.
    def test_a_family_with_one_alarm_case_and_no_twin_is_incomplete_not_a_pass(self):
        with tempfile.TemporaryDirectory(prefix="replay-out-") as scratch:
            corpus = _corpus.write(Path(scratch) / "corpus",
                                   expectations=_corpus.expectations(twins=False),
                                   twins=False)
            documents = replay_outputs.produce(
                corpus, Path(scratch) / "out",
                detectors={"R1": "detectors:fires", "R3": "detectors:fires"},
                detector_dirs=[str(FIXTURES)])
        by_family = {document["family"]: document for document in documents}
        for family in ("R1", "R3"):
            self.assertEqual(by_family[family]["verdict"], "INCOMPLETE", family)
            self.assertEqual(by_family[family]["quiet_cases"], 0, family)
        self.assertEqual(replay_outputs.exit_code(documents), 1)

    def test_a_family_without_an_expectation_is_not_measured_naming_its_step(self):
        with tempfile.TemporaryDirectory(prefix="replay-out-") as scratch:
            corpus = _corpus.write(Path(scratch) / "corpus",
                                   expectations=_corpus.expectations(without=("R3",)))
            documents = replay_outputs.produce(
                corpus, Path(scratch) / "out",
                detectors={"R3": "detectors:fires"}, detector_dirs=[str(FIXTURES)])
        by_family = {document["family"]: document for document in documents}
        document = by_family["R3"]
        # the runner's own word: a case nobody has an expectation for is not a
        # pass, and a family whose cases are all not_measured is INCOMPLETE
        self.assertEqual(document["verdict"], "INCOMPLETE")
        self.assertEqual(document["owner_step"], "S6")
        case = {one["case_id"]: one for one in document["cases"]}["R3-unit"]
        self.assertEqual(case["status"], "not_measured")
        self.assertIn("no expected verdict", case["detail"])
        self.assertEqual(case["owner_step"], "S6")


class Judged(unittest.TestCase):
    def test_a_detector_that_fires_passes_and_one_that_never_fires_fails(self):
        with tempfile.TemporaryDirectory(prefix="replay-out-") as scratch:
            corpus = _corpus.write(Path(scratch) / "corpus",
                                   expectations=_corpus.expectations())
            fired = replay_outputs.produce(
                corpus, Path(scratch) / "fired",
                detectors={"R1": "detectors:fires"}, detector_dirs=[str(FIXTURES)])
            silent = replay_outputs.produce(
                corpus, Path(scratch) / "silent",
                detectors={"R1": "detectors:never"}, detector_dirs=[str(FIXTURES)])
        good = {document["family"]: document for document in fired}["R1"]
        bad = {document["family"]: document for document in silent}["R1"]
        self.assertEqual(good["verdict"], "PASS")
        self.assertEqual(sorted((case["case_id"], case["status"])
                                for case in good["cases"]),
                         [("R1-calm", "pass"), ("R1-unit", "pass")])
        self.assertEqual(good["counts"]["pass"], 2)
        self.assertEqual(good["quiet_cases"], 1)
        self.assertEqual(bad["verdict"], "FAIL")
        case = {one["case_id"]: one for one in bad["cases"]}["R1-unit"]
        self.assertEqual(case["status"], "fail")
        self.assertIn("no verdict fired", case["detail"])


class OneRun(unittest.TestCase):
    # Red: files of an earlier run stay and read as this run's -- a run with
    # --family R1 leaves the old r3.json saying PASS beside it.
    def test_a_second_run_leaves_only_its_own_files(self):
        with tempfile.TemporaryDirectory(prefix="replay-run-") as scratch:
            out = Path(scratch) / "out"
            corpus = _corpus.write(Path(scratch) / "corpus",
                                   expectations=_corpus.expectations())
            replay_outputs.produce(corpus, out,
                                   detectors={"R3": "detectors:fires"},
                                   detector_dirs=[str(FIXTURES)])
            first = json.loads((out / "replay" / "r3.json").read_text(
                encoding="utf-8"))
            self.assertEqual(first["verdict"], "PASS")
            second = replay_outputs.produce(corpus, out, families=["R1"])
            self.assertEqual([path.name for path in (out / "replay").iterdir()],
                             ["r1.json"])
            self.assertEqual(len(second), 1)
            self.assertEqual(sorted(path.name for path in out.iterdir()),
                             ["replay", "run.json"],
                             "a staged folder was left behind")

    def test_a_refused_run_leaves_no_file_of_the_run_before(self):
        with tempfile.TemporaryDirectory(prefix="replay-run-") as scratch:
            out = Path(scratch) / "out"
            corpus = _corpus.write(Path(scratch) / "corpus",
                                   expectations=_corpus.expectations())
            replay_outputs.produce(corpus, out)
            self.assertTrue((out / "replay").is_dir())
            with self.assertRaises(replay_outputs.OutputsRefused) as caught:
                replay_outputs.produce(corpus, out,
                                       detectors={"R1": "no_such_module:fires"},
                                       detector_dirs=[str(FIXTURES)])
            self.assertEqual(caught.exception.code, "detector_missing")
            self.assertFalse((out / "replay").exists(),
                             "a file of the run before survived a refusal")

    # Red: a kill before the folder is put in place leaves .replay-new-<id> for
    # ever, and an older run.json stands with no files beside it.
    def test_a_leftover_staged_folder_and_an_older_run_go_in_the_same_act(self):
        with tempfile.TemporaryDirectory(prefix="replay-run-") as scratch:
            out = Path(scratch) / "out"
            corpus = _corpus.write(Path(scratch) / "corpus",
                                   expectations=_corpus.expectations())
            replay_outputs.produce(corpus, out)
            staged = out / ".replay-new-deadbeefcafe0001"
            staged.mkdir()
            (staged / "r1.json").write_text("{}", encoding="utf-8")
            self.assertTrue((out / "run.json").is_file())
            with self.assertRaises(replay_outputs.OutputsRefused):
                replay_outputs.produce(corpus, out,
                                       detectors={"R1": "no_such_module:fires"},
                                       detector_dirs=[str(FIXTURES)])
            self.assertFalse((out / "replay").exists())
            self.assertFalse((out / "run.json").exists(),
                             "an older run.json stood with no files beside it")
            self.assertFalse(staged.exists(), "a staged folder survived")
            replay_outputs.produce(corpus, out)
            self.assertTrue((out / "run.json").is_file())
            self.assertFalse(staged.exists())

    # Red: a run id (or a time, or a path) inside the file an arm is compared by
    # makes two runs of one tree unable to agree.
    def test_two_runs_on_one_tree_are_byte_equal_and_run_json_names_them(self):
        with tempfile.TemporaryDirectory(prefix="replay-run-") as scratch:
            first = replay_outputs.produce(CORPUS, Path(scratch) / "a")
            second = replay_outputs.produce(CORPUS, Path(scratch) / "b")
            for family in replay_outputs.FAMILIES:
                one = (Path(scratch) / "a" / replay_outputs.OUTPUT_PATHS[family])
                two = (Path(scratch) / "b" / replay_outputs.OUTPUT_PATHS[family])
                self.assertEqual(one.read_bytes(), two.read_bytes(), family)
            run = json.loads((Path(scratch) / "a" / "run.json").read_text(
                encoding="utf-8"))
            other = json.loads((Path(scratch) / "b" / "run.json").read_text(
                encoding="utf-8"))
        self.assertRegex(run["run_id"], "^[0-9a-f]{16}$")
        self.assertNotEqual(run["run_id"], other["run_id"])
        self.assertEqual(sorted(run["outputs"]),
                         sorted(replay_outputs.OUTPUT_PATHS.values()))
        for relative, digest in run["outputs"].items():
            self.assertRegex(digest, "^[0-9a-f]{64}$")
        digests = {document["corpus_sha256"] for document in first + second}
        self.assertEqual(digests.pop(), replay_outputs.corpus_digest(CORPUS))


class Notes(unittest.TestCase):
    # Red: a --detector for a family this run does not judge is ignored without a
    # word, and the family then reads "no detector".
    def test_a_detector_for_another_family_is_refused(self):
        with tempfile.TemporaryDirectory(prefix="replay-note-") as scratch:
            corpus = _corpus.write(Path(scratch) / "corpus",
                                   expectations=_corpus.expectations())
            for family in ("R99", "r3"):
                with self.subTest(family):
                    with self.assertRaises(replay_outputs.OutputsRefused) as caught:
                        replay_outputs.produce(
                            corpus, Path(scratch) / "out",
                            detectors={family: "detectors:fires"},
                            detector_dirs=[str(FIXTURES)])
                    self.assertEqual(caught.exception.code, "detector_unknown")

    # Red: a detector that ends the process takes the run with it -- exit 0 and
    # no files at all.
    def test_a_detector_that_ends_the_run_is_refused_by_code(self):
        with tempfile.TemporaryDirectory(prefix="replay-note-") as scratch:
            corpus = _corpus.write(Path(scratch) / "corpus",
                                   expectations=_corpus.expectations())
            out = Path(scratch) / "out"
            for label, code in (("detectors:ends", "detector_ended"),
                                ("detectors_dying:fires", "detector_failed")):
                with self.subTest(label):
                    with self.assertRaises(replay_outputs.OutputsRefused) as caught:
                        replay_outputs.produce(corpus, out,
                                               detectors={"R4": label},
                                               detector_dirs=[str(FIXTURES)])
                    self.assertEqual(caught.exception.code, code)
                    self.assertFalse((out / "replay").exists(),
                                     "a refused run left a folder")

    # Red: a green job beside a family that failed, because produce exits 0.
    def test_a_file_that_says_fail_makes_the_command_exit_one(self):
        with tempfile.TemporaryDirectory(prefix="replay-note-") as scratch:
            corpus = _corpus.write(Path(scratch) / "corpus",
                                   expectations=_corpus.expectations())
            out = Path(scratch) / "out"
            done = run_module("replay_outputs.py", "produce",
                              "--corpus", str(corpus), "--out", str(out),
                              "--detector", "R1=detectors:never",
                              "--detector-dir", str(FIXTURES))
            self.assertEqual(done.returncode, 1, done.stdout + done.stderr)
            good = run_module("replay_outputs.py", "produce",
                              "--corpus", str(corpus), "--out", str(out),
                              "--detector", "R1=detectors:fires",
                              "--detector-dir", str(FIXTURES))
            self.assertEqual(good.returncode, 0, good.stdout + good.stderr)


class Abort(unittest.TestCase):
    def test_an_aborted_run_leaves_no_partial_file(self):
        """R1 is judged first and passes; R3's detector does not exist, and the
        run refuses without a single file -- a folder holding half the four
        would let a compare read the rest as missing."""
        with tempfile.TemporaryDirectory(prefix="replay-out-") as scratch:
            corpus = _corpus.write(Path(scratch) / "corpus",
                                   expectations=_corpus.expectations())
            out = Path(scratch) / "out"
            with self.assertRaises(replay_outputs.OutputsRefused) as caught:
                replay_outputs.produce(
                    corpus, out,
                    detectors={"R1": "detectors:fires",
                               "R3": "no_such_module_at_all:fires"},
                    detector_dirs=[str(FIXTURES)])
            self.assertEqual(caught.exception.code, "detector_missing")
            self.assertEqual(list(out.rglob("*")), [])

    # An earlier run's place is cleared, not written around.
    def test_a_path_where_the_folder_belongs_is_taken_away_whole(self):
        with tempfile.TemporaryDirectory(prefix="replay-out-") as scratch:
            corpus = _corpus.write(Path(scratch) / "corpus",
                                   expectations=_corpus.expectations())
            blocked = Path(scratch) / "blocked"
            blocked.mkdir()
            (blocked / "replay").write_text("not a folder of mine", encoding="utf-8")
            replay_outputs.produce(corpus, blocked)
            self.assertTrue((blocked / "replay").is_dir())
            self.assertEqual(sorted(path.name for path in
                                    (blocked / "replay").iterdir()),
                             ["r1.json", "r12.json", "r3.json", "r4.json"])


class Refusals(unittest.TestCase):
    def test_every_refusal_names_its_rule(self):
        with tempfile.TemporaryDirectory(prefix="replay-out-") as scratch:
            root = Path(scratch)
            cases = [
                ("corpus_missing", root / "no-such-corpus", {}),
                ("family_unknown", CORPUS, {"families": ["R9"]}),
                ("family_missing", _corpus.write(root / "short",
                                                 expectations=_corpus.expectations(),
                                                 skip=("R12",)), {}),
            ]
            for code, corpus, extra in cases:
                with self.assertRaises(replay_outputs.OutputsRefused) as caught:
                    replay_outputs.produce(corpus, root / ("out-" + code), **extra)
                self.assertEqual(caught.exception.code, code)
            empty = root / "empty"
            empty.mkdir()
            with self.assertRaises(replay_outputs.OutputsRefused) as caught:
                replay_outputs.produce(empty, root / "out-empty")
            self.assertEqual(caught.exception.code, "corpus_empty")

    def test_an_unreadable_expectations_sidecar_is_refused(self):
        with tempfile.TemporaryDirectory(prefix="replay-out-") as scratch:
            root = Path(scratch)
            corpus = _corpus.write(root / "corpus", expectations="{not json")
            with self.assertRaises(replay_outputs.OutputsRefused) as caught:
                replay_outputs.produce(corpus, root / "out",
                                       detectors={"R1": "detectors:fires"},
                                       detector_dirs=[str(FIXTURES)])
            self.assertEqual(caught.exception.code, "expectations_unreadable")
            self.assertFalse((root / "out" / "replay").exists())


class Command(unittest.TestCase):
    # Red: the producer answers only with an injected corpus, an absolute path
    # or a stand-in environment, never as the workflow would call it.
    def test_the_command_runs_as_it_ships(self):
        with tempfile.TemporaryDirectory(prefix="replay-ships-") as scratch:
            done = subprocess.run(
                [sys.executable, "-X", "utf8",
                 str(REPO_ROOT / "packages" / "arguspilot" / "replay_outputs.py"),
                 "produce", "--out", "out"],
                cwd=scratch, capture_output=True, text=True, timeout=600,
                env=dict(os.environ, PYTHONIOENCODING="utf-8"))
            self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
            written = sorted(path.relative_to(Path(scratch) / "out").as_posix()
                             for path in (Path(scratch) / "out" / "replay"
                                          ).glob("*.json"))
            manifest = json.loads(
                (REPO_ROOT / "docs" / "ab" / "manifest.json").read_text(
                    encoding="utf-8"))
            self.assertEqual(written, sorted(manifest["outputs"]))
            self.assertEqual([path.name for path in
                              (Path(scratch) / "out" / "replay").iterdir()
                              if path.name.startswith(".")], [],
                             "a temporary file was left in the outputs folder")

    def test_the_cli_writes_the_folder_and_refuses_with_a_code(self):
        with tempfile.TemporaryDirectory(prefix="replay-out-") as scratch:
            out = Path(scratch) / "out"
            good = run_module("replay_outputs.py", "produce",
                              "--corpus", str(CORPUS), "--out", str(out))
            self.assertEqual(good.returncode, 0, good.stdout + good.stderr)
            printed = json.loads(good.stdout)
            self.assertEqual(sorted(printed), ["R1", "R12", "R3", "R4", "run_id"])
            self.assertRegex(printed["run_id"], "^[0-9a-f]{16}$")
            self.assertTrue((out / "replay" / "r3.json").is_file())
            bad = run_module("replay_outputs.py", "produce",
                             "--corpus", str(Path(scratch) / "nowhere"),
                             "--out", str(Path(scratch) / "other"))
            self.assertEqual(bad.returncode, 2, bad.stdout + bad.stderr)
            self.assertEqual(json.loads(bad.stdout)["code"], "corpus_missing")
            self.assertTrue((out / "run.json").is_file())


class Rows(unittest.TestCase):
    def test_a_row_carrying_a_separator_is_one_row(self):
        """r45 (1): U+2028 inside a fixture's row is no row end."""
        path = Path(tempfile.mkdtemp(prefix="replay-rows-")) / "rows.jsonl"
        path.write_text('{"_meta": {"v": 1}}\n'
                        '{"id": "a\u2028b"}\n',
                        encoding="utf-8", newline="\n")
        self.assertEqual(replay_outputs._rows_of(path), 1)


if __name__ == "__main__":
    unittest.main()
