#!/usr/bin/env python3
"""S0 probe (throwaway): a passing test that only adds coverage.

Seeded by lane s1/S0 to show that a pull request which only adds a test
passes the pinned check and the ordinary CI without editing the baseline.
"""
import unittest


class Probe(unittest.TestCase):
    def test_added_test_passes(self):
        self.assertEqual(sorted([3, 1, 2]), [1, 2, 3])
