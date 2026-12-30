#!/usr/bin/env python3
"""The shipped Bitbucket read-only conformance command: its guard, its lines.

`bitbucket_conformance.py` is the only shipped way to point the shipped
`bar/hosts.BitbucketHost` at one real repository. Every test here stands on a
**recording seam** — the callable the guard wraps — so nothing reaches a network:
the canned answers are invented, the repository is invented, and the credential
is a shape made at run time by a profile command (never a value in this file).

What each test holds, and the rule it is cut by:

  * no call without `--live` (cut: the `--live` check removed);
  * a write refused at the seam, count 0 (cut: the method check removed);
  * a foreign repository, an encoded path, a doubled encoding and a userinfo
    refused, count 0, and a paged `next` inside accepted (cut: the address check
    removed);
  * the credential in the Authorization header and in no output (cut: the value
    printed);
  * a method that refuses makes the exit non-zero (cut: every refusal counted as
    an answer);
  * zero methods is not green (cut: the empty-methods refusal removed).

Run: python -m unittest discover -s packages/arguspilot/tests -p "test_bitbucket_conformance.py" -v
"""
import contextlib
import io
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from urllib.parse import quote, urlsplit

_HERE = Path(__file__).resolve().parent
_PKG = _HERE.parent
_REPO = _PKG.parents[1]
for _path in (_HERE, _PKG, str(_PKG / "gov"), str(_REPO / "core")):
    if str(_path) not in sys.path:
        sys.path.insert(0, str(_path))

import bitbucket_conformance as conformance  # noqa: E402
from bar import hosts  # noqa: E402

REPO = "invented/place"
OTHER = "elsewhere/thing"
BASE = "main"
BASE_SHA = "a" * 40
HEAD_SHA = "b" * 40
RUN = "{run-1}"
API = "/2.0/repositories/%s" % REPO
ACCOUNT = "account-of-this-login"


def ok(body):
    return hosts.Reply(200, json.dumps(body).encode("utf-8"), ())


class Double:
    """The recorded platform: canned answers by path, and every request kept."""

    def __init__(self, overrides=None):
        self.log = []
        self.overrides = dict(overrides or {})

    def __call__(self, method, url, headers, body=None):
        self.log.append((str(method).upper(), str(url), dict(headers or ())))
        path = urlsplit(url).path
        for key, answer in self.overrides.items():
            if key in path:
                return hosts.Reply(*answer)
        return self._answer(path, urlsplit(url).query)

    def _answer(self, path, query):
        pr = {"id": 7, "title": "a title", "description": "a body text",
              "state": "OPEN",
              "author": {"account_id": "an-author", "nickname": "a-name"},
              "source": {"branch": {"name": "step/x"},
                         "commit": {"hash": HEAD_SHA}},
              "destination": {"branch": {"name": BASE},
                              "commit": {"hash": BASE_SHA}},
              "participants": [], "merge_commit": None}
        if path == API + "/pullrequests/7":
            return ok(pr)
        if path == API + "/pullrequests/7/merge":
            return ok({"mergeable": True})
        if path == API + "/pullrequests":
            if "state=OPEN" in query:
                return ok({"values": [{"id": 7,
                                       "destination": {"branch": {"name": BASE}}}]})
            return ok({"values": []})
        if path == API + "/pullrequests/7/comments":
            return ok({"values": []})
        if path == API + "/branch-restrictions":
            return ok({"values": []})
        if path == API + "/pipelines":
            return ok({"values": [{"uuid": RUN,
                                   "state": {"name": "COMPLETED",
                                             "result": {"name": "SUCCESSFUL"}},
                                   "created_on": "2026-01-01T00:00:00Z"}]})
        if path == API + "/pipelines/" + quote(RUN):
            return ok({"uuid": RUN,
                       "state": {"name": "COMPLETED",
                                 "result": {"name": "SUCCESSFUL"}},
                       "target": {"commit": {"hash": HEAD_SHA}},
                       "created_on": "2026-01-01T00:00:00Z"})
        if path == API + "/pipelines/" + quote(RUN) + "/steps":
            return ok({"values": []})
        if path == API + "/diffstat/%s..%s" % (BASE_SHA, HEAD_SHA):
            return ok({"values": []})
        if path == API + "/refs/branches/" + BASE:
            return ok({"target": {"hash": BASE_SHA}})
        if path == API + "/src/%s/docs/ab/manifest.json" % HEAD_SHA:
            return hosts.Reply(200, b'{"workflows": []}', ())
        if path == API + "/commit/" + HEAD_SHA:
            return ok({"hash": HEAD_SHA, "message": "a message"})
        if path == API + "/commit/%s/statuses" % HEAD_SHA:
            return ok({"values": []})
        return hosts.Reply(404, b"{}", ())


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="bb-conf-"))
        self.addCleanup(self._tidy)
        self.profiles = self.tmp / "profiles.json"
        # the value exists only at run time: nothing in this file, the profile
        # file or the command line carries a credential
        self.profiles.write_text(json.dumps(
            {"bb": [sys.executable, "-c",
                    "import secrets;print(secrets.token_hex(16))"]}),
            encoding="utf-8")

    def _tidy(self):
        import shutil
        shutil.rmtree(str(self.tmp), ignore_errors=True)

    def argv(self, *extra, live=True):
        out = ["--repo", REPO, "--pr", "7", "--credential-profile", "bb",
               "--profiles", str(self.profiles), "--account", ACCOUNT]
        if live:
            out = ["--live"] + out
        return out + list(extra)


