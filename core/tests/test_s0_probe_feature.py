#!/usr/bin/env python3
"""S0 probe (throwaway): a passing test added on a branch that targets main."""
import unittest


class Probe(unittest.TestCase):
    def test_feature_branch_adds_a_passing_test(self):
        self.assertTrue("probe".startswith("pro"))
