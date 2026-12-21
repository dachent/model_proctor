#!/usr/bin/env python3
"""S0 probe (throwaway): a test that fails, so required CI is red."""
import unittest


class Probe(unittest.TestCase):
    def test_seeded_failure(self):
        self.assertEqual(1 + 1, 3)
