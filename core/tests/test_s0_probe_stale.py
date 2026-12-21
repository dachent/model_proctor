#!/usr/bin/env python3
"""S0 probe (throwaway): a passing test whose head falls behind integration."""
import unittest


class Probe(unittest.TestCase):
    def test_stale_head_probe(self):
        self.assertEqual([1] * 3, [1, 1, 1])
