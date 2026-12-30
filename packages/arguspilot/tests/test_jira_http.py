#!/usr/bin/env python3
"""The shipped Jira transport speaks REST v3 over the one callable seam.

`JiraHttpTransport(call, site=..., account=..., credential=...)` takes the seam
E2E-A's double answers (`call(method, url, headers, body) -> Reply`); every case
here is a **recorded answer** in the shapes of Atlassian's current OpenAPI
(`swagger-v3.v3.json`, read 2026-12-28, never stored), and every call is checked
as the seam sees it. No network is touched.

What r23 holds:

  * the credential rules: a site only `https://<label>.atlassian.net`, an account
    and a reader required, an empty token a refusal before the request;
  * the endpoints one by one, with the OpenAPI's own facts: `/search/jql` bounded
    and quoted, its pages whole, each hit's comments read complete; comments and
    changelog paged with `total`, a page that stops early a refusal; `view` binds
    the platform's own key; a transition is picked with its required fields met
    (`hasDefaultValue` is no obstacle); a rich field is written as ADF and read
    back as text, a text field as a string;
  * the settings: `done_statuses` from `/project/{key}/statuses`, who may use a
    transition into a done status from `/workflows/search` (present/absent/
    unknown), the automations unknown without a cloud id, smart commits unknown;
  * the platform's statuses before the body: a 429's `Retry-After` is the
    header's, whatever the body holds; no token in a refusal.

Run: python -m unittest discover -s packages/arguspilot/tests -p "test_jira_http.py" -v
"""
import base64
import json
import os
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
PROJECT = "TEST"


def _invented_key():
    """A key-shaped string, built at run time so no literal is one (gitleaks)."""
    return "-".join(["sk", "live", "9f8a7b6c5d4e3f2a1b0c"])


def _userinfo_url():
    """A URL with a user and a password, built at run time (no literal is one)."""
    return "https://" + ":".join(["user", "pw"]) + "@example.atlassian.net"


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


def path_has(text, methods=("GET", "POST", "PUT")):
    return lambda method, url: text in url and method in methods


def issue_body(**fields):
    base = {"summary": "a ticket", "status": {"name": "In Progress"},
            "description": None, "issuelinks": [],
            "updated": "2026-12-28T00:00:00.000+0000"}
    base.update(fields)
    return {"key": "TEST-1", "fields": base}


def comment(comment_id, text, account="bot-account"):
    return {"id": str(comment_id),
            "author": {"accountId": account, "displayName": "a name"},
            "created": "2026-12-28T00:00:00.000+0000",
            "body": jira_adapter.adf(text)}


def status(name, key, status_id):
    return {"id": status_id, "name": name, "statusCategory": {"key": key}}


class Base(unittest.TestCase):
    def setUp(self):
        import selftest_gate
        os.environ[selftest_gate.ENV] = jira_adapter.selftest_token()
        self.addCleanup(os.environ.pop, selftest_gate.ENV, None)

    def transport(self, answers, **kwargs):
        self.seam = Seam(answers)
        options = dict(site=SITE, account=ACCOUNT, credential=lambda: TOKEN,
                       project=PROJECT, owner="the-owner")
        options.update(kwargs)
        return jira_adapter.JiraHttpTransport(self.seam, **options)

    def fields(self):
        """The site's field descriptors: a display name and the id it stands for."""
        return (path_has("/field", ("GET",)), Reply(200, [
            {"id": "summary", "name": "Summary"},
            {"id": "description", "name": "Description"},
            {"id": "customfield_10001", "name": "assignment"}]))

    def refused(self, transport, call, code):
        try:
            call()
        except ifc.InterfaceRefused as exc:
            self.assertEqual(exc.code, code, exc)
            self.assertNotIn(TOKEN, str(exc), "the token is in a refusal")
            return exc
        self.fail("no refusal; expected %r" % (code,))


class Credentials(unittest.TestCase):
    def test_the_site_is_only_the_atlassian_shape(self):
        for site in ("http://example.atlassian.net",
                     "https://example.atlassian.net" + ":" + "8443",
                     _userinfo_url(),
                     "https://example.atlassian.net/path",
                     "https://example.atlassian.net?x=1",
                     "https://example.atlassian.net/#f",
                     "https://example.atlassian.net/"):
            with self.subTest(site=site):
                with self.assertRaises(ifc.InterfaceRefused):
                    jira_adapter.JiraHttpTransport(
                        lambda *a: None, site=site, account=ACCOUNT,
                        credential=lambda: TOKEN)

    def test_an_account_and_a_reader_are_required(self):
        with self.assertRaises(ifc.InterfaceRefused):
            jira_adapter.JiraHttpTransport(lambda *a: None, site=SITE,
                                           account="", credential=lambda: TOKEN)
        with self.assertRaises(ifc.InterfaceRefused):
            jira_adapter.JiraHttpTransport(lambda *a: None, site=SITE,
                                           account=ACCOUNT, credential=None)

    def test_an_empty_token_is_a_refusal_before_the_request(self):
        seam = Seam([])
        transport = jira_adapter.JiraHttpTransport(
            seam, site=SITE, account=ACCOUNT, credential=lambda: "")
        with self.assertRaises(ifc.InterfaceRefused) as caught:
            transport.view("TEST-1")
        self.assertEqual(caught.exception.code, ifc.ADAPTER_REFUSED)
        self.assertEqual(seam.calls, [], "a request went out without a token")

    def test_the_callable_seam_needs_the_selftest_token_in_production(self):
        import selftest_gate
        os.environ.pop(selftest_gate.ENV, None)
        with self.assertRaises(RuntimeError):
            jira_adapter.JiraTrackerAdapter(transport=lambda *a: None, site=SITE,
                                            account=ACCOUNT,
                                            credential=lambda: TOKEN)


