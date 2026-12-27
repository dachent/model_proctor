#!/usr/bin/env python3
"""S-E2Eb: the smoke command's own tests — one bundle, and the verifier's refusals.

`smoke_run run` proves the unit; these tests prove the *bundle*: every artifact is
listed with its sha256 and size, the manifest carries the head it ran on and the
leg list it must hold, the legs not shown live are named, and the verifier is red
when a byte changes, a listed file is gone, the bundle is read on another head,
the run itself answered red, the tree was dirty, or a leg of the list is missing.
The leg rules are tested where they live: a partial run names the legs it skipped,
a file that ran nothing is red (Python 3.10 answers exit 0 for `Ran 0 tests`), a
skipped test is red, and an absent mission reading is a problem by name.

Only the census leg runs here (seconds); the mission legs are the command's own
job in CI.

Run: python -m unittest discover -s packages/arguspilot/tests -p "test_smoke_run.py" -v
"""
import json
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

_HERE = Path(__file__).resolve().parent
if str(_HERE) not in sys.path:
    sys.path.insert(0, str(_HERE))

import smoke_run  # noqa: E402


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
        """A fixture bundle: edit its manifest and re-hash it (its own digest)."""
        manifest = copy / smoke_run.MANIFEST
        body = json.loads(manifest.read_text(encoding="utf-8"))
        body.update(changes)
        manifest.write_text(json.dumps(body, indent=1, sort_keys=True) + "\n",
                            encoding="utf-8", newline="\n")
        (copy / smoke_run.MANIFEST_DIGEST).write_text(
            "%s  %s\n" % (smoke_run.digest_of(manifest), smoke_run.MANIFEST),
            encoding="utf-8", newline="\n")
        return copy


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

    def test_the_census_covers_the_ledgers_own_kind_table(self):
        legs = {one["id"]: one for one in self.data["legs"]}
        self.assertEqual(sorted(legs), ["outbound-scan"], legs)
        self.assertTrue(legs["outbound-scan"]["ok"], legs["outbound-scan"])
        reading = legs["outbound-scan"]["reading"]
        self.assertEqual(sorted(reading["tried"]),
                         sorted(smoke_run.CENSUS_TRIED))
        accounted = set(reading["tried"]) | {one["kind"]
                                             for one in reading["named"]}
        self.assertEqual(accounted, set(reading["ledger_kinds"]),
                         "a ledger kind is neither tried nor named")
        for one in reading["writes"]:
            self.assertTrue(one["ok"], one)
            self.assertEqual(one["refused"]["code"], "policy_refused", one)
            self.assertIn("secret_hit", one["refused"]["reason"], one)
            self.assertFalse(one["secret_landed"], one)
            self.assertTrue(one["clean_landed"], one)

    def test_the_bundle_names_what_was_not_shown_live(self):
        clauses = " ".join(one["clause"] for one in self.data["not_shown_live"])
        for wanted in ("owner merge and Done on landed content",
                       "config-only onboarding of a real target",
                       "skill invocation in a real child home",
                       "live kill and resume"):
            self.assertIn(wanted, clauses)
        for one in self.data["not_shown_live"]:
            self.assertTrue(one["why"] and one["deferred_to"], one)


class Refusals(Case):
    def test_a_good_bundle_passes(self):
        """The positive side, on a fixture whose tree says clean: every check
        runs (digests, sizes, head, leg list, the run's own `ok`) and none fires."""
        copy = self.rewrite(self.copy(), tree="clean")
        answer = smoke_run.verify(copy)
        self.assertTrue(answer["ok"], answer["findings"])
        self.assertEqual(answer["artifacts"], len(self.data["artifacts"]))
        self.assertEqual(answer["findings"], [])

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

    def test_a_missing_leg_is_refused_by_name(self):
        copy = self.rewrite(self.copy(), expected=["mission-github"])
        answer = smoke_run.verify(copy)
        self.assertFalse(answer["ok"])
        self.assertTrue(any(one == "legs_missing: mission-github"
                            for one in answer["findings"]), answer["findings"])
        self.assertTrue(any(one == "legs_unexpected: outbound-scan"
                            for one in answer["findings"]), answer["findings"])

    def test_a_bundle_without_an_expected_list_is_refused(self):
        copy = self.rewrite(self.copy(), expected=None)
        answer = smoke_run.verify(copy)
        self.assertFalse(answer["ok"])
        self.assertTrue(any(one.startswith("expected_missing")
                            for one in answer["findings"]), answer["findings"])


class LegRules(Case):
    def test_a_one_host_run_still_expects_both(self):
        out = self.tmp / "one-host"
        data = smoke_run.run(out, hosts_=("github",), only=["outbound-scan"])
        self.assertIn("mission-github", data["expected"])
        self.assertIn("mission-bitbucket", data["expected"])
        self.assertFalse(data["ok"])
        self.assertIn("mission-bitbucket", " ".join(data["problems"]))

    def test_a_partial_run_is_red_naming_the_missing_legs(self):
        out = self.tmp / "partial"
        data = smoke_run.run(out, only=["outbound-scan"])
        self.assertFalse(data["ok"], "a partial run answered green")
        self.assertIn("mission-github", " ".join(data["problems"]))
        answer = smoke_run.verify(out)
        self.assertFalse(answer["ok"])
        self.assertTrue(any(one == "legs_missing: mission-github"
                            for one in answer["findings"]), answer["findings"])
        self.assertTrue(any(one.startswith("bundle_red")
                            for one in answer["findings"]), answer["findings"])

    def test_a_file_that_runs_no_test_is_red(self):
        answer = smoke_run.leg_test(self.tmp / "empty-leg",
                                    "test_no_such_file.py", "a moved file")
        self.assertFalse(answer["ok"])
        self.assertEqual(answer["code"], "no_tests_ran")
        self.assertEqual(answer["reading"]["ran"], 0)

    def test_a_skipped_test_is_red(self):
        self.assertEqual(smoke_run.leg_counts("Ran 3 tests in 0.1s\n\n"
                                              "OK (skipped=1)\n"), (3, 1))
        self.assertEqual(smoke_run.leg_verdict(0, 3, 1)[0], "tests_skipped")
        self.assertEqual(smoke_run.leg_verdict(1, 3, 0)[0], "test_leg_red")
        self.assertEqual(smoke_run.leg_verdict(0, 0, 0)[0], "no_tests_ran")
        self.assertEqual(smoke_run.leg_verdict(0, 2, 0)[0], None)

    def test_an_absent_mission_reading_is_named(self):
        states = [{"id": name, "expect": "", "ok": True, "code": None,
                   "owed_by": None, "red": False, "reading": {}}
                  for name in smoke_run.mission_runner.STATES]
        report = {"states": states, "ok": True, "red": []}
        check = smoke_run.check_mission(report)
        self.assertFalse(check["ok"])
        for name in ("blocked-dispatch", "kill-page", "page-settle",
                     "plan-publish", "bar-repair"):
            self.assertIn("no reading recorded for %s" % name,
                          check["problems"])


if __name__ == "__main__":
    unittest.main()
