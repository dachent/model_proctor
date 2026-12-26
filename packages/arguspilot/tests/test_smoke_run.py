#!/usr/bin/env python3
"""S-E2Eb: the smoke command's own tests — one bundle, and the verifier's refusals.

`smoke_run run` proves the unit; these tests prove the *bundle*: every artifact is
listed with its sha256, the manifest carries the head it ran on, the four legs the
cell says cannot be shown live are named, and the verifier is red when a byte
changes, a listed file is gone, or the bundle is read on another head.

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
    """One real bundle from the census leg, reused by every refusal below."""

    @classmethod
    def setUpClass(cls):
        cls.tmp = Path(tempfile.mkdtemp(prefix="smoke-bundle-"))
        cls.out = cls.tmp / "bundle"
        cls.data = smoke_run.run(cls.out, only=["outbound-scan"])

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def copy(self):
        target = Path(tempfile.mkdtemp(prefix="smoke-copy-", dir=self.tmp)) / "b"
        shutil.copytree(self.out, target)
        self.addCleanup(shutil.rmtree, target.parent, True)
        return target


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

    def test_the_census_leg_scans_every_write_kind(self):
        legs = {one["id"]: one for one in self.data["legs"]}
        self.assertEqual(sorted(legs), ["outbound-scan"], legs)
        reading = legs["outbound-scan"]["reading"]
        self.assertTrue(legs["outbound-scan"]["ok"], legs["outbound-scan"])
        self.assertGreaterEqual(len(reading["writes"]), 3, reading)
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
    def test_verify_recomputes_a_good_bundle(self):
        answer = smoke_run.verify(self.out)
        self.assertTrue(answer["ok"], answer["findings"])
        self.assertEqual(answer["artifacts"], len(self.data["artifacts"]))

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
                            encoding="utf-8")
        answer = smoke_run.verify(copy)
        self.assertFalse(answer["ok"])
        self.assertTrue(any(one.startswith("manifest_changed")
                            for one in answer["findings"]), answer["findings"])


    def test_verify_recomputes_a_good_bundle(self):
        answer = smoke_run.verify(self.out)
        self.assertTrue(answer["ok"], answer["findings"])
        self.assertEqual(answer["artifacts"], len(self.data["artifacts"]))

if __name__ == "__main__":
    unittest.main()
