#!/usr/bin/env python3
"""S-E2Eb: the smoke command's own tests — the bundle, the legs, the census, the facts.

`smoke_run run` proves the unit; these tests prove that the *bundle* and its
verdict cannot lie: `verify` reads the module's closed leg list (never the
bundle's word for it), every leg's own `ok`/`exit`/`ran`/`skipped`/expected
failures and its artifact, and refuses a partial bundle, a doubled leg and one
with no artifact. The census covers every write method the gate names on both
hosts; `check_mission` reads every state against its facts row; `leg_counts`
reads only unittest's own last lines; the out folder must be empty and an
untracked file makes the tree dirty.

Only the census leg runs here (seconds); the mission legs are the command's own
job in CI.

Run: python -m unittest discover -s packages/arguspilot/tests -p "test_smoke_run.py" -v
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
_PKG = _HERE.parent
_REPO = _PKG.parents[1]
for _path in (_HERE, _PKG, _REPO / "core"):
    if str(_path) not in sys.path:
        sys.path.insert(0, str(_path))

import mission_runner  # noqa: E402
import outbound_gate  # noqa: E402
import smoke_run  # noqa: E402


def fixture_reading(kind, name):
    """What a real leg of this kind records, as its own leg function writes it."""
    if kind == "mission":
        return {"host": name.split("-", 1)[1],
                "states": {one: True for one in mission_runner.STATES},
                "red": []}
    if kind == "fault":
        fault = name[len("fault-"):]
        code = dict((one[0], one[2]) for one in smoke_run.FAULTS)[fault]
        return {"fault": fault,
                "state": dict((one[0], one[1])
                              for one in smoke_run.FAULTS)[fault],
                "expected": code, "got": code, "red": True}
    return {"file": "a_test.py", "what": "a leg", "ran": 3, "skipped": 0,
            "expected_failures": 0, "tail": ["OK"]}


class Case(unittest.TestCase):
    """One real bundle from the census leg, judged against its own small list."""

    @classmethod
    def setUpClass(cls):
        cls.tmp = Path(tempfile.mkdtemp(prefix="smoke-bundle-"))
        cls.out = cls.tmp / "bundle"
        cls.data = smoke_run.run(cls.out, only=["outbound-scan"],
                                 expect=["outbound-scan"])

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def copy(self):
        target = Path(tempfile.mkdtemp(prefix="smoke-copy-", dir=self.tmp)) / "b"
        shutil.copytree(self.out, target)
        self.addCleanup(shutil.rmtree, target.parent, True)
        return target

    def rewrite(self, copy, **changes):
        """A fixture bundle: edit its manifest and re-hash it."""
        manifest = copy / smoke_run.MANIFEST
        body = json.loads(manifest.read_text(encoding="utf-8"))
        body.update(changes)
        manifest.write_text(json.dumps(body, indent=1, sort_keys=True) + "\n",
                            encoding="utf-8", newline="\n")
        (copy / smoke_run.MANIFEST_DIGEST).write_text(
            "%s  %s\n" % (smoke_run.digest_of(manifest), smoke_run.MANIFEST),
            encoding="utf-8", newline="\n")
        return copy

    def clean(self):
        """The real bundle as a fixture: its tree says clean and its list is the
        module's closed one, and every leg states the facts its kind must have
        measured and names its own report among the artifacts, as `run` writes
        them -- so every check runs and none of them fires."""
        copy = self.copy()
        closed = smoke_run.expected_legs()
        body = json.loads((copy / smoke_run.MANIFEST).read_text(encoding="utf-8"))
        real = {one["id"]: one for one in body["legs"]}
        legs = []
        for name in closed:
            kind = smoke_run.leg_kind(name)
            if kind == "census":
                # the census reading holds a policy mappingproxy: the fixture
                # bundle is JSON, so it goes through one
                entry = json.loads(json.dumps(real["outbound-scan"],
                                              default=str))
                entry["report"] = "legs/outbound-scan/census.json"
                legs.append(entry)
                continue
            report = Path("legs") / name / "report.json"
            path = copy / report
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(json.dumps({"leg": name}) + "\n", encoding="utf-8")
            legs.append({"id": name, "kind": kind, "ok": True, "exit": 0,
                         "code": None, "seconds": 0.1,
                         "report": report.as_posix(),
                         "reading": fixture_reading(kind, name)})
        return self.rewrite(copy, tree="clean", ok=True, problems=[],
                            expected=closed, legs=legs,
                            artifacts=smoke_run.collect(copy))


class Bundle(Case):
    def test_the_manifest_lists_every_artifact_with_its_digest(self):
        listed = {one["path"]: one for one in self.data["artifacts"]}
        self.assertTrue(listed, "the bundle lists no artifact")
        for rel, one in listed.items():
            path = self.out / rel
            self.assertTrue(path.is_file(), rel)
            self.assertEqual(one["sha256"], smoke_run.digest_of(path), rel)
            self.assertEqual(one["bytes"], path.stat().st_size, rel)
        self.assertEqual(self.data["head"], smoke_run.head_of())
        self.assertEqual(self.data["expected"], ["outbound-scan"])

    def test_the_census_covers_every_gated_method_on_both_hosts(self):
        legs = {one["id"]: one for one in self.data["legs"]}
        self.assertTrue(legs["outbound-scan"]["ok"], legs["outbound-scan"])
        reading = legs["outbound-scan"]["reading"]
        methods = {"%s.%s" % (interface, method)
                   for interface, names in outbound_gate.WRITES.items()
                   for method in names}
        self.assertEqual(set(reading["methods"]), methods)
        for one in methods:
            interface, method = one.split(".")
            for host in smoke_run.EXPECTED_HOSTS:
                seen = [entry for entry in reading["entries"]
                        if entry["host"] == host and entry["interface"] == interface
                        and entry["method"] == method]
                self.assertEqual(len(seen), 1, (host, one))
                self.assertTrue(seen[0]["ok"], seen[0])
                self.assertTrue(seen[0]["named"] or seen[0]["refused"], seen[0])
        named = [one for one in reading["entries"] if one["named"]]
        self.assertTrue(named, "a census with no named method hides a gap")
        for one in named:
            self.assertTrue(one["named"].strip(), one)

    def test_every_clean_text_is_unique_to_its_leg(self):
        entry = [one for one in self.data["legs"]
                 if one["id"] == "outbound-scan"][0]
        cleans = [one["clean"] for one in entry["reading"]["entries"]
                  if not one["named"]]
        self.assertEqual(len(cleans), len(set(cleans)),
                         "a clean body is shared by two legs")
        for one in entry["reading"]["entries"]:
            if one["named"]:
                continue
            self.assertTrue(one["clean"].startswith(
                "%s/%s/%s" % (one["host"], one["interface"], one["method"])),
                one["clean"])

    def test_the_bundle_names_what_was_not_shown_live(self):
        clauses = " ".join(one["clause"] for one in self.data["not_shown_live"])
        for wanted in ("owner merge and Done on landed content",
                       "config-only onboarding of a real target",
                       "skill invocation in a real child home",
                       "live kill and resume"):
            self.assertIn(wanted, clauses)


class Refusals(Case):
    def test_a_good_bundle_passes(self):
        answer = smoke_run.verify(self.clean())
        self.assertTrue(answer["ok"], answer["findings"])

    def test_a_partial_bundle_never_verifies(self):
        # the real one-leg bundle, with its own (small) list replaced by the
        # module's closed list: seven legs are named as missing
        copy = self.rewrite(self.copy(), tree="clean",
                            expected=smoke_run.expected_legs())
        answer = smoke_run.verify(copy)
        self.assertFalse(answer["ok"])
        self.assertTrue(any(one == "legs_missing: mission-github"
                            for one in answer["findings"]), answer["findings"])

    def test_a_red_leg_is_named(self):
        copy = self.clean()
        body = json.loads((copy / smoke_run.MANIFEST).read_text(encoding="utf-8"))
        body["legs"][0]["ok"] = False
        body["legs"][0]["exit"] = 1
        body["legs"][0]["code"] = "mission_red"
        self.rewrite(copy, legs=body["legs"], ok=True)
        answer = smoke_run.verify(copy)
        self.assertFalse(answer["ok"])
        self.assertIn("leg_not_ok: %s" % body["legs"][0]["id"],
                      " ".join(answer["findings"]))
        self.assertIn("leg_exit: %s answered 1" % body["legs"][0]["id"],
                      " ".join(answer["findings"]))

    def test_a_leg_that_ran_nothing_or_skipped_is_named(self):
        copy = self.clean()
        body = json.loads((copy / smoke_run.MANIFEST).read_text(encoding="utf-8"))
        for one in body["legs"]:
            if one["kind"] == "test":
                one["reading"] = {"ran": 0, "skipped": 5, "expected_failures": 1}
                break
        self.rewrite(copy, legs=body["legs"])
        answer = smoke_run.verify(copy)
        self.assertFalse(answer["ok"])
        joined = " ".join(answer["findings"])
        self.assertIn("leg_ran:", joined)
        self.assertIn("leg_skipped:", joined)
        self.assertIn("leg_expected_failures:", joined)

    def test_a_doubled_leg_is_named(self):
        copy = self.clean()
        body = json.loads((copy / smoke_run.MANIFEST).read_text(encoding="utf-8"))
        self.rewrite(copy, legs=body["legs"] + [body["legs"][0]])
        answer = smoke_run.verify(copy)
        self.assertFalse(answer["ok"])
        self.assertTrue(any(one.startswith("legs_duplicated")
                            for one in answer["findings"]), answer["findings"])

    def test_a_bundle_with_no_artifact_is_named(self):
        answer = smoke_run.verify(self.rewrite(self.copy(), artifacts=[]))
        self.assertFalse(answer["ok"])
        self.assertTrue(any(one.startswith("artifacts_missing")
                            for one in answer["findings"]), answer["findings"])

    def test_an_empty_sidecar_is_named(self):
        copy = self.copy()
        (copy / smoke_run.MANIFEST_DIGEST).write_text("", encoding="utf-8")
        answer = smoke_run.verify(copy)
        self.assertFalse(answer["ok"])
        self.assertTrue(any(one.startswith("manifest_digest_empty")
                            for one in answer["findings"]), answer["findings"])

    def test_a_bundle_whose_own_list_differs_is_named(self):
        copy = self.clean()
        answer = smoke_run.verify(self.rewrite(
            copy, expected=["mission-github", "outbound-scan"]))
        self.assertFalse(answer["ok"])
        self.assertTrue(any(one.startswith("expected_differs")
                            for one in answer["findings"]), answer["findings"])

    def test_a_changed_byte_is_red(self):
        copy = self.copy()
        target = copy / self.data["artifacts"][0]["path"]
        target.write_bytes(target.read_bytes() + b"x")
        answer = smoke_run.verify(copy)
        self.assertFalse(answer["ok"])
        self.assertTrue(any(one.startswith("artifact_changed")
                            for one in answer["findings"]), answer["findings"])

    def test_a_missing_file_is_red(self):
        copy = self.copy()
        (copy / self.data["artifacts"][0]["path"]).unlink()
        answer = smoke_run.verify(copy)
        self.assertFalse(answer["ok"])
        self.assertTrue(any(one.startswith("artifact_missing")
                            for one in answer["findings"]), answer["findings"])

    def test_another_head_is_red(self):
        answer = smoke_run.verify(self.out, head="0" * 40)
        self.assertFalse(answer["ok"])
        self.assertTrue(any(one.startswith("other_head")
                            for one in answer["findings"]), answer["findings"])

    def test_a_changed_manifest_is_red(self):
        copy = self.copy()
        manifest = copy / smoke_run.MANIFEST
        body = json.loads(manifest.read_text(encoding="utf-8"))
        body["head"] = "1" * 40
        manifest.write_text(json.dumps(body, indent=1, sort_keys=True) + "\n",
                            encoding="utf-8", newline="\n")
        answer = smoke_run.verify(copy, head="0" * 40)
        self.assertFalse(answer["ok"])
        self.assertTrue(any(one.startswith("manifest_changed")
                            for one in answer["findings"]), answer["findings"])

    def test_a_red_run_is_refused_by_name(self):
        copy = self.rewrite(self.copy(), ok=False,
                            problems=["leg red: outbound-scan"])
        answer = smoke_run.verify(copy)
        self.assertFalse(answer["ok"])
        self.assertTrue(any(one.startswith("bundle_red")
                            for one in answer["findings"]), answer["findings"])

    def test_a_dirty_tree_is_refused_by_name(self):
        copy = self.rewrite(self.copy(), tree="dirty")
        answer = smoke_run.verify(copy)
        self.assertFalse(answer["ok"])
        self.assertTrue(any(one.startswith("tree_dirty")
                            for one in answer["findings"]), answer["findings"])


class LegRules(Case):
    def test_a_one_host_run_still_expects_both(self):
        data = smoke_run.run(self.tmp / "one-host", hosts_=("github",),
                             only=["outbound-scan"])
        self.assertIn("mission-github", data["expected"])
        self.assertIn("mission-bitbucket", data["expected"])
        self.assertFalse(data["ok"])

    def test_a_partial_run_is_red_naming_the_missing_legs(self):
        data = smoke_run.run(self.tmp / "partial", only=["outbound-scan"])
        self.assertFalse(data["ok"], "a partial run answered green")
        self.assertIn("mission-github", " ".join(data["problems"]))

    def test_a_file_that_runs_no_test_is_red(self):
        answer = smoke_run.leg_test(self.tmp / "empty-leg",
                                    "test_no_such_file.py", "a moved file")
        self.assertFalse(answer["ok"])
        self.assertEqual(answer["code"], "no_tests_ran")

    def test_leg_counts_reads_only_unittests_own_last_lines(self):
        text = ("Ran 99 tests in 0.001s\nOK\n--- stderr ---\n"
                "----------------------------------------------------------------\n"
                "Ran 0 tests in 0.000s\n\nOK\n")
        self.assertEqual(smoke_run.leg_counts(text.split("--- stderr ---")[0]),
                         (99, 0, 0))
        self.assertEqual(smoke_run.leg_counts("Ran 0 tests in 0.000s\n\nOK\n"),
                         (0, 0, 0))

    def test_an_expected_failure_is_not_a_pass(self):
        self.assertEqual(smoke_run.leg_counts("Ran 1 test in 0.001s\n\n"
                                              "OK (expected failures=1)\n"),
                         (1, 0, 1))
        self.assertEqual(smoke_run.leg_verdict(0, 1, 0, 1)[0],
                         "tests_expected_failure")
        self.assertEqual(smoke_run.leg_verdict(0, 3, 1, 0)[0], "tests_skipped")
        self.assertEqual(smoke_run.leg_verdict(1, 3, 0, 0)[0], "test_leg_red")
        self.assertEqual(smoke_run.leg_verdict(0, 0, 0, 0)[0], "no_tests_ran")
        self.assertEqual(smoke_run.leg_verdict(0, 2, 0, 0)[0], None)


class MissionFacts(Case):
    def test_every_mission_state_has_a_facts_row(self):
        self.assertEqual(sorted(smoke_run.MISSION_FACTS),
                         sorted(smoke_run.mission_runner.STATES))

    def test_a_stub_reading_is_red_for_every_state(self):
        states = [{"id": name, "expect": "", "ok": True, "code": None,
                   "owed_by": None, "red": False,
                   "reading": {"stub": True}}
                  for name in smoke_run.mission_runner.STATES]
        check = smoke_run.check_mission({"states": states, "ok": True, "red": []})
        self.assertFalse(check["ok"])
        for name in smoke_run.mission_runner.STATES:
            self.assertTrue(any(one.startswith(name + ":")
                                for one in check["problems"]), name)

    def test_a_state_with_no_row_or_no_reading_is_named(self):
        states = [{"id": "onboard", "ok": True, "reading": {}},
                  {"id": "a-state-nobody-wrote", "ok": True,
                   "reading": {"x": 1}}]
        check = smoke_run.check_mission({"states": states, "ok": True})
        joined = " ".join(check["problems"])
        self.assertIn("no reading recorded for onboard", joined)
        self.assertIn("states_unknown: a-state-nobody-wrote", joined)


class OutFolder(Case):
    def test_a_non_empty_out_folder_is_refused(self):
        out = self.tmp / "not-empty"
        out.mkdir()
        (out / "stale.txt").write_text("an older run\n", encoding="utf-8")
        with self.assertRaises(SystemExit) as ctx:
            smoke_run.run(out, only=["outbound-scan"], expect=["outbound-scan"])
        self.assertIn("not empty", str(ctx.exception))

    def test_an_untracked_file_makes_the_tree_dirty(self):
        # a plain path: the 8.3 TEMP git is handed by the suite makes `git init`
        # fail on Windows, and the point here is the status read
        repo = Path(tempfile.mkdtemp(prefix="tree-", dir=str(_REPO.parent)))
        self.addCleanup(shutil.rmtree, repo, True)
        env = dict(os.environ, GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@t",
                   GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t@t")
        subprocess.run(["git", "init", "-q", "."], check=True,
                       capture_output=True, env=env, cwd=str(repo))
        (repo / "a.txt").write_text("one\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(repo), "add", "a.txt"], check=True,
                       capture_output=True, env=env)
        subprocess.run(["git", "-C", str(repo), "commit", "-qm", "one"],
                       check=True, capture_output=True, env=env)
        self.assertEqual(smoke_run.tree_state(repo), "clean")
        (repo / "planted_module.py").write_text("x = 1\n", encoding="utf-8")
        self.assertEqual(smoke_run.tree_state(repo), "dirty")


if __name__ == "__main__":
    unittest.main()
