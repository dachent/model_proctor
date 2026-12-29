#!/usr/bin/env python3
"""check_sprint_manifest: the sprint's A/B pre-registration, judged by the tree (W2).

The sprint manifest names the base, the two arms' outputs and every generator
script by digest. `evals/ab/s2/manifest.json` is sprint 2's, and these tests hold
both the shipped document and the checker: a digest that moved, an output the
tree manifest does not name, a base this repository does not hold, and the wrong
shapes around all three.

Run: python -m unittest discover -s scripts/tests -v
"""

import hashlib
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "scripts" / "check_sprint_manifest.py"
GIT = ["-c", "user.email=agent@example.invalid", "-c", "user.name=agent"]
PY = sys.executable

OUTPUTS = ["replay/r1.json", "replay/r3.json", "replay/r4.json", "replay/r12.json"]
GENERATOR = "# a generator, one line\ngen = 1\n"
DIGEST = hashlib.sha256(GENERATOR.encode("utf-8")).hexdigest()


def git(repo, *args):
    return subprocess.run(["git", "-C", str(repo)] + GIT + list(args),
                          capture_output=True, text=True, timeout=180)


def tree(folder, documents):
    """Write {path: text} under `folder` and return it."""
    root = Path(folder)
    for name, text in documents.items():
        target = root / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(text.encode("utf-8"))
    return root


def manifest(base="a" * 40, outputs=None, generators=None, sprint="s2"):
    return json.dumps({"schema": "bvh.ab.sprint/1", "sprint": sprint,
                       "base": base, "manifest": "docs/ab/manifest.json",
                       "outputs": list(OUTPUTS if outputs is None else outputs),
                       "generators": list(generators if generators is not None else
                                          [{"path": "gen/one.py", "sha256": DIGEST}]),
                       "note": "a fixture"})


def tree_manifest(outputs=None):
    return json.dumps({"schema": "bvh.ab.manifest/1", "suites": ["core/tests"],
                       "workflows": ["CI"], "test_steps": {"CI": "Suite matrix"},
                       "commands": ["python -m unittest discover -s core/tests"],
                       "outputs": list(OUTPUTS if outputs is None else outputs)})


class Run(unittest.TestCase):
    def setUp(self):
        self._folder = tempfile.TemporaryDirectory(prefix="sprint-manifest-")
        self.addCleanup(self._folder.cleanup)
        self.root = Path(self._folder.name)

    def called(self, folder, *extra):
        path = Path(folder) / "evals" / "ab" / "s2" / "manifest.json"
        done = subprocess.run([PY, "-B", str(SCRIPT), "check", "--manifest", str(path),
                               "--repo", str(folder)] + list(extra),
                              capture_output=True, text=True, timeout=180)
        answer = json.loads(done.stdout or "{}")
        return done.returncode, answer

    def good(self, **changed):
        documents = {"docs/ab/manifest.json": tree_manifest(),
                     "gen/one.py": GENERATOR,
                     "evals/ab/s2/manifest.json": manifest(**changed)}
        documents.update(changed.pop("files", {}) if "files" in changed else {})
        return tree(self.root, documents)

    def test_a_document_the_tree_agrees_with_passes(self):
        code, answer = self.called(self.good())
        self.assertEqual(code, 0, answer)
        self.assertTrue(answer["ok"], answer)
        self.assertIn("gen/one.py bound by digest %s" % DIGEST[:12], answer["named"])
        self.assertTrue(any("written by hand" in one for one in answer["named"]),
                        "the half no tree answers is not named: %s" % answer["named"])

    def test_a_generator_that_changed_is_refused_by_name(self):
        folder = tree(self.root, {"docs/ab/manifest.json": tree_manifest(),
                                  "gen/one.py": GENERATOR,
                                  "evals/ab/s2/manifest.json": manifest(
                                      generators=[{"path": "gen/one.py",
                                                   "sha256": "0" * 64}])})
        code, answer = self.called(folder)
        self.assertEqual(code, 1, answer)
        self.assertEqual(answer["refused"], "sprint_manifest_generator", answer)
        self.assertIn("gen/one.py", answer["detail"])

    def test_a_generator_the_tree_does_not_hold_is_refused(self):
        folder = tree(self.root, {"docs/ab/manifest.json": tree_manifest(),
                                  "evals/ab/s2/manifest.json": manifest()})
        code, answer = self.called(folder)
        self.assertEqual(code, 1, answer)
        self.assertEqual(answer["refused"], "sprint_manifest_generator", answer)

    def test_an_output_the_tree_manifest_does_not_name_is_refused(self):
        folder = tree(self.root, {
            "docs/ab/manifest.json": tree_manifest(outputs=OUTPUTS[:3]),
            "gen/one.py": GENERATOR,
            "evals/ab/s2/manifest.json": manifest()})
        code, answer = self.called(folder)
        self.assertEqual(code, 1, answer)
        self.assertEqual(answer["refused"], "sprint_manifest_outputs", answer)

    def test_an_absent_document_is_one_typed_refusal(self):
        code, answer = self.called(self.root)
        self.assertEqual(code, 1, answer)
        self.assertEqual(answer["refused"], "sprint_manifest_missing", answer)

    def test_the_wrong_shapes_are_one_typed_refusal_each(self):
        for text, why in (("[]", "a list"), ("{", "not JSON"),
                          (manifest(base="abc"), "a base that is not a commit"),
                          (manifest(sprint="s1"), "another sprint's folder"),
                          (manifest(outputs=["/abs/r1.json"]), "an absolute path"),
                          (manifest(generators=[]), "no generator")):
            with self.subTest(why=why):
                folder = tree(self.root / why.replace(" ", "-"),
                              {"docs/ab/manifest.json": tree_manifest(),
                               "gen/one.py": GENERATOR,
                               "evals/ab/s2/manifest.json": text})
                code, answer = self.called(folder)
                self.assertEqual(code, 1, (why, answer))
                self.assertEqual(answer["refused"], "sprint_manifest_invalid",
                                 (why, answer))


