#!/usr/bin/env python3
"""The `data_policy` pair (STO-6, STO-7) through the shipped `outbound_scan`.

The S1a stub refused every write because no engine existed. S1b wires one:
a policy naming the engine is scanned, a policy that fails closed blocks a hit,
a policy that permits it passes the clean twin, and a config naming a scan that
is not wired is refused. Synthetic keys are assembled at run time.
"""
import importlib.util
import json
import unittest
import uuid
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
OUTBOUND = ROOT / "core" / "outbound_scan.py"
ENGINE = ROOT / "core" / "scan_engine.py"


def load(path, name):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def synthetic():
    return "".join(["s", "k", "-", "live", "-"]) + uuid.uuid4().hex + uuid.uuid4().hex[:8]


def fail_closed(**over):
    policy = {"scan": "secret-engine/v1", "fail_closed": True}
    policy.update(over)
    return policy


class PolicyPairTest(unittest.TestCase):
    """5.1 SoT I14/Q3: blocked where it fails closed, passed where it permits."""

    def setUp(self):
        self.mod = load(OUTBOUND, "_outbound_policy_under_test")
        self.engine = load(ENGINE, "_scan_engine_policy_under_test")
        self.key = synthetic()

    def test_fail_closed_policy_blocks(self):
        verdict = self.mod.scan("write", "https://host.invalid/comment",
                                body=f"leak {self.key}", policy=fail_closed())
        self.assertIs(verdict.allowed, False)
        self.assertIn("secret_hit", verdict.reason)
        with self.assertRaises(self.mod.OutboundRefused):
            self.mod.require_allowed("write", "https://host.invalid/comment",
                                     body=f"leak {self.key}", policy=fail_closed())

    def test_permitting_policy_passes_the_clean_twin(self):
        verdict = self.mod.scan("write", "https://host.invalid/comment",
                                body=f"leak {self.key}",
                                policy=fail_closed(fail_closed=False))
        self.assertIs(verdict.allowed, True)
        self.assertIn("permits", verdict.reason)
        self.assertNotIn(self.key, verdict.reason)

    def test_a_clean_body_passes_under_the_fail_closed_policy(self):
        verdict = self.mod.scan("write", "https://host.invalid/comment",
                                body="nothing to see", policy=fail_closed())
        self.assertIs(verdict.allowed, True)

    def test_the_default_scanner_still_refuses_without_a_policy(self):
        verdict = self.mod.scan("write", "https://host.invalid/comment",
                                body="nothing to see")
        self.assertIs(verdict.allowed, False)
        self.assertTrue(verdict.reason.startswith(self.mod.SCANNER_UNWIRED))


class ValidationTest(unittest.TestCase):
    """A config naming an unwired scan or carrying a bad value is refused."""

    def setUp(self):
        self.mod = load(OUTBOUND, "_outbound_validation_under_test")

    def test_an_unwired_scan_is_refused(self):
        verdict = self.mod.scan("write", "x", body="clean",
                                policy={"scan": "allow-everything", "fail_closed": True})
        self.assertIs(verdict.allowed, False)
        self.assertTrue(verdict.reason.startswith(self.mod.SCANNER_UNWIRED),
                        verdict.reason)

    def test_a_missing_scan_is_refused(self):
        verdict = self.mod.scan("write", "x", body="clean", policy={"fail_closed": True})
        self.assertIs(verdict.allowed, False)
        self.assertIn("scan_missing", verdict.reason)

    def test_a_missing_fail_closed_is_refused(self):
        verdict = self.mod.scan("write", "x", body="clean",
                                policy={"scan": "secret-engine/v1"})
        self.assertIs(verdict.allowed, False)
        self.assertIn("fail_closed_missing", verdict.reason)

    def test_an_unknown_key_is_refused(self):
        verdict = self.mod.scan("write", "x", body="clean",
                                policy=fail_closed(publish_everywhere=True))
        self.assertIs(verdict.allowed, False)
        self.assertIn("unknown_key", verdict.reason)

    def test_an_invalid_policy_never_allows_a_write(self):
        for policy in (None, {}, [], "scan", {"scan": 3, "fail_closed": True}):
            with self.subTest(policy=policy):
                verdict = self.mod.scan("write", "x", body="clean", policy=policy)
                self.assertIs(verdict.allowed, False)

    def test_scanner_for_raises_the_config_refusal(self):
        with self.assertRaises(self.mod.ConfigRefused):
            self.mod.scanner_for({"scan": "nope", "fail_closed": True})

    def test_scanner_for_returns_the_engine(self):
        scanner = self.mod.scanner_for(fail_closed())
        self.assertEqual(getattr(scanner, "name", ""), "secret-engine/v1")


class FailureTest(unittest.TestCase):
    """An engine or config fault refuses under a permitting policy too (CTL-2)."""

    def setUp(self):
        self.mod = load(OUTBOUND, "_outbound_failure_under_test")

    def test_an_engine_error_refuses_under_a_permitting_policy(self):
        def boom(*_a, **_k):
            raise RuntimeError("engine exploded")

        verdict = self.mod.scan("write", "x", body=f"leak {synthetic()}",
                                policy=fail_closed(fail_closed=False), scanner=boom)
        self.assertIs(verdict.allowed, False)
        self.assertTrue(verdict.reason.startswith(self.mod.SCANNER_ERROR))

    def test_a_partial_file_scan_refuses_whatever_the_policy_says(self):
        engine = load(ENGINE, "_scan_engine_partial_under_test")
        scanner = engine.Engine(fail_closed(fail_closed=False))

        class Partial:
            def scan(self, op, target, body=None, policy=None):
                return engine.Verdict(False, "scan_incomplete: 1 of 2 files unread")

        verdict = self.mod.scan("write", "x", body="clean", scanner=Partial())
        self.assertIs(verdict.allowed, False)

    def test_the_verdict_reason_never_repeats_the_body(self):
        verdict = self.mod.scan("write", "x", body="leak " + synthetic(),
                                policy=fail_closed())
        self.assertNotIn("sk-", json.dumps(verdict.reason))


if __name__ == "__main__":
    unittest.main()
