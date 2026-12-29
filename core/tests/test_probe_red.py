"""A probe: one test that fails, so the platform must refuse the PR."""
import unittest


class ProbeRed(unittest.TestCase):
    def test_the_probe_is_red(self):
        self.assertEqual(1, 2, "probe: red on purpose")