class Reads(Base):
    def test_the_issue_is_read_from_its_own_endpoint(self):
        transport = self.transport([(path_has("/issue/TEST-1"),
                                     Reply(200, issue_body()))])
        value = transport.view("TEST-1")
        call = self.seam.calls[0]
        self.assertEqual(call["method"], "GET")
        self.assertTrue(call["url"].startswith(SITE + "/rest/api/3/issue/TEST-1"))
        self.assertIn("fields=summary,status,description,issuelinks,updated",
                      call["url"])
        self.assertEqual(value["key"], "TEST-1")
        self.assertEqual(value["fields"]["status"]["name"], "In Progress")

    def test_a_view_without_the_platform_s_key_is_a_refusal(self):
        transport = self.transport([(path_has("/issue/TEST-1"),
                                     Reply(200, {"fields": {}}))])
        self.refused(transport, lambda: transport.view("TEST-1"),
                     ifc.ADAPTER_UNKNOWN)

    def test_a_moved_ticket_is_named_with_both_keys_and_nothing_is_written(self):
        # r25 (6b), restored by r32: the OpenAPI's own words for GET
        # /issue/{idOrKey} -- a key that moved answers 200 under its NEW key. A
        # moved ticket may now live in another project, outside what the harness
        # may touch: a refusal, named with both keys, and nothing written under
        # the old one.
        transport = self.transport([(path_has("/issue/TEST-1"),
                                     Reply(200, {"key": "OTHER-9",
                                                 "fields": {"summary": "moved"}}))])
        exc = self.refused(transport, lambda: transport.view("TEST-1"),
                           ifc.REQUEST_NOT_BOUND)
        self.assertIn("TEST-1", str(exc))
        self.assertIn("OTHER-9", str(exc))

    def test_comments_are_paged_to_their_total(self):
        pages = {0: {"comments": [comment(1, "one")], "total": 2, "startAt": 0},
                 1: {"comments": [comment(2, "two")], "total": 2, "startAt": 1}}

        def answer():
            start = int(self.seam.calls[-1]["url"].split("startAt=")[1].split("&")[0])
            return Reply(200, pages[start])

        transport = self.transport([(path_has("/issue/TEST-1/comment"), answer)])
        rows = transport.comments("TEST-1")
        self.assertEqual([row["id"] for row in rows], ["1", "2"])
        self.assertEqual(len(self.seam.calls), 2, self.seam.calls)

    def test_a_comment_page_that_stops_early_is_a_refusal(self):
        answers = {0: {"comments": [comment(1, "one")], "total": 3, "startAt": 0},
                   1: {"comments": [], "total": 3, "startAt": 1}}

        def answer():
            start = int(self.seam.calls[-1]["url"].split("startAt=")[1].split("&")[0])
            return Reply(200, answers[start])

        transport = self.transport([(path_has("/issue/TEST-1/comment"), answer)])
        self.refused(transport, lambda: transport.comments("TEST-1"),
                     ifc.ADAPTER_UNKNOWN)

    def test_a_comment_page_without_its_total_is_a_refusal(self):
        transport = self.transport([(path_has("/issue/TEST-1/comment"), Reply(
            200, {"comments": [comment(1, "one")]}))])
        self.refused(transport, lambda: transport.comments("TEST-1"),
                     ifc.ADAPTER_UNKNOWN)

    def test_the_search_is_bounded_and_quoted_and_each_hit_read_whole(self):
        answers = [
            Reply(200, {"issues": [{"key": "TEST-1"}], "nextPageToken": "second"}),
            Reply(200, {"issues": [{"key": "TEST-2"}], "isLast": True}),
        ]

        def search():
            return answers.pop(0)

        transport = self.transport([
            (path_has("/search/jql", ("POST",)), search),
            (path_has("/issue/TEST-1/comment"), Reply(200, {
                "comments": [comment(1, "one")], "total": 1, "startAt": 0})),
            (path_has("/issue/TEST-2/comment"), Reply(200, {
                "comments": [comment(2, "two")], "total": 1, "startAt": 0}))])
        rows = transport.search('text ~ "bvh:page:abc"')
        first = [call for call in self.seam.calls
                 if call["url"].endswith("/search/jql")][0]
        jql = first["body"]["jql"]
        self.assertIn('project = "TEST"', jql)
        self.assertIn('text ~ "bvh:page:abc"', jql)
        self.assertIn("ORDER BY", jql)
        self.assertEqual(first["body"]["nextPageToken"] if "nextPageToken"
                         in first["body"] else "", "")
        self.assertEqual([(row["ticketKey"], row["id"]) for row in rows],
                         [("TEST-1", "1"), ("TEST-2", "2")])
        # every hit's own comments were read, whole
        self.assertTrue(any("/issue/TEST-1/comment" in call["url"]
                            for call in self.seam.calls))

    def test_a_search_that_says_it_is_not_last_without_a_token_is_a_refusal(self):
        transport = self.transport([(path_has("/search/jql", ("POST",)), Reply(
            200, {"issues": [], "isLast": False}))])
        self.refused(transport, lambda: transport.search('text ~ "x"'),
                     ifc.ADAPTER_UNKNOWN)

    def test_a_repeated_page_token_is_a_refusal(self):
        transport = self.transport([(path_has("/search/jql", ("POST",)), Reply(
            200, {"issues": [], "nextPageToken": "same"}))])
        self.refused(transport, lambda: transport.search('text ~ "x"'),
                     ifc.ADAPTER_UNKNOWN)

    def test_the_changelog_is_paged_and_mapped(self):
        transport = self.transport([(path_has("/issue/TEST-1/changelog"), Reply(
            200, {"values": [{"author": {"accountId": "bot-account"},
                              "created": "2026-12-28T00:00:00",
                              "items": [{"field": "status",
                                         "fromString": "In Progress",
                                         "toString": "Done"}]}],
                  "total": 1}))])
        rows = transport.history("TEST-1")
        self.assertEqual(rows, [{"field": "status", "from": "In Progress",
                                 "to": "Done", "by": "bot-account",
                                 "at_ms": "2026-12-28T00:00:00"}])

    def test_a_rich_field_reads_back_as_text(self):
        transport = self.transport([self.fields(),
                                    (path_has("/issue/TEST-1"), Reply(200, {
            "key": "TEST-1",
            "fields": {"description": jira_adapter.adf("a description")}}))])
        self.assertEqual(transport.read_field("TEST-1", "description"),
                         "a description")