class Base(Run):
    """The base is a commit of this repository and an ancestor of the head."""

    def repo(self):
        folder = self.good()
        git(folder, "init", "-q")
        git(folder, "add", "-A")
        git(folder, "commit", "-qm", "the sprint's base")
        return folder, git(folder, "rev-parse", "HEAD").stdout.strip()

    def redo(self, folder, text):
        target = Path(folder) / "evals" / "ab" / "s2" / "manifest.json"
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(text.encode("utf-8"))
        git(folder, "add", "-A")
        git(folder, "commit", "-qm", "the sprint's manifest")

    def test_a_base_that_is_an_ancestor_passes(self):
        folder, base = self.repo()
        self.redo(folder, manifest(base=base))
        code, answer = self.called(folder, "--head", "HEAD")
        self.assertEqual(code, 0, answer)

    def test_a_base_this_repository_does_not_hold_is_refused(self):
        folder, _base = self.repo()
        code, answer = self.called(folder, "--head", "HEAD")
        self.assertEqual(code, 1, answer)
        self.assertEqual(answer["refused"], "sprint_manifest_base", answer)

    def test_a_base_the_head_does_not_contain_is_refused(self):
        folder, base = self.repo()
        git(folder, "checkout", "-q", "--orphan", "elsewhere")
        git(folder, "rm", "-rfq", ".")
        tree(folder, {"docs/ab/manifest.json": tree_manifest(),
                      "gen/one.py": GENERATOR,
                      "evals/ab/s2/manifest.json": manifest(base=base)})
        git(folder, "add", "-A")
        git(folder, "commit", "-qm", "another root with no shared history")
        code, answer = self.called(folder, "--head", "HEAD")
        self.assertEqual(code, 1, answer)
        self.assertEqual(answer["refused"], "sprint_manifest_base", answer)


class Record(unittest.TestCase):
    """Q1: a missing record is accepted only while no finished B run is there."""

    def setUp(self):
        self._folder = tempfile.TemporaryDirectory(prefix="sprint-record-")
        self.addCleanup(self._folder.cleanup)
        self.root = Path(self._folder.name)

    def called(self, folder, head=None):
        argv = [PY, "-B", str(SCRIPT), "record", "--folder", str(folder)]
        if head:
            argv += ["--head", head]
        done = subprocess.run(argv, capture_output=True, text=True, timeout=180)
        return done.returncode, json.loads(done.stdout or "{}")

    def run_report(self, folder, sha, status="complete", name="candidate.json"):
        target = Path(folder) / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(json.dumps({"run_id": "1", "attempt": 1, "sha": sha,
                                      "tree_sha": sha, "manifest_sha256": "b" * 64,
                                      "status": status, "tests": {"a.py::A.test": "pass"},
                                      "outputs": "evals/replay/out/"}),
                          encoding="utf-8")
        return target

    def test_no_record_and_no_b_run_is_not_a_refusal(self):
        folder = tree(self.root, {"evals/ab/s2/manifest.json": manifest()})
        code, answer = self.called(folder / "evals" / "ab" / "s2", head="c" * 40)
        self.assertEqual(code, 0, answer)
        self.assertFalse(answer["record"], answer)
        self.assertFalse(answer["finished_b"], answer)

    def test_a_finished_b_without_its_record_is_refused(self):
        folder = tree(self.root, {"evals/ab/s2/manifest.json": manifest()})
        sprint = folder / "evals" / "ab" / "s2"
        self.run_report(sprint, "c" * 40)
        code, answer = self.called(sprint, head="c" * 40)
        self.assertEqual(code, 1, answer)
        self.assertEqual(answer["refused"], "b_run_without_record", answer)
        self.assertTrue(answer["finished_b"], answer)

    def test_a_b_of_another_head_is_not_this_run_s(self):
        folder = tree(self.root, {"evals/ab/s2/manifest.json": manifest()})
        sprint = folder / "evals" / "ab" / "s2"
        self.run_report(sprint, "d" * 40)
        code, answer = self.called(sprint, head="c" * 40)
        self.assertEqual(code, 0, answer)

    def test_a_report_the_spec_names_counts_as_the_b(self):
        folder = tree(self.root, {"evals/ab/s2/manifest.json": manifest()})
        sprint = folder / "evals" / "ab" / "s2"
        report = self.run_report(sprint, "c" * 40, name="reports/b.json")
        (sprint / "spec.json").write_text(json.dumps(
            {"runs": {"candidate": {"report": str(report)}}}), encoding="utf-8")
        code, answer = self.called(sprint, head="c" * 40)
        self.assertEqual(code, 1, answer)
        self.assertEqual(answer["refused"], "b_run_without_record", answer)

    def test_a_record_that_is_there_is_the_record(self):
        folder = tree(self.root, {"evals/ab/s2/manifest.json": manifest(),
                                  "evals/ab/s2/record.json": "{}"})
        sprint = folder / "evals" / "ab" / "s2"
        self.run_report(sprint, "c" * 40)
        code, answer = self.called(sprint, head="c" * 40)
        self.assertEqual(code, 0, answer)
        self.assertTrue(answer["record"], answer)


