#!/usr/bin/env python3
"""The shipped Jira transport speaks REST v3 over the one callable seam.

`JiraHttpTransport(call, site=...)` takes the seam E2E-A's double answers
(`call(method, url, headers, body) -> Reply`, `Reply` carrying `status`, `body`
and `header(name)`), so every case here is a **recorded answer**: the shapes are
the examples of Atlassian's current REST v3 reference, the calls are checked as
the seam sees them (method, URL, headers, body), and no network is touched.

What is held:

  * the endpoints of the reference the transport names, one by one: issue,
    comments (paged `startAt`/`maxResults`/`total`), enhanced JQL search
    (`/search/jql`, `nextPageToken`/`isLast`, no `total`), add comment (ADF),
    transitions (`expand=transitions.fields`, a required field refused **before**
    the POST), edit (409 the concurrent edit), changelog (paged), status, myself;
  * the rate limit as the platform states it: a 429 with `Retry-After` in the
    **header**, refused `LOCK_HELD` naming the seconds;
  * `settings()`: `done_statuses` from the status category, everything REST does
    not show (who may transition, the automations) `unknown`, never `present`;
  * the credential: a Basic header on every exchange, and no token anywhere in a
    refusal's words.

Run: python -m unittest discover -s packages/arguspilot/tests -p "test_jira_http.py" -v
"""
import base64
import json
import sys
import unittest
from pathlib import Path

_HERE = Path(__file__).resolve().parent
_PKG = _HERE.parent
_REPO = _PKG.parents[1]
for _path in (_REPO / "core", _PKG, _PKG / "gov"):
    if str(_path) not in sys.path:
        sys.path.insert(0, str(_path))

import interfaces as ifc  # noqa: E402
import jira_adapter  # noqa: E402

SITE = "https://example.atlassian.net"
ACCOUNT = "bot@example.invalid"
TOKEN = "a-token-that-must-never-be-printed"


class Reply:
    """The seam's answer: a status, bytes and headers, as `http_transport` has it."""

    def __init__(self, status, body=b"{}", headers=None):
        self.status = status
        self.body = body if isinstance(body, bytes) else json.dumps(body).encode()
        self._headers = {str(k).lower(): str(v)
                         for k, v in (headers or {}).items()}

    def header(self, name):
        return self._headers.get(str(name).lower())


class Seam:
    """One recorded platform: answers by (method, path), records every exchange."""

    def __init__(self, answers):
        self.answers = list(answers)
        self.calls = []

    def __call__(self, method, url, headers, body=None):
        self.calls.append({"method": method, "url": url,
                           "headers": dict(headers or {}),
                           "body": json.loads(body.decode("utf-8"))
                           if body else None})
        for wanted, answer in self.answers:
            if wanted(method, url):
                return answer() if callable(answer) else answer
        return Reply(404, {"errorMessages": ["no such endpoint here"]})


def path_has(text):
    return lambda method, url: text in url and method in ("GET", "POST", "PUT")


def issue_body(**fields):
    base = {"summary": "a ticket", "status": {"name": "In Progress"},
            "description": None, "issuelinks": [],
            "updated": "2026-12-28T00:00:00.000+0000"}
    base.update(fields)
    return {"key": "PROJ-1", "fields": base}


def comment(comment_id, text, account="bot-account"):
    return {"id": str(comment_id),
            "author": {"accountId": account, "displayName": "a name"},
            "created": "2026-12-28T00:00:00.000+0000",
            "body": jira_adapter.adf(text)}


class Base(unittest.TestCase):
    def setUp(self):
        # the adapter accepts an injected transport only under its own token (C0)
        import os
        import selftest_gate
        os.environ[selftest_gate.ENV] = jira_adapter.selftest_token()
        self.addCleanup(os.environ.pop, selftest_gate.ENV, None)

    def transport(self, answers, **kwargs):
        self.seam = Seam(answers)
        options = dict(site=SITE, account=ACCOUNT,
                       credential=lambda: TOKEN)
        options.update(kwargs)
        return jira_adapter.JiraHttpTransport(self.seam, **options)

    def refused(self, transport, call, code):
        try:
            call()
        except ifc.InterfaceRefused as exc:
            self.assertEqual(exc.code, code, exc)
            self.assertNotIn(TOKEN, str(exc), "the token is in a refusal")
            return exc
        self.fail("no refusal; expected %r" % (code,))


