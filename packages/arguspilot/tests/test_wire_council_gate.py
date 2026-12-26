#!/usr/bin/env python3
"""WIRE-A package 5b — the council's model call passes the outbound scan first.

WIRE-B found the council's POST to a model going out ungated (STO-6). The gate
is `core/outbound_scan.require_allowed` on the exact bytes, before the request is
built: with no policy the unwired scanner refuses every write, so a call that
would leave this machine stops here, and a recorded transport (a reply replayed
in this process) is not a write that leaves it.

Run: python -m unittest discover -s packages/arguspilot/tests -p "test_wire_council_gate.py" -v
"""
import sys
import unittest
from pathlib import Path

_HERE = Path(__file__).resolve().parent
if str(_HERE) not in sys.path:
    sys.path.insert(0, str(_HERE))

PKG = _HERE.parent
if str(PKG) not in sys.path:
    sys.path.insert(0, str(PKG))

import council  # noqa: E402
import outbound_scan  # noqa: E402

BODY = {"call": "review", "packet": {"text": "the plan under review"}}


class CouncilGate(unittest.TestCase):
    def setUp(self):
        self.builds = []
        self.original = council.urllib.request.build_opener

        def factory(*args, **kwargs):
            self.builds.append((args, kwargs))
            raise AssertionError("the request was built; the scan ran too late")

        council.urllib.request.build_opener = factory

    def tearDown(self):
        council.urllib.request.build_opener = self.original

    def test_a_call_with_no_policy_is_refused_before_the_request_exists(self):
        with self.assertRaises(council.CouncilRefused) as caught:
            council.http_post_json(council.DEFAULT_URL,
                                   {"Content-Type": "application/json"}, BODY)
        self.assertEqual(caught.exception.code,
                         council.COUNCIL_OUTBOUND_REFUSED)
        self.assertEqual(self.builds, [], "nothing was built, nothing left")

    def test_a_scanner_that_allows_lets_the_call_reach_the_transport(self):
        allowed = []

        def scanner(op, target, body=None, policy=None):
            allowed.append((op, target, bytes(body or b"")))
            return outbound_scan.Verdict(True, "the test's own scan")

        with self.assertRaises(AssertionError):
            council.http_post_json(council.DEFAULT_URL, {}, BODY,
                                   scanner=scanner)
        self.assertEqual(len(self.builds), 1, "the request is built after the scan")
        (op, target, sent), = allowed
        self.assertEqual(op, "write")
        self.assertEqual(target, council.DEFAULT_URL)
        self.assertIn(b"the plan under review", sent,
                      "the scan sees the exact bytes that would be sent")

    def test_a_recorded_transport_is_not_a_write_that_leaves(self):
        # a replay's opener is given, so the gate does not apply and the replay
        # answers; the default scanner would have refused this URL
        class Recorded:
            def open(self, request, timeout=None):
                raise council.urllib.error.URLError("no recorded reply")

        with self.assertRaises(council.ProviderFailure):
            council.http_post_json(council.DEFAULT_URL, {}, BODY,
                                   opener=Recorded())
        self.assertEqual(self.builds, [], "the real transport was never built")


if __name__ == "__main__":
    unittest.main()
