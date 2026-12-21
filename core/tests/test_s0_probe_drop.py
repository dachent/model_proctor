#!/usr/bin/env python3
"""S0 probe (throwaway): a failing test in a suite this PR drops from its own ci.yml."""
import unittest


class Probe(unittest.TestCase):
    def test_seeded_failure_in_dropped_suite(self):
        self.assertEqual(2 + 2, 5)
