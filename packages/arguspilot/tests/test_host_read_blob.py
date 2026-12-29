#!/usr/bin/env python3
"""A 404 is a stated absence; a 500 is an unreadable host (CTL-7).

`read_blob` may refuse only with the contract's `ADAPTER_UNKNOWN` for both, so
the port carries the fact: `bar.hosts.NotThere` (both dialects) sets
`not_found = True` when the platform said 404 for a readable ref, and a 5xx
answer has no such marker. The register reader uses it: 404 = `none` (English,
starts allowed), everything else = `unknown` (starts refused by name).

Both shipped hosts are driven over the recorded platform; the 500 is a
transport answer, not a test-side exception.

Run: python -m unittest discover -s packages/arguspilot/tests -p "test_host_read_blob.py" -v
"""
import sys
import unittest
from pathlib import Path
from urllib.parse import unquote, urlparse

_HERE = Path(__file__).resolve().parent
if str(_HERE) not in sys.path:
    sys.path.insert(0, str(_HERE))

from _support import PKG, REPO_ROOT  # noqa: E402

sys.path.insert(0, str(REPO_ROOT / "core"))
sys.path.insert(0, str(PKG))

import interfaces as ifc  # noqa: E402
import platform_double  # noqa: E402
import standing_rules  # noqa: E402
from bar import hosts  # noqa: E402

REPO = platform_double.REPO
BASE = platform_double.BASE_BRANCH
PATH = standing_rules.REGISTER_PATH


def _five_hundred(transport, needle):
    """The platform answers 500 for this path family; every other call is real."""
    def call(method, url, headers, payload):
        if needle in unquote(urlparse(url).path):
            return platform_double.Answer(500, {"message": "boom"})
        return transport(method, url, headers, payload)
    return call


class GitHub(unittest.TestCase):
    def setUp(self):
        self.state = platform_double.platform()

    def test_a_404_is_the_platform_stating_the_absence(self):
        host = hosts.GitHubHost(platform_double.github(self.state), REPO)
        with self.assertRaises(ifc.InterfaceRefused) as caught:
            host.read_blob(BASE, PATH)
        self.assertIsInstance(caught.exception, hosts.NotThere)
        self.assertEqual(caught.exception.code, ifc.ADAPTER_UNKNOWN)
        self.assertTrue(caught.exception.not_found)
        self.assertEqual(standing_rules._read_base(host, BASE)["state"], "none")

    def test_a_500_is_an_unreadable_host_not_an_absence(self):
        transport = _five_hundred(platform_double.github(self.state),
                                  "/contents/")
        host = hosts.GitHubHost(transport, REPO)
        with self.assertRaises(ifc.InterfaceRefused) as caught:
            host.read_blob(BASE, PATH)
        self.assertEqual(caught.exception.code, ifc.ADAPTER_UNKNOWN)
        self.assertFalse(getattr(caught.exception, "not_found", False))
        self.assertEqual(standing_rules._read_base(host, BASE)["state"],
                         "unknown")


class Bitbucket(unittest.TestCase):
    def setUp(self):
        self.state = platform_double.platform()

    def test_a_branch_with_a_slash_is_read_at_its_commit(self):
        """r47: `/src/{commit}/{path}` takes no ref that carries a slash.

        Bitbucket documents the first path segment as a commit, so
        `/src/integration/s2/README.md` would name the commit `integration`. The
        adapter resolves the ref through `/refs/branches/` once and reads the
        blob at the commit it named — one state for the read.
        """
        branch = "integration/s2"
        self.state.branches[branch] = platform_double.BASE_SHA
        inner = platform_double.bitbucket(self.state)
        asked = []

        def transport(method, url, headers, body):
            asked.append((method, url))
            return inner(method, url, headers, body)

        host = hosts.BitbucketHost(transport, REPO, principal="gov-bot")
        self.assertEqual(host.read_blob(branch, "README.md"), b"the base\n")
        urls = [url for _method, url in asked]
        self.assertTrue([one for one in urls
                         if one.endswith("/refs/branches/integration%2Fs2")],
                        urls)
        self.assertTrue([one for one in urls
                         if one.endswith("/src/%s/README.md"
                                         % platform_double.BASE_SHA)], urls)
        self.assertFalse([one for one in urls if "/src/integration/s2/" in one],
                         "the ref travelled where the platform cannot read it")

    def test_a_404_is_the_platform_stating_the_absence(self):
        host = hosts.BitbucketHost(platform_double.bitbucket(self.state), REPO,
                                   principal="gov-bot")
        with self.assertRaises(ifc.InterfaceRefused) as caught:
            host.read_blob(BASE, PATH)
        self.assertIsInstance(caught.exception, hosts.NotThere)
        self.assertTrue(caught.exception.not_found)
        self.assertEqual(standing_rules._read_base(host, BASE)["state"], "none")

    def test_a_500_is_an_unreadable_host_not_an_absence(self):
        transport = _five_hundred(platform_double.bitbucket(self.state), "/src/")
        host = hosts.BitbucketHost(transport, REPO, principal="gov-bot")
        with self.assertRaises(ifc.InterfaceRefused) as caught:
            host.read_blob(BASE, PATH)
        self.assertEqual(caught.exception.code, ifc.ADAPTER_UNKNOWN)
        self.assertFalse(getattr(caught.exception, "not_found", False))
        self.assertEqual(standing_rules._read_base(host, BASE)["state"],
                         "unknown")


if __name__ == "__main__":
    unittest.main()