class Shipped(unittest.TestCase):
    """The one document this repository carries, held against the tree it is in."""

    def test_a_plain_output_beside_the_four_is_a_manifest_output_too(self):
        """Q4: a sprint may name its own output -- a plot, a table -- beside them."""
        sys.path.insert(0, str(ROOT / "core"))
        import replay_suite

        self.assertFalse(replay_suite.is_replay_output("plots/tide.json"))
        for one in OUTPUTS:
            self.assertTrue(replay_suite.is_replay_output(one), one)
        with tempfile.TemporaryDirectory(prefix="sprint-plain-") as folder:
            root = tree(folder, {
                "docs/ab/manifest.json": tree_manifest(outputs=OUTPUTS + ["plots/tide.json"]),
                "gen/one.py": GENERATOR,
                "evals/ab/s2/manifest.json": manifest(
                    outputs=OUTPUTS + ["plots/tide.json"])})
            done = subprocess.run(
                [PY, "-B", str(SCRIPT), "check", "--manifest",
                 str(root / "evals" / "ab" / "s2" / "manifest.json"),
                 "--repo", str(root)], capture_output=True, text=True, timeout=180)
            self.assertEqual(done.returncode, 0, done.stdout[-1500:])
            self.assertTrue(json.loads(done.stdout)["ok"])
    def test_sprint_twos_manifest_is_current_at_its_own_freeze(self):
        """Sprint 2 is frozen: its manifest is checked at the commit it was bound.

        The digests it binds are the blobs at the commit that last wrote it
        (`4714f171`, the merge that re-bound `core/replay_suite.py`), not at this
        tree's HEAD — a later sprint's change to a generator (`packages/
        arguspilot/replay_outputs.py`, O46) must not read as sprint 2's drift.
        CI checks out the full history (`fetch-depth: 0`), so the commit is there.
        """
        frozen = "4714f171"
        done = subprocess.run([PY, "-B", str(SCRIPT), "check", "--manifest",
                               str(ROOT / "evals" / "ab" / "s2" / "manifest.json"),
                               "--repo", str(ROOT), "--head", frozen],
                              capture_output=True, text=True, timeout=300)
        self.assertEqual(done.returncode, 0, done.stdout[-2000:] + done.stderr[-800:])
        answer = json.loads(done.stdout)
        self.assertEqual(answer["sprint"], "s2", answer)
        self.assertEqual(answer["base"],
                         "6776bf6b69658820150f16eb1ea99807b73eb9ef", answer)
        outputs = json.loads((ROOT / "docs" / "ab" / "manifest.json")
                             .read_text(encoding="utf-8"))["outputs"]
        self.assertEqual(len(outputs), 4, outputs)

    def test_sprint_threes_manifest_is_current_at_head(self):
        """The sprint this tree carries: its manifest, judged at HEAD (S3-O53).

        Its base is sprint 2's integration head `ae4c9909` — the last sprint-2
        commit on this line, an ancestor of HEAD; sprint 2's release head
        `3c7fd98c` is not, and the tool refuses a base it cannot see in the
        history it is given.
        """
        done = subprocess.run([PY, "-B", str(SCRIPT), "check", "--manifest",
                               str(ROOT / "evals" / "ab" / "s3" / "manifest.json"),
                               "--repo", str(ROOT), "--head", "HEAD"],
                              capture_output=True, text=True, timeout=300)
        self.assertEqual(done.returncode, 0, done.stdout[-2000:] + done.stderr[-800:])
        answer = json.loads(done.stdout)
        self.assertEqual(answer["sprint"], "s3", answer)
        self.assertEqual(answer["base"],
                         "ae4c9909d78ccb79631e1a70660650cb3cae3c46", answer)
        outputs = json.loads((ROOT / "docs" / "ab" / "manifest.json")
                             .read_text(encoding="utf-8"))["outputs"]
        self.assertEqual(len(outputs), 4, outputs)
        pointer = json.loads((ROOT / "evals" / "ab" / "current.json")
                             .read_text(encoding="utf-8"))
        self.assertEqual(pointer["sprint"], "s3", pointer)


if __name__ == "__main__":
    unittest.main()