class Writes(Base):
    def test_a_comment_goes_as_adf_and_carries_the_basic_header(self):
        transport = self.transport([(path_has("/issue/TEST-1/comment", ("POST",)),
                                     Reply(201, {"id": "10001"}))])
        transport.comment("TEST-1", "a note\nbvh:comment:abc")
        call = [one for one in self.seam.calls if one["method"] == "POST"][0]
        sent = call["body"]["body"]
        self.assertEqual(sent["type"], "doc")
        self.assertEqual(len(sent["content"]), 2)
        self.assertEqual(call["headers"]["Authorization"],
                         "Basic " + base64.b64encode(
                             ("%s:%s" % (ACCOUNT, TOKEN)).encode()).decode())

    def test_a_transition_with_an_unmet_required_field_is_refused(self):
        transport = self.transport([(
            path_has("/issue/TEST-1/transitions", ("GET",)),
            Reply(200, {"transitions": [
                {"id": "31", "to": {"name": "Done"},
                 "fields": {"resolution": {"required": True}}}]}))])
        exc = self.refused(transport,
                           lambda: transport.transition("TEST-1", "Done"),
                           ifc.ADAPTER_REFUSED)
        self.assertIn("resolution", str(exc))
        self.assertEqual([call["method"] for call in self.seam.calls], ["GET"])

    def test_a_second_transition_with_a_default_satisfies_the_field(self):
        transport = self.transport([
            (path_has("/issue/TEST-1/transitions", ("GET",)), Reply(200, {
                "transitions": [
                    {"id": "31", "to": {"name": "Done"},
                     "fields": {"resolution": {"required": True}}},
                    {"id": "32", "to": {"name": "Done"},
                     "fields": {"resolution": {"required": True,
                                               "hasDefaultValue": True}}}]})),
            (path_has("/issue/TEST-1/transitions", ("POST",)), Reply(204))])
        transport.transition("TEST-1", "Done")
        post = [call for call in self.seam.calls if call["method"] == "POST"][0]
        self.assertEqual(post["body"], {"transition": {"id": "32"}})

    def test_several_transitions_to_one_word_take_the_free_one(self):
        """r23 (15) and (9): the project's word is the one `to.name` carries."""
        transport = self.transport([
            (path_has("/issue/TEST-1/transitions", ("GET",)), Reply(200, {
                "transitions": [
                    {"id": "21", "to": {"name": "In Progress"}, "fields": {}},
                    {"id": "31", "to": {"name": "Done"},
                     "fields": {"resolution": {"required": True}}},
                    {"id": "33", "to": {"name": "Done"}}]})),
            (path_has("/issue/TEST-1/transitions", ("POST",)), Reply(204))])
        transport.transition("TEST-1", "Done")
        post = [call for call in self.seam.calls if call["method"] == "POST"][0]
        self.assertEqual(post["body"], {"transition": {"id": "33"}})

    def test_a_rich_field_is_written_as_adf_and_a_text_field_as_text(self):
        transport = self.transport([
            self.fields(),
            (path_has("/issue/TEST-1/editmeta"), Reply(200, {"fields": {
                "description": {"schema": {"type": "string",
                                           "system": "description"}},
                "summary": {"schema": {"type": "string"}}}})),
            (path_has("/issue/TEST-1", ("PUT",)), Reply(204))])
        transport.set_field("TEST-1", "description", "a description")
        transport.set_field("TEST-1", "summary", "a summary")
        puts = [call for call in self.seam.calls if call["method"] == "PUT"]
        self.assertEqual(puts[0]["body"]["fields"]["description"]["type"], "doc")
        self.assertEqual(puts[1]["body"]["fields"]["summary"], "a summary")

    def test_an_edit_conflict_is_named(self):
        transport = self.transport([
            self.fields(),
            (path_has("/issue/TEST-1/editmeta"), Reply(200, {"fields": {
                "summary": {"schema": {"type": "string"}}}})),
            (path_has("/issue/TEST-1", ("PUT",)),
             Reply(409, {"errorMessages": ["the issue was changed"]}))])
        exc = self.refused(transport,
                           lambda: transport.set_field("TEST-1", "summary", "x"),
                           ifc.REQUEST_INVALID)
        self.assertIn("409", str(exc))


