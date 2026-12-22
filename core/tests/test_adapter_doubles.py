#!/usr/bin/env python3
"""The contract suite against the strict adapter doubles (B2).

The CodeHost and TrackerAdapter success calls may not lean on preloaded data.
`adapter_doubles.StrictCodeHost` starts with one base branch, one blob and one
run (declared through `contract_seed()`), real 40-character SHAs, and refuses a
SHA it does not know; `StrictTracker` starts with one ticket. If the suite's
calls assume anything else, these tests fail — and they must pass with **no
skipped call**, because the doubles declare everything the suite may assume.

Run: python -m unittest discover -s core/tests -v
"""
import os
import sys
import unittest

_HERE = os.path.dirname(os.path.abspath(__file__))
if _HERE not in sys.path:
    sys.path.insert(0, _HERE)
if os.path.dirname(_HERE) not in sys.path:
    sys.path.insert(0, os.path.dirname(_HERE))

import adapter_doubles  # noqa: E402
import contract_suite  # noqa: E402


class _Inner(unittest.TestCase):
    def runTest(self):
        pass


def run(interface, impl):
    """The suite's result, as a plain (failures, skips, messages) triple."""
    case = _Inner()
    result = unittest.TestResult()
    case.run(result)
    return result


class StrictAdaptersPassTheSuite(unittest.TestCase):
    def check(self, interface, impl):
        test = _Inner()

        class One(unittest.TestCase):
            def runTest(self):
                contract_suite.check_interface(self, interface, impl,
                                               expect="implemented")

        result = unittest.TestResult()
        One("runTest").run(result)
        problems = result.failures + result.errors
        self.assertEqual(problems, [],
                         f"{interface}: {problems[:1]}")
        self.assertEqual(result.skipped, [],
                         f"{interface}: a call was skipped: "
                         f"{[reason for _test, reason in result.skipped]}")

    def test_the_strict_code_host_passes_with_no_skipped_call(self):
        self.check("CodeHost", adapter_doubles.StrictCodeHost())

    def test_the_strict_tracker_passes_with_no_skipped_call(self):
        self.check("TrackerAdapter", adapter_doubles.StrictTracker())

    def test_a_host_that_does_not_pin_the_head_fails(self):
        class Loose(adapter_doubles.StrictCodeHost):
            def approve(self, number, expected_head, intent_key):
                self.pr_state(number)
                return __import__("interfaces").Delivery("written",
                                                         key=intent_key)

        with self.assertRaises(AssertionError):
            contract_suite.check_interface(_Inner(), "CodeHost", Loose(),
                                           expect="implemented")

    def test_a_host_that_refuses_unknown_shas_is_the_one_the_suite_uses(self):
        host = adapter_doubles.StrictCodeHost()
        with self.assertRaises(Exception):
            host.tree_of("0" * 40)


if __name__ == "__main__":
    unittest.main()