class Reads(Base):
    def test_the_issue_is_read_from_its_own_endpoint(self):
        transport = self.transport([(path_has("/issue/PROJ-1"),
                                     Reply(200, issue_body()))])
        value = transport.view("PROJ-1")
        call = self.seam.calls[0]
        self.assertEqual(call["method"], "GET")
        self.assertTrue(call["url"].startswith(SITE + "/rest/api/3/issue/PROJ-1"))
        self.assertIn("fields=summary,status,description,issuelinks,updated",
                      call["url"])
        self.assertEqual(value["fields"]["status"]["name"], "In Progress")
        self.assertEqual(value["rev"], "2026-12-28T00:00:00.000+0000")

    def test_comments_are_paged_to_their_total(self):
        pages = {0: {"comments": [comment(1, "one")], "total": 2, "startAt": 0},
                 1: {"comments": [comment(2, "two")], "total": 2, "startAt": 1}}

        def answer():
            start = int(self.seam.calls[-1]["url"].split("startAt=")[1].split("&")[0])
            return Reply(200, pages[start])

        transport = self.transport([(path_has("/issue/PROJ-1/comment"),
                                     answer)])
        rows = transport.comments("PROJ-1")
        self.assertEqual([row["id"] for row in rows], ["1", "2"])
        self.assertEqual(len(self.seam.calls), 2, self.seam.calls)

    def test_the_search_pages_by_next_token_and_has_no_total(self):
        answers = [
            Reply(200, {"issues": [{"key": "PROJ-1",
                                    "fields": {"comment": {"comments":
                                                           [comment(1, "one")]}}}],
                        "nextPageToken": "second"}),
            Reply(200, {"issues": [{"key": "PROJ-2",
                                    "fields": {"comment": {"comments":
                                                           [comment(2, "two")]}}}],
                        "isLast": True}),
        ]
        transport = self.transport([(path_has("/search/jql"),
                                     lambda: answers.pop(0))])
        rows = transport.search("project = PROJ AND text ~ \"bvh:\"")
        first, second = self.seam.calls
        self.assertEqual(first["method"], "POST")
        self.assertTrue(first["url"].endswith("/rest/api/3/search/jql"))
        self.assertEqual(first["body"]["jql"],
                         "project = PROJ AND text ~ \"bvh:\"")
        self.assertNotIn("nextPageToken", first["body"])
        self.assertEqual(second["body"]["nextPageToken"], "second")
        self.assertEqual([(row["ticketKey"], row["id"]) for row in rows],
                         [("PROJ-1", "1"), ("PROJ-2", "2")])

    def test_the_changelog_is_paged_and_mapped_to_the_adapter_s_rows(self):
        transport = self.transport([(path_has("/issue/PROJ-1/changelog"),
                                     Reply(200, {"values": [
                                         {"author": {"accountId": "bot-account"},
                                          "created": "2026-12-28T00:00:00",
                                          "items": [{"field": "status",
                                                     "fromString": "In Progress",
                                                     "toString": "DONE"}]}],
                                         "total": 1}))])
        rows = transport.history("PROJ-1")
        self.assertEqual(rows, [{"field": "status", "from": "In Progress",
                                 "to": "DONE", "by": "bot-account",
                                 "at_ms": "2026-12-28T00:00:00"}])

    def test_the_field_is_read_as_text(self):
        transport = self.transport([(path_has("/issue/PROJ-1"),
                                     Reply(200, {"fields": {"assignment":
                                                            None}}))])
        self.assertEqual(transport.read_field("PROJ-1", "assignment"), "")
        self.assertIn("fields=assignment", self.seam.calls[0]["url"])


