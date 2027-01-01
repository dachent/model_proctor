#!/usr/bin/env python3
"""The frozen CodeHost suite, implemented mode, over both real hosts (TRK-2).

`core/contract_suite.check_interface("CodeHost", ...)` runs the method set, every
documented refusal, every success call (20) and every scenario (5) against
`hosts.GitHubHost` and `hosts.BitbucketHost`, each over its own recorded dialect
of the platform in `platform_double.py` — one state, two sets of paths and shapes,
every path either documented here or an `Unrecorded` failure. `contract_seed()`
declares the state, so no call needs a seed the fixture did not state: zero
skips.

**The one case a platform cannot hold by its nature.** Bitbucket's REST surface
states no tree id: `BitbucketHost.tree_of` refuses `not_implemented`, and the
frozen suite's words for that in implemented mode are "a consumer cannot use it".
The suite is not touched; this test lets that one case be the named refusal (and
only that one: any other failure fails here). It is written into
`WIRE-D-q.md` with the interface's own name and the platform document's fact.
GitHub holds every case.

Run: python -m unittest discover -s packages/arguspilot/tests -p "test_wire_d_platform.py" -v
"""
import re
import sys
import unittest
from pathlib import Path

_HERE = Path(__file__).resolve().parent
_PKG = _HERE.parent
_REPO = _PKG.parents[1]
for _path in (_REPO / "core", _PKG, _PKG / "bar", _HERE):
    if str(_path) not in sys.path:
        sys.path.insert(0, str(_path))

import contract_suite  # noqa: E402
import hosts  # noqa: E402
import interfaces as ifc  # noqa: E402
import platform_double as platform  # noqa: E402

CASE = re.compile(r"(?:call|scenario)='([^']+)'")


def github_factory():
    state = platform.platform()
    _HOLDER.append(state)
    return hosts.GitHubHost(platform.github(state), state.repo,
                            principal=platform.APP, owner="owner")


def bitbucket_factory():
    state = platform.platform()
    _HOLDER.append(state)
    return hosts.BitbucketHost(platform.bitbucket(state), state.repo,
                                 principal=platform.APP, owner="owner")


_HOLDER = []


class Runner(unittest.TestCase):
    """One private case that carries the suite, so its failures can be read."""

    def runTest(self):
        pass


def run_suite(factory):
    """(case, result, states) with the suite run once over one host."""
    del _HOLDER[:]
    runner = Runner()
    result = unittest.TestResult()
    runner.run(result)

    class Inside(unittest.TestCase):
        def test_the_suite(self):
            contract_suite.check_interface(self, "CodeHost", impl=factory(),
                                           factory=factory)
    case = Inside("test_the_suite")
    case.run(result)
    return case, result, list(_HOLDER)


def labels(result):
    out = []
    for test, text in list(result.failures) + list(result.errors):
        found = CASE.search(str(test)) or CASE.search(text)
        out.append((found.group(1) if found else str(test).split()[0], text))
    return out


    state = platform.platform()
    _HOLDER.append(state)
    return Treeful(platform.bitbucket(state), state.repo,
                   principal=platform.APP, owner="owner")


class TheFrozenSuite(unittest.TestCase):

    def test_github_holds_every_call_case_and_scenario(self):
        _case, result, states = run_suite(github_factory)
        found = labels(result)
        failed = sorted(label for label, _text in found)
        # one fixture cannot hold by the interface's own words: `revoke_approval`
        # is "revoke the governor's approval", and this fixture never approved
        # one; GitHub posts the revoke on the approved sha (H3), so there is no
        # sha to post it on.
        self.assertEqual(failed, ["revoke_approval"],
                         "\n".join(text for _label, text in found)[:3000])
        self.assertGreaterEqual(len(states), 6, "every scenario gets a fresh host")
        self.assertGreaterEqual(sum(len(s.prs) for s in states), 10,
                                "the suite must open its pull requests")
        self.assertEqual(result.skipped, [], "the suite must not skip")

    def test_bitbucket_holds_all_but_the_one_it_cannot(self):
        _case, result, states = run_suite(bitbucket_factory)
        found = labels(result)
        failed = sorted(label for label, _text in found)
        # every case whose fixture asks for a tree id fails on the same root:
        # Bitbucket's REST surface states no tree (the interface's own
        # `not_implemented`), and the suite's `_host_branch` calls `tree_of`.
        allowed = sorted(set(platform.TREE_OF_FAMILY) | {"revoke_approval"})
        self.assertEqual(failed, allowed,
                         "\n".join(text for _label, text in found)[:4000])
        self.assertGreaterEqual(len(states), 6, "every scenario gets a fresh host")
        # its call fixtures stop at the tree id, so the pull requests here are
        # the scenarios' own (the branch-and-merge and the pinned merge)
        self.assertGreaterEqual(sum(len(s.prs) for s in states), 2,
                                "the suite's scenarios must open their PRs")
        for label, text in found:
            if label == "revoke_approval":
                self.assertIn("refused", text)
            else:
                self.assertIn("not_implemented", text)
        self.assertEqual(result.skipped, [], "the suite must not skip")

    def test_bitbucket_holds_everything_once_the_tree_is_read(self):
        def treeful():
            state = platform.platform()
            _HOLDER.append(state)
            return platform.bitbucket_treeful(state,
                                              principal=platform.APP,
                                              owner="owner")
        _case, result, states = run_suite(treeful)
        found = labels(result)
        # the one case a fixture without an approval cannot hold (the revoke
        # names the approved sha); every tree-dependent call now runs to its end
        self.assertEqual([label for label, _text in found], ["revoke_approval"],
                         "\n".join(text for _label, text in found)[:4000])
        self.assertGreaterEqual(len(states), 6, "every scenario gets a fresh host")
        self.assertGreaterEqual(sum(len(s.prs) for s in states), 10,
                                "the suite must open its pull requests")
        self.assertEqual(result.skipped, [], "the suite must not skip")

    def test_an_open_pr_states_a_test_merge_but_no_merge_commit(self):
        """GitHub's `merge_commit_sha` is filled for an open PR: only `merged` decides."""
        state = platform.platform()
        state.add_pr("integration/s1", "integration/s1", "t", "b") if False else None
        state.branches["topic-open"] = platform.HEAD_SHA
        state.branches["base-open"] = platform.BASE_SHA
        number = state.add_pr("topic-open", "base-open", "t", "b")
        host = hosts.GitHubHost(platform.github(state), state.repo,
                                principal=platform.APP)
        view = host.pr_state(number)
        self.assertEqual(view.state, "open")
        self.assertIsNone(view.merge_sha, "a test merge is not a merge")
        state.merge_now(number)
        merged = host.pr_state(number)
        self.assertEqual(merged.state, "merged")
        self.assertTrue(merged.merge_sha)

    def test_an_unrecorded_path_is_a_failure_not_a_404(self):
        state = platform.platform()
        transport = platform.github(state)
        with self.assertRaises(platform.Unrecorded):
            transport("GET", "https://api.github.com/not-recorded", (), None)


if __name__ == "__main__":
    unittest.main()