class Bodies(Base):
    def test_a_204_with_no_body_is_a_write_that_landed(self):
        """r24 (2): PUT issue and POST transitions answer 204 with no body."""
        transport = self.transport([
            self.fields(),
            (path_has("/issue/TEST-1/editmeta"), Reply(200, {"fields": {
                "summary": {"schema": {"type": "string"}}}})),
            (path_has("/issue/TEST-1", ("PUT",)), Reply(204, b"")),
            (path_has("/issue/TEST-1/transitions", ("GET",)), Reply(200, {
                "transitions": [{"id": "31", "to": {"name": "DONE"},
                                 "fields": {}}]})),
            (path_has("/issue/TEST-1/transitions", ("POST",)), Reply(204, b""))])
        transport.set_field("TEST-1", "summary", "a summary")
        transport.transition("TEST-1", "DONE")
        self.assertEqual([one["method"] for one in self.seam.calls],
                         ["GET", "GET", "PUT", "GET", "POST"])

    def test_a_read_with_an_empty_body_is_still_a_refusal(self):
        transport = self.transport([(path_has("/issue/TEST-1"), Reply(200, b""))])
        self.refused(transport, lambda: transport.view("TEST-1"),
                     ifc.ADAPTER_UNKNOWN)

    def test_the_body_shape_follows_the_schema_s_system(self):
        transport = self.transport([
            self.fields(),
            (path_has("/issue/TEST-1/editmeta"), Reply(200, {"fields": {
                "description": {"schema": {"type": "string",
                                           "system": "description"}},
                "summary": {"schema": {"type": "string"}}}})),
            (path_has("/issue/TEST-1", ("PUT",)), Reply(204, b""))])
        transport.set_field("TEST-1", "description", "a description")
        transport.set_field("TEST-1", "summary", "a summary")
        puts = [one for one in self.seam.calls if one["method"] == "PUT"]
        self.assertEqual(puts[0]["body"]["fields"]["description"]["type"], "doc")
        self.assertEqual(puts[1]["body"]["fields"]["summary"], "a summary")

    def test_a_field_named_by_its_display_name_is_written_and_read_under_its_id(self):
        # r26 (a): editmeta and the issue are keyed by the field's id; /field is
        # the documented name -> id read, and it is made once (the second op
        # takes the remembered id).
        transport = self.transport([
            self.fields(),
            (path_has("/issue/TEST-1/editmeta"), Reply(200, {"fields": {
                "customfield_10001": {
                    "key": "customfield_10001", "name": "assignment",
                    "schema": {"type": "string"}}}})),
            (path_has("/issue/TEST-1", ("PUT",)), Reply(204, b"")),
            (path_has("/issue/TEST-1", ("GET",)), Reply(200, {
                "key": "TEST-1",
                "fields": {"customfield_10001": "ours"}}))])
        transport.set_field("TEST-1", "assignment", "ours")
        wrote = [one for one in self.seam.calls if one["method"] == "PUT"][0]
        self.assertEqual(wrote["body"]["fields"], {"customfield_10001": "ours"},
                         "the write names the field by the id /field answered")
        self.assertEqual(transport.read_field("TEST-1", "assignment"), "ours")
        self.assertEqual([one["url"] for one in self.seam.calls
                          if one["url"].endswith("/field")].__len__(), 1,
                         "the name was resolved twice")

    def test_two_fields_with_one_name_are_refused_naming_both_ids(self):
        transport = self.transport([(path_has("/field", ("GET",)), Reply(200, [
            {"id": "customfield_10001", "name": "assignment"},
            {"id": "customfield_10002", "name": "assignment"}])),
            (path_has("/issue/TEST-1/editmeta"), Reply(200, {"fields": {}}))])
        exc = self.refused(transport,
                           lambda: transport.set_field("TEST-1", "assignment", "x"),
                           ifc.ADAPTER_REFUSED)
        self.assertIn("customfield_10001", str(exc))
        self.assertIn("customfield_10002", str(exc))
        self.assertEqual([one["method"] for one in self.seam.calls], ["GET"])

    def test_an_id_given_directly_is_not_resolved(self):
        transport = self.transport([
            (path_has("/field", ("GET",)), Reply(200, [
                {"id": "customfield_10001", "name": "assignment"}])),
            (path_has("/issue/TEST-1/editmeta"), Reply(200, {"fields": {
                "customfield_10001": {"key": "customfield_10001",
                                      "schema": {"type": "string"}}}})),
            (path_has("/issue/TEST-1", ("PUT",)), Reply(204, b""))])
        transport.set_field("TEST-1", "customfield_10001", "a value")
        wrote = [one for one in self.seam.calls if one["method"] == "PUT"][0]
        self.assertEqual(wrote["body"]["fields"], {"customfield_10001": "a value"})

    def test_an_unreadable_schema_is_a_refusal(self):
        transport = self.transport([self.fields(),
                                    (path_has("/issue/TEST-1/editmeta"),
                                     Reply(200, {"fields": {}}))])
        self.refused(transport,
                     lambda: transport.set_field("TEST-1", "summary", "x"),
                     ifc.ADAPTER_UNKNOWN)
        self.assertEqual([one["method"] for one in self.seam.calls],
                         ["GET", "GET"])

    def test_the_search_is_bound_even_when_the_key_says_project(self):
        seen = {}

        def search():
            seen["body"] = self.seam.calls[-1]["body"]
            return Reply(200, {"isLast": True, "issues": []})

        transport = self.transport([(path_has("/search/jql", ("POST",)), search)])
        transport.search('text ~ "bvh:project:order by:1"')
        jql = seen["body"]["jql"]
        self.assertTrue(jql.startswith('project = "TEST" AND ('), jql)
        self.assertIn('text ~ "bvh:project:order by:1"', jql)
        self.assertTrue(jql.endswith("ORDER BY updated DESC"), jql)

    def test_no_project_is_no_search(self):
        transport = self.transport([(path_has("/search/jql", ("POST",)),
                                     Reply(200, {"isLast": True, "issues": []}))],
                                   project="")
        self.refused(transport, lambda: transport.search('text ~ "x"'),
                     ifc.ARGUMENT_MISSING)
        self.assertEqual(self.seam.calls, [])

    def test_a_changelog_page_that_stops_early_is_a_refusal(self):
        answers = {0: {"values": [{"items": []}], "total": 3},
                   1: {"values": [], "total": 3}}

        def answer():
            start = int(self.seam.calls[-1]["url"].split("startAt=")[1].split("&")[0])
            return Reply(200, answers[start])

        transport = self.transport([(path_has("/issue/TEST-1/changelog"), answer)])
        self.refused(transport, lambda: transport.history("TEST-1"),
                     ifc.ADAPTER_UNKNOWN)


