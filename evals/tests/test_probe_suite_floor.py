"""A probe: a failing test in the suite the PR drops from its own gate."""
import unittest


class ProbeSuiteFloor(unittest.TestCase):
    def test_only_main_s_floor_runs_this(self):
        self.fail("probe: red on purpose, under main's suite list")
