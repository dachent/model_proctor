#!/usr/bin/env python3
"""CFG-2's names, read from the platform double through both real hosts (WIRE-D-n4).

`core/settings_preflight.py` asks a branch, by its kind, for names, and refuses
the dispatch on the first one that is absent, unknown or without effect:

| Name | GitHub's documented source | Bitbucket's documented source |
|---|---|---|
| `pr_only` | a `pull_request` ruleset rule | `require_approvals_to_merge` |
| `no_direct_push` | that rule with no bypass but the owner | a `push` restriction listing who may push |
| `owner_only_merge` | the rule's `bypass_actors` are the owner only | the `push` restriction names exactly one user and no group |
| `required_checks` | `required_status_checks` (classic or a rule) | `require_passing_builds_to_merge` with a count |
| `governor_approval` | the required checks name `governor-bar` | `require_default_reviewer_approvals_to_merge` |
| `no_force_push` | a `non_fast_forward` rule | a `force` restriction |
| `no_deletion` | a `deletion` rule | a `delete` restriction |

What is honestly `unknown`: a rules answer that did not come (GitHub), or a
restrictions read that did not answer (Bitbucket) — the host says so instead of
`absent`, and the preflight refuses it by name.

Proof: a rightly configured repository passes on **both** hosts, and taking one
rule away at a time refuses with that name.
"""
import sys
import unittest
from pathlib import Path

_HERE = Path(__file__).resolve().parent
_PKG = _HERE.parent
_REPO = _PKG.parents[1]
for _path in (_REPO / "core", _PKG, _PKG / "bar", _HERE):
    if str(_path) not in sys.path:
        sys.path.insert(0, str(_path))

import hosts  # noqa: E402
import platform_double as platform  # noqa: E402
import settings_preflight  # noqa: E402

NAMES = platform.SETTING_NAMES
MANDATORY = ("no_direct_push", "owner_only_merge", "pr_only",
             "required_checks", "no_force_push", "no_deletion",
             "governor_approval")


def read(host, kind, ref):
    try:
        return settings_preflight.Read(kind=kind, ref=ref,
                                       settings=tuple(host.read_settings(ref)),
                                       tries=1)
    except Exception as exc:                       # noqa: BLE001 - one read
        return settings_preflight.Read(kind=kind, ref=ref, tries=1,
                                       error=getattr(exc, "code", "unknown"),
                                       detail=str(exc))


def judge(host):
    return settings_preflight.judge([read(host, "main", "main"),
                                     read(host, "integration",
                                          platform.BASE_BRANCH)])


def configured(present=None):
    state = platform.platform(present)
    return state


class RightlyConfigured(unittest.TestCase):

    def test_a_rightly_configured_repository_passes_on_github(self):
        state = configured()
        host = hosts.GitHubHost(platform.github(state), state.repo,
                                principal=platform.APP, owner="owner")
        verdict = judge(host)
        self.assertTrue(verdict.ok, [one.setting for one in verdict.refused])

    def test_a_rightly_configured_repository_passes_on_bitbucket(self):
        state = configured()
        host = hosts.BitbucketHost(platform.bitbucket(state), state.repo,
                                  principal=platform.APP, owner="owner")
        verdict = judge(host)
        self.assertTrue(verdict.ok, [one.setting for one in verdict.refused])