class Wiring(Base):
    def test_the_state_map_sends_the_project_s_word(self):
        """r24 (10): DONE -> "Done" on the way out, compared back by the word."""
        states = ["In Progress", "Done", "Done", "Done"]
        transport = self.transport([
            (lambda m, u: "/transitions" in u and m == "GET", Reply(200, {
                "transitions": [{"id": "31", "to": {"name": "Done"},
                                 "fields": {}}]})),
            (lambda m, u: "/transitions" in u and m == "POST", Reply(204, b"")),
            (lambda m, u: "/comment" in u and m == "GET", Reply(200, {
                "comments": [], "total": 0, "startAt": 0})),
            (lambda m, u: "/comment" in u and m == "POST",
             Reply(201, {"id": "10001"})),
            (lambda m, u: "/changelog" in u and m == "GET",
             Reply(200, {"values": [], "total": 0})),
            (lambda m, u: u.split("?")[0].endswith("/issue/TEST-1")
             and m == "GET",
             lambda: Reply(200, issue_body(
                 status={"name": states.pop(0) if states else "Done"})))])
        adapter = jira_adapter.JiraTrackerAdapter(
            transport=transport, done_statuses=["Done"],
            states={"DONE": "Done"})
        delivery = adapter.transition("TEST-1", "DONE", "jira:comment:1",
                                      "bvh:transition:abc")
        self.assertEqual(delivery.read_back, "Done")
        post = [one for one in self.seam.calls
                if one["method"] == "POST" and "/transitions" in one["url"]]
        self.assertEqual(len(post), 1, self.seam.calls)
        note = [one for one in self.seam.calls
                if one["method"] == "POST" and "/comment" in one["url"]]
        self.assertTrue(note, self.seam.calls)

    def test_two_states_on_one_word_are_refused(self):
        transport = self.transport([(path_has("/issue/TEST-1"),
                                     Reply(200, issue_body()))])
        with self.assertRaises(ifc.InterfaceRefused) as caught:
            jira_adapter.JiraTrackerAdapter(
                transport=transport, states={"DONE": "Done", "REVIEW": "Done"})
        self.assertEqual(caught.exception.code, ifc.SCHEMA_REFUSED)

    def test_lookup_on_reads_the_ticket_s_own_comments(self):
        transport = self.transport([(
            path_has("/issue/TEST-1/comment"), Reply(200, {
                "comments": [comment(1, "comment: a note" + chr(10)
                                     + "bvh:comment:abc")],
                "total": 1, "startAt": 0}))])
        adapter = jira_adapter.JiraTrackerAdapter(transport=transport)
        found = adapter.lookup_on("TEST-1", "bvh:comment:abc")
        self.assertEqual(found.kind, "comment")
        self.assertEqual(found.remote_id, "1")
        with self.assertRaises(ifc.InterfaceRefused) as caught:
            adapter.lookup_on("TEST-1", "bvh:comment:missing")
        self.assertEqual(caught.exception.code, ifc.KEY_LOOKUP_MISSING)


class Limits(Base):
    def test_a_rate_limit_is_the_header_s_seconds_even_with_an_html_body(self):
        transport = self.transport([(path_has("/issue/TEST-1"),
                                     Reply(429, b"<html>go away</html>",
                                           {"Retry-After": "7"}))])
        exc = self.refused(transport, lambda: transport.view("TEST-1"),
                           ifc.LOCK_HELD)
        self.assertIn("429", str(exc))
        self.assertIn("7", str(exc))

    def test_a_refused_credential_names_no_token(self):
        transport = self.transport([(path_has("/issue/TEST-1"),
                                     Reply(401, b"<html>no</html>"))])
        exc = self.refused(transport, lambda: transport.view("TEST-1"),
                           ifc.ADAPTER_REFUSED)
        self.assertIn("401", str(exc))

    def test_a_refused_write_carries_the_platform_s_own_message(self):
        # r25 (6c): a 400 names the platform's errorMessages -- an archived
        # project is told apart from a screen error.
        transport = self.transport([(path_has("/issue/TEST-1/comment", ("POST",)),
                                     Reply(400, {"errorMessages": [
                                         "The project is archived."]}))])
        exc = self.refused(transport,
                           lambda: transport.comment("TEST-1", "a note"),
                           ifc.REQUEST_INVALID)
        self.assertIn("400", str(exc))
        self.assertIn("archived", str(exc))

    def test_the_platform_s_message_is_masked_before_it_is_quoted(self):
        secret = _invented_key()
        transport = self.transport([(path_has("/issue/TEST-1/comment", ("POST",)),
                                     Reply(400, {"errorMessages": [
                                         "rejected: key %s" % secret]}))])
        exc = self.refused(transport,
                           lambda: transport.comment("TEST-1", "a note"),
                           ifc.REQUEST_INVALID)
        self.assertNotIn(secret, str(exc), "a token is quoted in a refusal")
        self.assertNotIn("rejected", str(exc),
                         "a named token means the platform's text is not quoted")

    def test_a_named_token_on_any_line_leaves_the_whole_text_out(self):
        # r27 (5): a finding on line 2 is still a finding -- no platform text
        secret = _invented_key()
        transport = self.transport([(path_has("/issue/TEST-1/comment", ("POST",)),
                                     Reply(400, {"errorMessages": [
                                         "the project is archived\nkey %s"
                                         % secret]}))])
        exc = self.refused(transport,
                           lambda: transport.comment("TEST-1", "a note"),
                           ifc.REQUEST_INVALID)
        self.assertNotIn(secret, str(exc))
        self.assertNotIn("archived", str(exc),
                         "a token on the second line still hides the text")