class NoLive(Base):
    def test_no_call_without_live(self):
        double = Double()
        rc = conformance.main(self.argv(live=False), seam=double)
        self.assertEqual(rc, conformance.EXIT_REFUSED)
        self.assertEqual(double.log, [], "a run nobody asked for made a call")

    def test_a_missing_name_is_a_refusal_before_any_call(self):
        double = Double()
        argv = list(self.argv())
        index = argv.index("--pr")
        del argv[index:index + 2]
        rc = conformance.main(argv, seam=double)
        self.assertEqual(rc, conformance.EXIT_REFUSED)
        self.assertEqual(double.log, [])

    def test_a_pull_request_number_is_required(self):
        double = Double()
        argv = list(self.argv())
        argv[argv.index("--pr") + 1] = "0"
        rc = conformance.main(argv, seam=double)
        self.assertEqual(rc, conformance.EXIT_REFUSED)
        self.assertEqual(double.log, [])


class ReadOnlySeam(Base):
    def guard(self, double):
        return conformance.RepositoryGuard(double, REPO)

    def test_a_write_is_refused_before_the_network(self):
        double = Double()
        guard = self.guard(double)
        with self.assertRaises(conformance.Refused) as seen:
            guard("POST", "https://api.bitbucket.org" + API
                  + "/pullrequests/7/merge", ())
        self.assertEqual(seen.exception.code, "write_refused")
        self.assertEqual(guard.forwarded, 0)
        self.assertEqual(double.log, [])

    def test_a_foreign_repository_is_refused(self):
        double = Double()
        for url in (
                "https://api.bitbucket.org/2.0/repositories/%s/pullrequests/1"
                % OTHER,
                # an encoded traversal, once and twice
                "https://api.bitbucket.org/2.0/repositories/%s%%2f..%%2f%s/x"
                % (REPO, OTHER),
                "https://api.bitbucket.org/2.0/repositories/%s%%252f%%252e%%252e/x"
                % REPO,
                # the platform's own account read is not the repository either
                "https://api.bitbucket.org/2.0/user",
                # another host, another scheme, a userinfo, a port
                "https://api.bitbucket.org.example.com/2.0/repositories/%s"
                % REPO,
                "http://api.bitbucket.org/2.0/repositories/%s" % REPO,
                "https://someone@api.bitbucket.org/2.0/repositories/%s" % REPO,
                "https://api.bitbucket.org:8443/2.0/repositories/%s" % REPO,
                # a prefix that is not a path boundary
                "https://api.bitbucket.org/2.0/repositories/%sx/y" % REPO):
            guard = self.guard(double)
            with self.assertRaises(conformance.Refused, msg=url) as seen:
                guard("GET", url, ())
            self.assertEqual(seen.exception.code, "outside_repository", url)
            self.assertEqual(guard.forwarded, 0, url)
        self.assertEqual(double.log, [])

    def test_a_doubly_encoded_traversal_inside_the_repository_is_refused(self):
        """Only the second-decoding rule refuses this: the prefix is the repo's own.

        One decode leaves `%2e%2e` as a segment — not `..` — and the path starts
        with the repository's own prefix and a boundary, so neither the segment
        rule nor the prefix rule can catch it; what does is that no `%` survives
        the decode, because the platform decodes again.
        """
        url = ("https://api.bitbucket.org/2.0/repositories/%s/%s/%s/x"
               % (REPO, "%252e%252e", "%252e%252e"))
        double = Double()
        guard = self.guard(double)
        with self.assertRaises(conformance.Refused, msg=url) as seen:
            guard("GET", url, ())
        self.assertEqual(seen.exception.code, "outside_repository")
        self.assertEqual(guard.forwarded, 0)
        self.assertEqual(double.log, [])

    def test_an_encoded_backslash_inside_the_repository_is_refused(self):
        """Only the backslash rule refuses this: one decode gives `..\\..\\x`."""
        url = ("https://api.bitbucket.org/2.0/repositories/%s/..%%5c..%%5cx"
               % REPO)
        double = Double()
        guard = self.guard(double)
        with self.assertRaises(conformance.Refused, msg=url) as seen:
            guard("GET", url, ())
        self.assertEqual(seen.exception.code, "outside_repository")
        self.assertEqual(guard.forwarded, 0)
        self.assertEqual(double.log, [])

    def test_a_paged_next_inside_the_repository_passes(self):
        double = Double()
        guard = self.guard(double)
        guard("GET", "https://api.bitbucket.org" + API
              + "/pullrequests?state=OPEN&pagelen=50&page=2", ())
        self.assertEqual(guard.forwarded, 1)
        self.assertEqual(len(double.log), 1)


