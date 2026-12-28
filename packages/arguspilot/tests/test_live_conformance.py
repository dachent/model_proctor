#!/usr/bin/env python3
"""The live conformance runner refuses without the owner's test project, and
builds the shipped transport when it is given one — no call in either case.

The suite itself is the frozen `core/contract_suite.check_interface`; running it
against a live site is the owner's act (`--live --project <throwaway>`), so every
test here stays on this side of the seam: a refusal, or a build over an injected
seam that checks the URL, the header and the profile's command — never a network.

Run: python -m unittest discover -s packages/arguspilot/tests -p "test_live_conformance.py" -v
"""
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

_HERE = Path(__file__).resolve().parent
_PKG = _HERE.parent
_REPO = _PKG.parents[1]
for _path in (_REPO / "core", _PKG, _PKG / "gov"):
    if str(_path) not in sys.path:
        sys.path.insert(0, str(_path))

import jira_adapter  # noqa: E402
import live_conformance  # noqa: E402

SITE = "https://example.atlassian.net"


class Reply:
    def __init__(self, status, body):
        self.status = status
        self.body = body

    def header(self, name):
        return None


class Seam:
    def __init__(self):
        self.calls = []

    def __call__(self, method, url, headers, body=None):
        self.calls.append({"method": method, "url": url,
                           "headers": dict(headers or {})})
        return Reply(200, b'{"accountId": "bot-account"}')


class Refusals(unittest.TestCase):
    def test_no_live_flag_is_no_call(self):
        rc = live_conformance.main([])
        self.assertEqual(rc, 2)

    def test_the_names_are_required(self):
        rc = live_conformance.main(["--live", "--site", SITE])
        self.assertEqual(rc, 2)

    def test_a_profile_not_in_the_file_is_refused(self):
        with tempfile.TemporaryDirectory() as tmp:
            profiles = Path(tmp) / "profiles.json"
            profiles.write_text(json.dumps({}), encoding="utf-8")
            rc = live_conformance.main([
                "--live", "--site", SITE, "--project", "TEST",
                "--account", "bot@example.invalid",
                "--credential-profile", "jira-test", "--profiles", str(profiles)])
        self.assertEqual(rc, 2)


class Build(unittest.TestCase):
    def setUp(self):
        # the adapter admits an injected transport only under its own token (C0);
        # a build *without* a seam goes through the shipped constructor
        import selftest_gate
        os.environ[selftest_gate.ENV] = jira_adapter.selftest_token()
        self.addCleanup(os.environ.pop, selftest_gate.ENV, None)
        self.tmp = Path(tempfile.mkdtemp(prefix="bvh-live-"))
        self.addCleanup(lambda: __import__("shutil").rmtree(self.tmp, True))
        # the profile's command prints one token; the value is never in the file
        printer = self.tmp / "print_token.py"
        printer.write_text("print('a-token-value')\n", encoding="utf-8")
        self.profiles = self.tmp / "profiles.json"
        self.profiles.write_text(json.dumps(
            {"jira-test": [sys.executable, str(printer)]}), encoding="utf-8")

    def test_the_adapter_is_the_shipped_one_over_the_seam(self):
        seam = Seam()
        adapter, project = live_conformance.build({
            "live": True, "site": SITE, "project": "TEST",
            "account": "bot@example.invalid",
            "credential_profile": "jira-test", "profiles": str(self.profiles)},
            seam=seam)
        self.assertIsInstance(adapter, jira_adapter.JiraTrackerAdapter)
        self.assertEqual(project, "TEST")
        transport = adapter._transport
        self.assertIsInstance(transport, jira_adapter.JiraHttpTransport)
        transport.myself()
        call = seam.calls[0]
        self.assertEqual(call["url"], SITE + "/rest/api/3/myself")
        self.assertTrue(call["headers"]["Authorization"].startswith("Basic "))

    def test_the_live_transport_is_the_shipped_http_one_behind_the_guard(self):
        adapter, _project = live_conformance.build({
            "live": True, "site": SITE, "project": "TEST",
            "account": "bot@example.invalid",
            "credential_profile": "jira-test", "profiles": str(self.profiles)})
        import http_transport
        guard = adapter._transport._http
        self.assertIsInstance(guard, live_conformance.ProjectGuard)
        self.assertIsInstance(guard._seam, http_transport.HTTPTransport)
        # nothing was called: a build is not a call
        self.assertTrue(callable(guard))

    def test_the_guard_refuses_a_write_outside_the_test_project(self):
        import interfaces as ifc
        guard = live_conformance.ProjectGuard(Seam(), "TEST")
        with self.assertRaises(ifc.InterfaceRefused) as caught:
            guard("PUT", SITE + "/rest/api/3/issue/PROJ-1",
                  {"Authorization": "Basic x"}, b'{"fields": {"summary": "x"}}')
        self.assertEqual(caught.exception.code, ifc.REQUEST_INVALID)
        self.assertIn("PROJ-1", str(caught.exception))
        with self.assertRaises(ifc.InterfaceRefused):
            guard("POST", SITE + "/rest/api/3/issue", {},
                  b'{"fields": {"project": {"key": "OTHER"}}}')
        # a write in the project, and the project's own issue, pass
        seen = []

        class Seam2:
            def __call__(inner, method, url, headers, body=None):
                seen.append(url)
                return Reply(200, b"{}")

        ok = live_conformance.ProjectGuard(Seam2(), "TEST")
        ok("POST", SITE + "/rest/api/3/issue", {},
           b'{"fields": {"project": {"key": "TEST"}}}')
        ok("PUT", SITE + "/rest/api/3/issue/TEST-1", {}, b"{}")
        ok("GET", SITE + "/rest/api/3/issue/PROJ-1", {})
        self.assertEqual(len(seen), 3, seen)


if __name__ == "__main__":
    unittest.main()