class Settings(Base):
    def statuses(self):
        return Reply(200, [
            {"name": "Task", "statuses": [
                status("Done", "done", "10001"),
                status("In Progress", "indeterminate", "10002")]},
            {"name": "Bug", "statuses": [status("Done", "done", "10001")]}])

    #: The workflow search's response: its **top-level** `statuses` carry the
    #: statusReference -> id mapping (r24 4), and `values` holds the workflows,
    #: already filtered by projectId.
    def workflows(self, conditions=None, operation="ALL", reference="ref-done"):
        transition = {"id": "31", "name": "Finish",
                      "toStatusReference": reference,
                      "conditions": {"operation": operation,
                                     "conditions": conditions or [],
                                     "conditionGroups": []}}
        return Reply(200, {
            "isLast": True,
            "statuses": [{"id": "10001", "name": "Done",
                          "statusReference": "ref-done",
                          "statusCategory": "DONE"},
                         {"id": "10002", "name": "In Progress",
                          "statusReference": "ref-progress",
                          "statusCategory": "IN_PROGRESS"}],
            "values": [{"id": "wf-1", "name": "a workflow",
                        "statuses": [{"statusReference": "ref-done"},
                                     {"statusReference": "ref-progress"}],
                        "transitions": [transition]}]})

    def base(self, conditions=None, operation="ALL", reference="ref-done",
             owner_account="the-owner-account"):
        return self.transport([
            (path_has("/project/TEST/statuses"), self.statuses()),
            (lambda method, url: url.endswith("/rest/api/3/project/TEST"),
             Reply(200, {"id": "7", "key": "TEST"})),
            (path_has("/workflows/search"),
             self.workflows(conditions, operation, reference)),
            (lambda method, url: url.endswith("/rest/api/3/myself"),
             Reply(200, {"accountId": "the-harness-account"}))],
            owner="the-owner", owner_account=owner_account)

    @staticmethod
    def rule(account_ids="the-owner-account", **extra):
        parameters = {"accountIds": account_ids}
        parameters.update(extra)
        return {"ruleKey": "system:restrict-issue-transition",
                "parameters": parameters}

    def test_the_done_set_comes_from_the_project_s_statuses(self):
        rows = {one["name"]: one for one in self.base().settings()}
        self.assertEqual(rows["done_statuses"]["value"], "Done")
        self.assertEqual(rows["done_statuses"]["state"], "present")
        self.assertEqual(rows["smart_commits_off"]["state"], "unknown")
        self.assertEqual(rows["transition_automations_off"]["state"], "unknown")

    def test_no_condition_is_absent(self):
        rows = {one["name"]: one for one in self.base().settings()}
        self.assertEqual(rows["owner_only:Done"]["state"], "absent")

    def test_the_documented_rule_naming_the_owner_alone_is_present(self):
        rows = {one["name"]: one for one in
                self.base([self.rule()]).settings()}
        self.assertEqual(rows["owner_only:Done"]["state"], "present")
        self.assertEqual(rows["owner_only:Done"]["value"], "owner only")

    def test_the_harness_account_in_the_list_is_absent(self):
        """r24 (1): the agent's own account is never 'owner only'."""
        rows = {one["name"]: one for one in
                self.base([self.rule("the-owner-account,the-harness-account")])
                .settings()}
        self.assertEqual(rows["owner_only:Done"]["state"], "absent")

    def test_the_harness_account_alone_is_absent(self):
        rows = {one["name"]: one for one in
                self.base([self.rule("the-harness-account")]).settings()}
        self.assertEqual(rows["owner_only:Done"]["state"], "absent")

    def test_a_group_in_the_rule_is_absent(self):
        rows = {one["name"]: one for one in
                self.base([self.rule(groupIds="a-group")]).settings()}
        self.assertEqual(rows["owner_only:Done"]["state"], "absent")

    def test_no_owner_account_is_unknown_by_name(self):
        """r24 (10): a `tracker.owner` that is no accountId proves nothing."""
        rows = {one["name"]: one for one in
                self.base([self.rule()], owner_account="").settings()}
        self.assertEqual(rows["owner_only:Done"]["state"], "unknown")

    def test_any_needs_every_rule_and_all_needs_one(self):
        open_rule = self.rule("someone-else")
        rows = {one["name"]: one for one in
                self.base([self.rule(), open_rule], operation="ANY").settings()}
        self.assertEqual(rows["owner_only:Done"]["state"], "absent")
        rows = {one["name"]: one for one in
                self.base([self.rule(), open_rule], operation="ALL").settings()}
        self.assertEqual(rows["owner_only:Done"]["state"], "present")

    def test_a_reference_that_cannot_be_mapped_is_unknown(self):
        rows = {one["name"]: one for one in
                self.base([self.rule()], reference="ref-unknown").settings()}
        self.assertEqual(rows["owner_only:Done"]["state"], "unknown")

    def test_a_workflow_read_that_fails_is_unknown(self):
        transport = self.transport([
            (path_has("/project/TEST/statuses"), self.statuses()),
            (lambda method, url: url.endswith("/rest/api/3/project/TEST"),
             Reply(200, {"id": "7", "key": "TEST"})),
            (path_has("/workflows/search"), Reply(403, {}))])
        rows = {one["name"]: one for one in transport.settings()}
        self.assertEqual(rows["owner_only:Done"]["state"], "unknown")
        self.assertEqual(rows["done_statuses"]["state"], "present")

    def test_a_workflow_page_that_stops_early_is_a_refusal(self):
        transport = self.transport([
            (path_has("/project/TEST/statuses"), self.statuses()),
            (lambda method, url: url.endswith("/rest/api/3/project/TEST"),
             Reply(200, {"id": "7", "key": "TEST"})),
            (path_has("/workflows/search"),
             Reply(200, {"isLast": False, "values": [], "statuses": []}))])
        rows = {one["name"]: one for one in transport.settings()}
        self.assertEqual(rows["owner_only:Done"]["state"], "unknown")

    def test_a_project_status_list_that_cannot_be_read_names_nothing_present(self):
        transport = self.transport([(path_has("/project/TEST/statuses"),
                                     Reply(200, {"nope": True}))])
        self.refused(transport, transport.settings, ifc.ADAPTER_UNKNOWN)

    def test_the_automations_go_through_the_exchange_scoped_and_paged(self):
        """r25 (3): `data[]`, `links.next` as a query, `ruleScopeARIs`."""
        our_ari = "ari:cloud:jira:the-cloud:project/7"
        other_ari = "ari:cloud:jira:the-cloud:project/9"
        pages = [{"data": [{"state": "DISABLED", "ruleScopeARIs": [our_ari]},
                           {"state": "ENABLED", "ruleScopeARIs": [other_ari]}],
                  "links": {"next": "?cursor=page-two"}},
                 {"data": [{"state": "DISABLED",
                            "ruleScopeARIs": [our_ari]}]}]

        def next_page():
            return Reply(200, pages.pop(0))

        transport = self.base()
        transport.cloud_id = "the-cloud"
        transport._http = Seam([
            (path_has("/project/TEST/statuses"), self.statuses()),
            (lambda method, url: url.endswith("/rest/api/3/project/TEST"),
             Reply(200, {"id": "7", "key": "TEST"})),
            (path_has("/workflows/search"), self.workflows()),
            (lambda method, url: url.endswith("/rest/api/3/myself"),
             Reply(200, {"accountId": "the-harness-account"})),
            (lambda method, url: "api.atlassian.com" in url, next_page)])
        rows = {one["name"]: one for one in transport.settings()}
        self.assertEqual(rows["transition_automations_off"]["state"], "present",
                         transport._http.calls)
        calls = [one for one in transport._http.calls
                 if "api.atlassian.com" in one["url"]]
        self.assertEqual(len(calls), 2, calls)
        # the cursor is our base plus the query; no URL from the answer is called
        self.assertTrue(calls[1]["url"].startswith(
            "https://api.atlassian.com/automation/public/jira/the-cloud/"
            "rest/v1/rule/summary?"), calls[1]["url"])
        self.assertEqual(calls[1]["url"].split("?")[1], "cursor=page-two")
        for one in calls:
            self.assertIn("Authorization", one["headers"])

    def test_a_rule_whose_scope_is_not_a_project_applies_here(self):
        """r27 (6): only ALL scopes of other projects leave a rule out."""
        transport = self.base()
        transport.cloud_id = "the-cloud"
        transport._http = Seam([
            (path_has("/project/TEST/statuses"), self.statuses()),
            (lambda method, url: url.endswith("/rest/api/3/project/TEST"),
             Reply(200, {"id": "7", "key": "TEST"})),
            (path_has("/workflows/search"), self.workflows()),
            (lambda method, url: url.endswith("/rest/api/3/myself"),
             Reply(200, {"accountId": "the-harness-account"})),
            (lambda method, url: "api.atlassian.com" in url, Reply(200, {
                "data": [{"state": "ENABLED",
                          "ruleScopeARIs": ["ari:cloud:jira:the-cloud"]}],
                "links": {}}))])
        rows = {one["name"]: one for one in transport.settings()}
        self.assertEqual(rows["transition_automations_off"]["state"], "absent",
                         transport._http.calls)

    def test_a_next_link_without_a_query_is_unknown(self):
        transport = self.base()
        transport.cloud_id = "the-cloud"
        transport._http = Seam([
            (path_has("/project/TEST/statuses"), self.statuses()),
            (lambda method, url: url.endswith("/rest/api/3/project/TEST"),
             Reply(200, {"id": "7", "key": "TEST"})),
            (path_has("/workflows/search"), self.workflows()),
            (lambda method, url: url.endswith("/rest/api/3/myself"),
             Reply(200, {"accountId": "the-harness-account"})),
            (lambda method, url: "api.atlassian.com" in url, Reply(200, {
                "data": [],
                "links": {"next": "https://api.atlassian.com/automation/public/"
                                   "jira/the-cloud/rest/v1/rule/summary"}}))])
        rows = {one["name"]: one for one in transport.settings()}
        self.assertEqual(rows["transition_automations_off"]["state"], "unknown")

    def test_a_relative_next_path_is_read_by_its_query(self):
        transport = self.base()
        transport.cloud_id = "the-cloud"
        pages = [{"data": [], "links": {"next": "/rest/v1/rule/summary?cursor=two"}},
                 {"data": [], "links": {}}]

        def next_page():
            return Reply(200, pages.pop(0))

        transport._http = Seam([
            (path_has("/project/TEST/statuses"), self.statuses()),
            (lambda method, url: url.endswith("/rest/api/3/project/TEST"),
             Reply(200, {"id": "7", "key": "TEST"})),
            (path_has("/workflows/search"), self.workflows()),
            (lambda method, url: url.endswith("/rest/api/3/myself"),
             Reply(200, {"accountId": "the-harness-account"})),
            (lambda method, url: "api.atlassian.com" in url, next_page)])
        rows = {one["name"]: one for one in transport.settings()}
        self.assertEqual(rows["transition_automations_off"]["state"], "present")
        calls = [one for one in transport._http.calls
                 if "api.atlassian.com" in one["url"]]
        self.assertEqual(len(calls), 2, calls)
        self.assertTrue(calls[1]["url"].endswith("?cursor=two"), calls[1]["url"])

    def test_a_page_limit_with_more_to_come_is_unknown(self):
        transport = self.base()
        transport.cloud_id = "the-cloud"
        transport._http = Seam([
            (path_has("/project/TEST/statuses"), self.statuses()),
            (lambda method, url: url.endswith("/rest/api/3/project/TEST"),
             Reply(200, {"id": "7", "key": "TEST"})),
            (path_has("/workflows/search"), self.workflows()),
            (lambda method, url: url.endswith("/rest/api/3/myself"),
             Reply(200, {"accountId": "the-harness-account"})),
            (lambda method, url: "api.atlassian.com" in url,
             Reply(200, {"data": [],
                         "links": {"next": "?cursor=again"}}))])
        rows = {one["name"]: one for one in transport.settings()}
        self.assertEqual(rows["transition_automations_off"]["state"], "unknown")

    def test_an_absolute_next_url_is_never_contacted(self):
        transport = self.base()
        transport.cloud_id = "the-cloud"
        transport._http = Seam([
            (path_has("/project/TEST/statuses"), self.statuses()),
            (lambda method, url: url.endswith("/rest/api/3/project/TEST"),
             Reply(200, {"id": "7", "key": "TEST"})),
            (path_has("/workflows/search"), self.workflows()),
            (lambda method, url: url.endswith("/rest/api/3/myself"),
             Reply(200, {"accountId": "the-harness-account"})),
            (lambda method, url: "api.atlassian.com" in url,
             Reply(200, {"data": [],
                         "links": {"next": "https://elsewhere.example/steal?"
                                           "token=1"}}))])
        rows = {one["name"]: one for one in transport.settings()}
        self.assertEqual(rows["transition_automations_off"]["state"], "unknown")
        called = [one["url"] for one in transport._http.calls
                  if "elsewhere.example" in one["url"]]
        self.assertEqual(called, [], "an answer's URL was contacted")


