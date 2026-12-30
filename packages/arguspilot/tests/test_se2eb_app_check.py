#!/usr/bin/env python3
"""S-E2Eb, R24: the App's check is the one that counts, on the platform double.

The harness repository's rule binds the required `governor-bar` check to the App
that writes it: a green PR **without** that check cannot be merged, the same
check posted by **another app** does not count, and with it the PR lands. Every
answer here is the platform's own (the recorded double, whose rules the test
seeds) read through the real host class `bar/hosts.py`, never the bar's guess.

Run: python -m unittest discover -s packages/arguspilot/tests -p "test_se2eb_app_check.py" -v
"""
import sys
import unittest
from pathlib import Path

_HERE = Path(__file__).resolve().parent
_PKG = _HERE.parent
_REPO = _PKG.parents[1]
for _path in (_HERE, _PKG, _PKG / "bar", _REPO / "core"):
    if str(_path) not in sys.path:
        sys.path.insert(0, str(_path))

import hosts  # noqa: E402
import interfaces as ifc  # noqa: E402
import platform_double  # noqa: E402

APP = platform_double.APP
OTHER = platform_double.OTHER_APP
REPO = platform_double.REPO
BASE = platform_double.BASE_SHA
HEAD = platform_double.HEAD_SHA
BASE_REF = platform_double.BASE_BRANCH
NUMBER = 7
KEY = "bvh:bar-approve:%d:%s" % (NUMBER, HEAD)


class Case(unittest.TestCase):
    """One opened pull request on a repository whose rule binds the App check."""

    def build(self, bound=True):
        state = platform_double.platform()
        if bound:
            state.required_app = platform_double.APP_ID
        state.branches["step/7"] = HEAD
        number = state.add_pr("step/7", BASE_REF, "a change", "")
        host = hosts.GitHubHost(platform_double.github(state), REPO,
                                principal=APP)
        return state, host, number

    def suites(self, state, host):
        """The ordinary CI check the rule also requires, green from the App."""
        state.posting_app = APP
        host.post_check(HEAD, "suites", "success", "the suites are green",
                        "bvh:check:suites")


class WithoutTheCheck(Case):
    def test_a_green_pr_without_the_apps_check_cannot_be_merged(self):
        state, host, number = self.build()
        self.suites(state, host)
        view = host.pr_state(number)
        self.assertFalse(view.mergeable,
                         "the platform calls a PR mergeable without the"
                         " required App check")
        self.assertEqual(state.required_checks_unsatisfied(number),
                         ["governor-bar"])
        self.assertFalse(state.merges_cleanly(number))
        with self.assertRaises(ifc.InterfaceRefused) as ctx:
            host.merge(number, HEAD, BASE, "merge it", "bvh:merge:1")
        self.assertIn("governor-bar", str(ctx.exception))
        self.assertEqual(state.prs[number]["state"], "open",
                         "a PR the platform refused was merged anyway")


class AnotherApp(Case):
    def test_the_same_check_by_another_app_does_not_count(self):
        state, host, number = self.build()
        self.suites(state, host)
        state.posting_app = OTHER
        host.post_check(HEAD, "governor-bar", "success",
                        "the bar approved %s" % KEY, KEY)
        self.assertEqual(host.check_authors(HEAD)["governor-bar"],
                         "gh-app:%s" % OTHER)
        # the platform's own rule: the bound context counts its app, not a name
        self.assertFalse(host.pr_state(number).mergeable)
        self.assertEqual(state.required_checks_unsatisfied(number),
                         ["governor-bar"])
        self.assertFalse(state.merges_cleanly(number))
        # and the bar's own read-back: a verdict of ours is the App's
        with self.assertRaises(ifc.InterfaceRefused) as ctx:
            host.lookup_by_key(KEY)
        self.assertEqual(getattr(ctx.exception, "code", None),
                         ifc.KEY_LOOKUP_MISSING, str(ctx.exception))


class WithTheCheck(Case):
    def test_with_the_apps_check_the_pr_lands(self):
        state, host, number = self.build()
        self.suites(state, host)
        state.posting_app = APP
        host.post_check(HEAD, "governor-bar", "success",
                        "the bar approved %s" % KEY, KEY)
        self.assertEqual(host.check_authors(HEAD)["governor-bar"],
                         "gh-app:%s" % APP)
        self.assertTrue(host.pr_state(number).mergeable)
        self.assertEqual(state.required_checks_unsatisfied(number), [])
        found = host.lookup_by_key(KEY)
        self.assertEqual(found.kind, "approval")
        self.assertTrue(state.merges_cleanly(number))
        sha = host.merge(number, HEAD, BASE, "merge it", "bvh:merge:2")
        self.assertEqual(sha, HEAD)
        self.assertEqual(state.prs[number]["state"], "merged")

    def test_an_unbound_rule_counts_the_name_alone(self):
        """The twin: a repository whose rule names the context without an app.

        Then another app's green check of that name satisfies the platform (the
        rule is the repository's), and the difference from the bound rule above
        is the rule, not the check.
        """
        state, host, number = self.build(bound=False)
        self.suites(state, host)
        state.posting_app = OTHER
        host.post_check(HEAD, "governor-bar", "success",
                        "the bar approved %s" % KEY, KEY)
        self.assertTrue(host.pr_state(number).mergeable)
        self.assertEqual(state.required_checks_unsatisfied(number), [])


if __name__ == "__main__":
    unittest.main()
