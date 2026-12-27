#!/usr/bin/env python3
"""core/outbound_scan.py: the fail-closed stub (STO-6 stub leg).

Until S1b wires an engine, every outbound write is refused. The stub must not
be a constant that no wiring can change: an injected scanner is the seam, and a
scanner that errors or answers nothing refuses too.
"""
import importlib.util
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
MODULE = ROOT / "core" / "outbound_scan.py"


def load_scan():
    spec = importlib.util.spec_from_file_location("_outbound_scan_under_test", MODULE)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class StubTest(unittest.TestCase):
    def setUp(self):
        self.mod = load_scan()

    def test_stub_refuses_every_write(self):
        for op in ("write", "append", "delete", "rename", "install"):
            with self.subTest(op=op):
                verdict = self.mod.scan(op, "https://example.invalid/x", body="hi")
                self.assertIs(verdict.allowed, False)
                self.assertTrue(verdict.reason.startswith(self.mod.SCANNER_UNWIRED), verdict.reason)

    def test_permissive_policy_also_refused(self):
        policy = {"scan": "allow", "hosts": ["example.invalid"]}
        verdict = self.mod.scan("write", "https://example.invalid/x", policy=policy)
        self.assertIs(verdict.allowed, False)
        self.assertTrue(verdict.reason.startswith(self.mod.SCANNER_UNWIRED))

    def test_require_allowed_raises(self):
        with self.assertRaises(self.mod.OutboundRefused):
            self.mod.require_allowed("write", "https://example.invalid/x")

    def test_default_scanner_is_unwired(self):
        self.assertTrue(self.mod.default_scanner().unwired)

    def test_scanner_error_refuses(self):
        def boom(*_a, **_k):
            raise RuntimeError("engine exploded")

        verdict = self.mod.scan("write", "https://example.invalid/x", scanner=boom)
        self.assertIs(verdict.allowed, False)
        self.assertTrue(verdict.reason.startswith(self.mod.SCANNER_ERROR), verdict.reason)

    def test_scanner_returning_nothing_refuses(self):
        verdict = self.mod.scan("write", "https://example.invalid/x",
                                scanner=lambda *a, **k: None)
        self.assertIs(verdict.allowed, False)
        self.assertTrue(verdict.reason.startswith(self.mod.SCANNER_UNWIRED), verdict.reason)

    def test_scanner_returning_an_ambiguous_answer_refuses(self):
        class Ambiguous:
            allowed = "yes"
            reason = "maybe"

        verdict = self.mod.scan("write", "https://example.invalid/x",
                                scanner=lambda *a, **k: Ambiguous())
        self.assertIs(verdict.allowed, False)

    def test_injected_scanner_is_the_seam(self):
        """The clean twin: a wired scanner's explicit True is honoured."""
        def wired(op, target, body=None, policy=None):
            return self.mod.Verdict(True, "fixture scanner allowed")

        verdict = self.mod.scan("write", "https://example.invalid/x", scanner=wired)
        self.assertIs(verdict.allowed, True)
        self.mod.require_allowed("write", "https://example.invalid/x", scanner=wired)

    def test_unknown_operation_is_refused(self):
        verdict = self.mod.scan("frobnicate", "https://example.invalid/x")
        self.assertIs(verdict.allowed, False)


if __name__ == "__main__":
    unittest.main()