class Myself(Base):
    def test_the_account_is_the_platform_s_own(self):
        transport = self.transport([(
            lambda method, url: url.endswith("/rest/api/3/myself"),
            Reply(200, {"accountId": "5b10ac8d82e05b22cc7d4ef5"}))])
        self.assertEqual(transport.myself(),
                         {"accountId": "5b10ac8d82e05b22cc7d4ef5"})


class Adapter(Base):
    def test_the_adapter_reads_a_ticket_over_the_http_transport(self):
        transport = self.transport([(path_has("/issue/TEST-1"),
                                     Reply(200, issue_body()))])
        adapter = jira_adapter.JiraTrackerAdapter(
            transport=transport, done_statuses=["Done"])
        ticket = adapter.read_ticket("TEST-1")
        self.assertEqual(ticket.key, "TEST-1")
        self.assertEqual(ticket.state, "In Progress")

    def test_the_transport_has_no_private_call_escape(self):
        self.assertFalse(hasattr(jira_adapter.JiraHttpTransport, "_call"))

    def test_the_project_s_word_is_refused_by_name_not_translated(self):
        """r23 (9): the interface's vocabulary is closed, and a real Jira says
        "Done" -- so the word is refused naming both. This build carries no
        project-level word mapping; that is the finding, not a silent guess."""
        transport = self.transport([(lambda m, u: True, Reply(200, issue_body(
            status={"name": "In Progress"})))])
        adapter = jira_adapter.JiraTrackerAdapter(
            transport=transport, done_statuses=["Done"])
        with self.assertRaises(ifc.InterfaceRefused) as caught:
            adapter.transition("TEST-1", "Done", "jira:comment:1",
                               "bvh:transition:abc")
        self.assertEqual(caught.exception.code, ifc.ILLEGAL_TRANSITION)
        self.assertIn("Done", str(caught.exception))
        self.assertIn("DONE", str(caught.exception))


