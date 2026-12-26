#!/usr/bin/env python3
"""The two real code hosts against the frozen CodeHost suite (WIRE-D, from WIRE-C).

What is run, over both adapters and with recorded transports:

  * `contract_suite.check_method_set` — every frozen method exists;
  * `contract_suite.check_documented_refusals` — every documented refusal code,
    including the three WIRE-C named: a host without `contract_seed` (declared
    here through the fixture), `required_checks` returning a tuple where a list
    is asked, and a write that asks the platform before it checks its own
    arguments (`merge` with an empty head was `base_moved`, it is
    `argument_missing`).

What is **not** run, and why: the suite's five success scenarios and its twenty
success CALLS create branches, open and merge pull requests, post checks and read
settings and runs. They need a platform simulator (about fifteen endpoints per
host: refs, commits, blobs, pulls, reviews, checks, protection, rulesets, runs).
This lane did not build one; the defects WIRE-C reported are proved above, and
the scenarios wait on that fixture.

Run: python -m unittest discover -s packages/arguspilot/tests -p "test_wire_d_conformance.py" -v
"""
import sys
import unittest
from pathlib import Path

_HERE = Path(__file__).resolve().parent
_PKG = _HERE.parent
_REPO = _PKG.parents[1]
for _path in (_REPO / "core", _PKG, _PKG / "bar"):
    if str(_path) not in sys.path:
        sys.path.insert(0, str(_path))

import contract_suite  # noqa: E402
import hosts  # noqa: E402

SEED = {
    "base_ref": "integration/s1",
    "repo": "example/repo",
    "head_sha": "b" * 40,
    "host_settings": {"integration/s1": {"no_direct_push": "absent",
                                         "required_approvals": "absent",
                                         "required_checks": "absent",
                                         "no_force_push": "absent",
                                         "no_deletion": "absent"}},
    "host_patterns": {},
    "count_settings": ("required_approvals",),
    "run_ids": ("r1", "r2"),
    "run_commit": "b" * 40,
}


class Answer:
    def __init__(self, status, body=b"{}"):
        self.status = status
        self.body = body

    def header(self, name):
        return None


class Recorded:
    """A transport that answers 404 to everything and records what was asked."""

    contract_seed = SEED

    def __init__(self):
        self.calls = []

    def __call__(self, method, url, headers, payload):
        self.calls.append((method, url))
        if "search/issues" in url or "pullrequests?q" in url:
            return Answer(200, b'{"items": [], "values": []}')
        if "branch-restrictions" in url:
            return Answer(200, b'{"values": []}')
        return Answer(404)


def built(kind):
    transport = Recorded()
    if kind == "GitHub":
        return hosts.GitHubHost(transport, "example/repo"), transport
    return hosts.BitbucketHost(transport, "ws/repo"), transport


class BothHosts(unittest.TestCase):

    def test_the_method_set_is_the_frozen_one(self):
        for kind in ("GitHub", "Bitbucket"):
            host, _transport = built(kind)
            contract_suite.check_method_set(self, "CodeHost", host)

    def test_every_documented_refusal_is_the_documented_code(self):
        for kind in ("GitHub", "Bitbucket"):
            host, _transport = built(kind)
            contract_suite.check_documented_refusals(self, "CodeHost", host)

    def test_required_checks_answers_a_list(self):
        for kind in ("GitHub", "Bitbucket"):
            host, transport = built(kind)
            answer = host.required_checks("integration/s1")
            self.assertIsInstance(answer, list, kind)

    def test_a_write_checks_its_arguments_before_the_platform(self):
        for kind in ("GitHub", "Bitbucket"):
            host, transport = built(kind)
            transport.calls.clear()
            with self.assertRaises(Exception) as caught:
                host.merge(1, "", "base", "m", "bvh:x")
            self.assertEqual(getattr(caught.exception, "code", ""),
                             "argument_missing", kind)
            self.assertEqual(transport.calls, [],
                             "%s asked the platform before its own arguments"
                             % kind)

    def test_the_fixture_seed_is_passed_through(self):
        for kind in ("GitHub", "Bitbucket"):
            host, _transport = built(kind)
            seed = host.contract_seed()
            self.assertEqual(seed["base_ref"], "integration/s1")
            self.assertTrue(seed["run_ids"])


if __name__ == "__main__":
    unittest.main()