class Green(Base):
    def test_every_read_is_one_line_and_the_token_is_only_a_header(self):
        double = Double()
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            rc = conformance.main(self.argv(), seam=double)
        self.assertEqual(rc, conformance.EXIT_OK, out.getvalue() + err.getvalue())
        # the credential: used in the header, and in no output at all
        sent = [headers.get("Authorization") for _m, _u, headers in double.log]
        self.assertTrue(any(one and one.startswith("Bearer ") for one in sent),
                        "the token went as a bearer")
        secret = [one.split(" ", 1)[1] for one in sent if one][0]
        self.assertTrue(secret.strip())
        for stream in (out.getvalue(), err.getvalue()):
            self.assertNotIn(secret, stream)
            for _m, url, _h in double.log:
                self.assertNotIn(url, stream, "no URL is printed")
        lines = [json.loads(one) for one in out.getvalue().splitlines() if one]
        self.assertEqual([one["method"] for one in lines],
                         list(conformance.READ_METHODS),
                         "one line per read method, once")
        for one in lines:
            self.assertIn(one["state"],
                          ("answered", "refused_by_design"), one)
        by_name = {one["method"]: one for one in lines}
        self.assertEqual(by_name["tree_of"]["state"], "refused_by_design")
        self.assertEqual(by_name["tree_of"]["code"], "not_implemented")
        self.assertEqual(by_name["lookup_by_key"]["answer"], "key_lookup_missing")


class Failures(Base):
    def test_a_refused_method_makes_the_exit_non_zero(self):
        double = Double(overrides={"/pipelines": (500, b"{}")})
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            rc = conformance.main(self.argv(), seam=double)
        self.assertNotEqual(rc, conformance.EXIT_OK)
        lines = [json.loads(one) for one in out.getvalue().splitlines() if one]
        by_name = {one["method"]: one for one in lines}
        self.assertEqual(by_name["runs_for_commit"]["state"], "refused")
        self.assertEqual(by_name["runs_for_commit"]["code"], "adapter_unknown")
        self.assertEqual(by_name["read_run"]["state"], "not_called")
        self.assertFalse(conformance.green(lines))


class Redirects(Base):
    def test_a_redirect_from_inside_the_repository_is_not_followed(self):
        """A 3xx is answered as it stands: one call for the read, its line refused.

        The `Location` names another repository, inside the same API host, so a
        follower would not even be stopped by the address rule — it must not be
        followed at all: the seam sees the one call this read makes and nothing
        to the `Location`, and the read is `refused`, not green.
        """
        location = ("https://api.bitbucket.org/2.0/repositories/%s/pullrequests/1"
                    % OTHER)
        # the body is a *valid* listing: what must refuse it is the status
        double = Double(overrides={
            "/pipelines": (302, b'{"values": []}', (("Location", location),))})
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            rc = conformance.main(self.argv(), seam=double)
        self.assertNotEqual(rc, conformance.EXIT_OK)
        pipelines = [one for one in double.log if "/pipelines" in one[1]]
        self.assertEqual(len(pipelines), 1, pipelines)
        self.assertNotIn(OTHER, " ".join(one[1] for one in double.log),
                         "a redirect was followed")
        lines = [json.loads(one) for one in out.getvalue().splitlines() if one]
        by_name = {one["method"]: one for one in lines}
        self.assertEqual(by_name["runs_for_commit"]["state"], "refused")
        self.assertEqual(by_name["runs_for_commit"]["code"], "adapter_unknown")


class ZeroMethods(Base):
    def test_a_run_that_calls_nothing_is_not_green(self):
        host, _guard = conformance.build(self.options(), seam=Double())
        with self.assertRaises(SystemExit):
            conformance.run(host, 7, REPO, account=ACCOUNT, methods=())
        self.assertFalse(conformance.green([]))
        self.assertFalse(conformance.green(
            [{"method": "tree_of", "state": "refused_by_design"}]))

    def options(self):
        return {"live": True, "repo": REPO, "pr": 7,
                "credential_profile": "bb", "profiles": str(self.profiles),
                "account": ACCOUNT}


if __name__ == "__main__":
    unittest.main()