if __name__ == "__main__":
    unittest.main()


class NamedRefusals(Base):
    """r30: 413, 422 and 403 in the platform's own terms (the OpenAPI's words).

    `POST /issue/{key}/comment` 413: "the per-issue limit has been breached for
    one of the following fields: comments, attachments" -- final. `PUT
    /issue/{key}` 422: "a configuration problem prevents the issue being
    updated". `PUT` 403: "the user ... doesn't have the necessary permission" --
    a permission, never by itself a refused credential.
    """

    def test_the_per_issue_limit_is_named_and_final(self):
        transport = self.transport([(path_has("/issue/TEST-1/comment", ("POST",)),
                                     Reply(413, {"errorMessages": [
                                         "per-issue limit reached"]}))])
        exc = self.refused(transport,
                           lambda: transport.comment("TEST-1", "a note"),
                           ifc.REQUEST_INVALID)
        self.assertIn("413", str(exc))
        self.assertIn("per-issue limit", str(exc))
        self.assertIn("final", str(exc))
        self.assertNotIn("per-issue limit reached", str(exc),
                         "the platform's own text is not quoted")

    def test_a_configuration_problem_is_named(self):
        transport = self.transport([
            self.fields(),
            (path_has("/issue/TEST-1/editmeta"), Reply(200, {"fields": {
                "summary": {"schema": {"type": "string"}}}})),
            (path_has("/issue/TEST-1", ("PUT",)),
             Reply(422, {"errorMessages": ["a configuration problem"]}))])
        exc = self.refused(transport,
                           lambda: transport.set_field("TEST-1", "summary", "x"),
                           ifc.REQUEST_INVALID)
        self.assertIn("422", str(exc))
        self.assertIn("configuration problem", str(exc))

    def test_a_403_on_an_edit_names_the_permission(self):
        transport = self.transport([
            self.fields(),
            (path_has("/issue/TEST-1/editmeta"), Reply(200, {"fields": {
                "summary": {"schema": {"type": "string"}}}})),
            (path_has("/issue/TEST-1", ("PUT",)), Reply(403, {"errorMessages": [
                "You do not have permission to edit issues."]}))])
        exc = self.refused(transport,
                           lambda: transport.set_field("TEST-1", "summary", "x"),
                           ifc.ADAPTER_REFUSED)
        self.assertIn("403", str(exc))
        self.assertIn("permission", str(exc))
        self.assertNotIn("credential is refused", str(exc))

    def test_a_401_is_still_the_credential(self):
        transport = self.transport([(path_has("/issue/TEST-1"),
                                     Reply(401, b"<html>no</html>"))])
        exc = self.refused(transport, lambda: transport.view("TEST-1"),
                           ifc.ADAPTER_REFUSED)
        self.assertIn("credential is refused", str(exc))