class Writes(Base):
    def test_a_comment_goes_as_adf_and_carries_the_basic_header(self):
        transport = self.transport([(path_has("/issue/PROJ-1/comment"),
                                     Reply(201, {"id": "10001"}))])
        answer = transport.comment("PROJ-1", "a note\nbvh:comment:abc")
        call = self.seam.calls[0]
        self.assertEqual(call["method"], "POST")
        sent = call["body"]["body"]
        self.assertEqual(sent["type"], "doc")
        self.assertEqual(len(sent["content"]), 2)
        self.assertEqual(call["headers"]["Authorization"],
                         "Basic " + base64.b64encode(
                             ("%s:%s" % (ACCOUNT, TOKEN)).encode()).decode())
        self.assertEqual(call["headers"]["Content-Type"], "application/json")
        self.assertEqual(answer["id"], "10001")

    def test_a_transition_with_a_required_field_is_refused_before_the_post(self):
        transport = self.transport([(
            lambda method, url: "/transitions" in url and method == "GET",
            Reply(200, {"transitions": [
                {"id": "31", "name": "Done", "to": {"name": "DONE"},
                 "fields": {"resolution": {"required": True,
                                           "schema": {"type": "resolution"}}}},
                {"id": "21", "name": "Reopen", "to": {"name": "In Progress"}}]}))])
        exc = self.refused(transport, lambda: transport.transition("PROJ-1", "DONE"),
                           ifc.ADAPTER_REFUSED)
        self.assertIn("resolution", str(exc))
        self.assertEqual([call["method"] for call in self.seam.calls], ["GET"],
                         "a POST was sent without the required field")

    def test_a_plain_transition_posts_its_id(self):
        transport = self.transport([
            (lambda method, url: "/transitions" in url and method == "GET",
             Reply(200, {"transitions": [
                 {"id": "21", "name": "Start", "to": {"name": "In Progress"},
                  "fields": {}}]})),
            (lambda method, url: "/transitions" in url and method == "POST",
             Reply(204))])
        transport.transition("PROJ-1", "In Progress")
        post = self.seam.calls[-1]
        self.assertEqual(post["method"], "POST")
        self.assertEqual(post["body"], {"transition": {"id": "21"}})

    def test_an_edit_conflict_is_named(self):
        transport = self.transport([(lambda method, url: method == "PUT",
                                     Reply(409, {"errorMessages": [
                                         "the issue was changed"]}))])
        exc = self.refused(transport,
                           lambda: transport.set_field("PROJ-1", "summary", "x"),
                           ifc.REQUEST_INVALID)
        self.assertIn("409", str(exc))


class Limits(Base):
    def test_a_rate_limit_is_the_header_s_seconds(self):
        transport = self.transport([(path_has("/issue/PROJ-1"),
                                     Reply(429, {"errorMessages": []},
                                           {"Retry-After": "7"}))])
        exc = self.refused(transport, lambda: transport.view("PROJ-1"),
                           ifc.LOCK_HELD)
        self.assertIn("429", str(exc))
        self.assertIn("7", str(exc))

    def test_a_refused_credential_names_no_token(self):
        transport = self.transport([(path_has("/issue/PROJ-1"), Reply(401, {}))])
        exc = self.refused(transport, lambda: transport.view("PROJ-1"),
                           ifc.ADAPTER_REFUSED)
        self.assertIn("401", str(exc))


class Settings(Base):
    def test_the_done_category_is_the_done_set_and_the_rest_is_unknown(self):
        transport = self.transport([(
            lambda method, url: url.endswith("/rest/api/3/status"),
            Reply(200, [
                {"name": "Done", "statusCategory": {"key": "done"}},
                {"name": "Closed", "statusCategory": {"key": "done"}},
                {"name": "In Progress",
                 "statusCategory": {"key": "indeterminate"}}]))])
        rows = {one["name"]: one for one in transport.settings()}
        self.assertEqual(rows["done_statuses"]["state"], "present")
        self.assertEqual(rows["done_statuses"]["value"], "Done\nClosed")
        for name in ("owner_only:Done", "owner_only:Closed",
                     "transition_automations_off", "smart_commits_off"):
            self.assertEqual(rows[name]["state"], "unknown", name)

    def test_a_status_list_that_cannot_be_read_names_nothing_present(self):
        transport = self.transport([(
            lambda method, url: url.endswith("/rest/api/3/status"),
            Reply(200, {"nope": True}))])
        self.refused(transport, transport.settings, ifc.ADAPTER_UNKNOWN)


class Myself(Base):
    def test_the_account_is_the_platform_s_own(self):
        transport = self.transport([(
            lambda method, url: url.endswith("/rest/api/3/myself"),
            Reply(200, {"accountId": "5b10ac8d82e05b22cc7d4ef5"}))])
        self.assertEqual(transport.myself(),
                         {"accountId": "5b10ac8d82e05b22cc7d4ef5"})


class Adapter(Base):
    def test_the_adapter_reads_a_ticket_over_the_http_transport(self):
        transport = self.transport([(path_has("/issue/PROJ-1"),
                                     Reply(200, issue_body()))])
        self.assertTrue(callable(transport.view))
        adapter = jira_adapter.JiraTrackerAdapter(
            transport=transport, done_statuses=["DONE"])
        ticket = adapter.read_ticket("PROJ-1")
        self.assertEqual(ticket.key, "PROJ-1")
        self.assertEqual(ticket.state, "In Progress")


if __name__ == "__main__":
    unittest.main()