class EachRuleTakenAway(unittest.TestCase):

    def build(self, family, state):
        if family == "GitHub":
            return hosts.GitHubHost(platform.github(state), state.repo,
                                    principal=platform.APP, owner="owner")
        return hosts.BitbucketHost(platform.bitbucket(state), state.repo,
                                   principal=platform.APP, owner="owner")

    def test_each_name_taken_away_refuses_by_that_name(self):
        for name in MANDATORY:
            with self.subTest(name=name):
                drop = {name}
                if name == "required_checks":
                    # the governor's check is a required check too: the one rule
                    # carries both, so both names go and both are named
                    drop = {"required_checks", "governor_approval"}
                present = {platform.BASE_BRANCH: set(NAMES) - drop,
                           "main": set(NAMES) - drop,
                           platform.PATTERN: set()}
                state = configured(present)
                for family in ("GitHub", "Bitbucket"):
                    if family == "Bitbucket" and name == "pr_only":
                        # pr_only follows no_direct_push there: drop the push
                        # restriction, and both names are the red case
                        state.present[platform.BASE_BRANCH] -= {"no_direct_push"}
                        state.present["main"] -= {"no_direct_push"}
                    if family == "Bitbucket" and name == "governor_approval":
                        # the reviewers are another account: present-elsewhere
                        state.default_reviewers = [{"account_id": "another"}]
                    verdict = judge(self.build(family, state))
                    self.assertFalse(verdict.ok, "%s let %r pass" % (family,
                                                                     name))
                    refused = sorted(one.setting for one in verdict.refused)
                    self.assertIn(name, refused,
                                  "%s: %r was not named; refused %s"
                                  % (family, name, refused))

    def test_a_bypass_list_the_caller_cannot_see_is_unknown(self):
        """GitHub states `bypass_actors` only to a caller allowed to see them."""
        state = configured()
        state.bypass_visible = False
        verdict = judge(self.build("GitHub", state))
        by_name = {one.setting: one for one in verdict.refused}
        for name in ("no_direct_push", "owner_only_merge"):
            self.assertIn(name, by_name, sorted(by_name))
            self.assertEqual(by_name[name].reason, "unknown")

    def test_a_weaker_second_rule_does_not_spoil_a_sufficient_one(self):
        """Rules add up: one sufficient rule is enough, in either order."""
        for order in ("weak-first", "weak-last"):
            with self.subTest(order=order):
                state = configured()
                strong = {"type": "pull_request", "ruleset_id": 991,
                          "source": "repo", "parameters": {}}
                weak = {"type": "pull_request", "ruleset_id": 992,
                        "source": "repo", "parameters": {}}
                state.rulesets = {991: {"id": 991, "bypass_actors": []},
                                  992: {"id": 992, "bypass_actors": [
                                      {"actor_type": "Team", "actor_id": 9}]}}
                state.rules_for = lambda ref, _s=(strong, weak), _o=order: (
                    [_s[0], _s[1]] if _o == "weak-last" else [_s[1], _s[0]])
                host = self.build("GitHub", state)
                settings = {one.name: one for one in
                            host.read_settings(platform.BASE_BRANCH)}
                self.assertEqual(settings["no_direct_push"].state, "present",
                                 settings["no_direct_push"])

    def test_bitbucket_names_the_other_pushers_by_count(self):
        state = configured()
        state.present[platform.BASE_BRANCH] = set(NAMES) - {"no_direct_push"}
        state.present["main"] = set(NAMES) - {"no_direct_push"}
        host = self.build("Bitbucket", state)
        settings = {one.name: one for one in
                    host.read_settings(platform.BASE_BRANCH)}
        self.assertEqual(settings["no_direct_push"].state, "absent")
        self.assertEqual(settings["pr_only"].state, "absent")
        self.assertIn("2", str(settings["no_direct_push"].value or ""),
                      settings["no_direct_push"].value)

    def test_bitbucket_another_single_merger_is_not_the_owner(self):
        state = configured()
        state.present[platform.BASE_BRANCH] = set(NAMES) - {"owner_only_merge"}
        state.present["main"] = set(NAMES) - {"owner_only_merge"}
        state.owner = "someone-else"
        host = self.build("Bitbucket", state)
        settings = {one.name: one for one in
                    host.read_settings(platform.BASE_BRANCH)}
        self.assertEqual(settings["owner_only_merge"].state, "absent")

    def test_bitbucket_governor_approval_follows_the_default_reviewers(self):
        for reviewers, expected in (([{"account_id": platform.APP}], "present"),
                                    ([{"account_id": "another"}], "absent"),
                                    (None, "unknown")):
            with self.subTest(reviewers=reviewers):
                state = configured()
                state.default_reviewers = reviewers
                host = hosts.BitbucketHost(platform.bitbucket(state), state.repo,
                                           principal=platform.APP, owner="owner")
                settings = {one.name: one for one in
                            host.read_settings(platform.BASE_BRANCH)}
                self.assertEqual(settings["governor_approval"].state, expected)


if __name__ == "__main__":
    unittest.main()
