#!/usr/bin/env python3
"""TRK-2#0 — the Jira double: Jira Cloud REST v3, one request at a time.

`jira_double.JiraHttpDouble` answers the hosts' transport callable
`(method, url, headers, body) -> Reply`. Every rule under test below is the
current v3 documentation's, quoted beside it, never this repository's
expectation; the table is request -> answer, so the double is judged before any
adapter is pointed at it.

The suite, the owner channel and a governor tick run over the same double in
`test_contract_jira_suite.py` (after the product's HTTP transport is on the
branch): this file only proves the platform's own answers.
"""
import base64
import json
import sys
import unittest
from pathlib import Path

_HERE = Path(__file__).resolve().parent
if str(_HERE) not in sys.path:
    sys.path.insert(0, str(_HERE))

import _support  # noqa: E402

_support.import_package()
sys.path.insert(0, str(_HERE.parents[2] / "core"))

import jira_adapter  # noqa: E402
import jira_double  # noqa: E402

SITE = "https://acme.atlassian.net"
API = SITE + "/rest/api/3"
AUTH = ("Authorization", "Basic " + base64.b64encode(
    b"agent@example.invalid:token").decode("ascii"))


def answer(call, method="GET", path="/myself", body=None, headers=None):
    """One call: its status, its JSON body and its headers."""
    reply = call(method, API + path, [AUTH] if headers is None else headers,
                 None if body is None else json.dumps(body).encode("utf-8"))
    payload = json.loads(reply.body.decode("utf-8")) if reply.body else None
    return reply.status, payload, reply


class Base(unittest.TestCase):
    def double(self, **over):
        world = jira_double.suite_world()
        world.update(over)
        return jira_double.JiraHttpDouble(world, site="acme.atlassian.net")

    def call(self, double, *args, **kwargs):
        return answer(double, *args, **kwargs)


class Identity(Base):
    """GET /rest/api/3/myself (api-rest-api-3-myself-get), and the 401."""

    def test_no_authorization_header_is_401(self):
        status, body, _reply = self.call(self.double(), headers=[])
        self.assertEqual(status, 401)
        self.assertEqual(body["errorMessages"], ["Unauthorized"])

    def test_the_account_is_answered_by_account_id(self):
        status, body, _reply = self.call(self.double())
        self.assertEqual(status, 200)
        self.assertEqual(body["accountId"], "agent")


class Search(Base):
    """CHANGE-2046 (removed /search) and POST /search/jql."""

    def test_the_legacy_search_is_gone(self):
        status, body, _reply = self.call(self.double(), path="/search")
        self.assertEqual(status, 410)
        self.assertIn("removed", body["errorMessages"][0])

    def test_search_jql_pages_by_next_page_token_until_is_last(self):
        double = self.double()          # page 1: one issue per page
        seen, tokens = [], []
        body = {"jql": 'comment ~ "bvh:seeded-plan"',
                "fields": ["summary", "status", "comment"], "maxResults": 1}
        while True:
            status, payload, _reply = self.call(double, "POST", "/search/jql",
                                                body=dict(body))
            self.assertEqual(status, 200)
            self.assertNotIn("total", payload)
            seen.extend(one["key"] for one in payload["issues"])
            if payload["isLast"]:
                break
            tokens.append(payload["nextPageToken"])
            body["nextPageToken"] = payload["nextPageToken"]
        self.assertEqual(seen, ["PROJ-1"])
        self.assertEqual(tokens, [])

    def test_ids_only_unless_fields_are_named(self):
        double = self.double()
        _status, payload, _reply = self.call(
            double, "POST", "/search/jql",
            body={"jql": 'comment ~ "bvh:seeded-plan"', "maxResults": 10})
        issue = payload["issues"][0]
        self.assertEqual(sorted(issue["fields"]), ["status", "summary"])
        _status, payload, _reply = self.call(
            double, "POST", "/search/jql",
            body={"jql": 'comment ~ "bvh:seeded-plan"',
                  "fields": ["comment"], "maxResults": 10})
        self.assertIn("comment", payload["issues"][0]["fields"])


class Strictness(Base):
    """r34: what a real Jira refuses, refused — the OpenAPI file's own words."""

    def test_a_bare_key_is_not_a_jql_query(self):
        status, body, _reply = self.call(self.double(), "POST", "/search/jql",
                                         body={"jql": "PROJ-1"})
        self.assertEqual(status, 400)
        self.assertIn("bounded", body["errorMessages"][0])

    def test_an_unbounded_order_by_is_not_a_query(self):
        status, _body, _reply = self.call(self.double(), "POST", "/search/jql",
                                          body={"jql": "order by key desc"})
        self.assertEqual(status, 400)

    def test_a_bounded_query_is_answered(self):
        status, payload, _reply = self.call(
            self.double(), "POST", "/search/jql",
            body={"jql": 'comment ~ "bvh:seeded-plan" order by key',
                  "fields": ["comment"], "maxResults": 10})
        self.assertEqual(status, 200)
        self.assertEqual([one["key"] for one in payload["issues"]], ["PROJ-1"])

    def test_search_is_not_read_after_write_and_the_comment_read_is(self):
        double = self.double()
        _status, row, _reply = self.call(
            double, "POST", "/issue/PROJ-2/comment",
            body={"body": jira_double.adf("bvh:fresh-comment")})
        self.assertTrue(row["id"])
        # the comment read sees it at once
        _status, page, _reply = self.call(double, path="/issue/PROJ-2/comment")
        self.assertEqual(page["total"], 1)
        # the search does not, until the platform's clock moves
        body = {"jql": 'comment ~ "bvh:fresh-comment"', "maxResults": 10}
        _status, payload, _reply = self.call(double, "POST", "/search/jql",
                                             body=dict(body))
        self.assertEqual(payload["issues"], [])
        double.advance()
        _status, payload, _reply = self.call(double, "POST", "/search/jql",
                                             body=dict(body))
        self.assertEqual([one["key"] for one in payload["issues"]], ["PROJ-2"])

    def test_a_search_hits_comment_field_is_a_part_with_its_total(self):
        status, payload, _reply = self.call(
            self.double(), "POST", "/search/jql",
            body={"jql": 'comment ~ "bvh:seeded-plan"',
                  "fields": ["comment"], "maxResults": 10})
        self.assertEqual(status, 200)
        part = payload["issues"][0]["fields"]["comment"]
        self.assertEqual(sorted(part), ["comments", "maxResults", "total"])
        self.assertEqual(part["total"], 1)

    def test_a_gateway_page_is_502_with_an_html_body(self):
        double = self.double()
        double.bad_gateway = True
        reply = double("GET", API + "/myself", [AUTH])
        self.assertEqual(reply.status, 502)
        self.assertTrue(reply.body.startswith(b"<html>"))
        self.assertEqual(reply.header("Content-Type"), "text/html")


class Issues(Base):
    """GET/PUT /rest/api/3/issue/{key}."""

    def test_an_unknown_issue_is_404_with_jiras_message(self):
        status, body, _reply = self.call(self.double(), path="/issue/PROJ-404")
        self.assertEqual(status, 404)
        self.assertIn("does not exist", body["errorMessages"][0])

    def test_issuelinks_omit_a_link_to_an_issue_this_credential_cannot_see(self):
        # issue links are filtered by the linked issue's permission
        status, body, _reply = self.call(self.double(), path="/issue/PROJ-12")
        self.assertEqual(status, 200)
        self.assertEqual(body["fields"]["issuelinks"], [])

    def test_a_field_write_jira_will_not_take_is_400_with_its_error(self):
        status, body, _reply = self.call(
            self.double(), "PUT", "/issue/PROJ-1",
            body={"fields": {"readonly": "x"}})
        self.assertEqual(status, 400)
        self.assertIn("readonly", body["errors"])

    def test_an_unknown_field_is_400(self):
        status, body, _reply = self.call(
            self.double(), "PUT", "/issue/PROJ-1",
            body={"fields": {"no-such-field": "x"}})
        self.assertEqual(status, 400)
        self.assertIn("no-such-field", body["errors"])

    def test_an_edit_that_races_another_is_409(self):
        double = self.double()
        double.conflict = True
        status, _body, _reply = self.call(
            double, "PUT", "/issue/PROJ-1", body={"fields": {"assignment": "x"}})
        self.assertEqual(status, 409)

    def test_a_good_write_is_204_and_reads_back(self):
        double = self.double()
        status, _body, _reply = self.call(
            double, "PUT", "/issue/PROJ-1", body={"fields": {"assignment": "v1"}})
        self.assertEqual(status, 204)
        _status, body, _reply = self.call(double, path="/issue/PROJ-1")
        self.assertEqual(body["fields"]["assignment"], "v1")


class Comments(Base):
    """GET/POST /rest/api/3/issue/{key}/comment."""

    def test_comments_are_paged_with_account_id_and_adf(self):
        double = self.double()
        status, page, _reply = self.call(
            double, path="/issue/PROJ-1/comment", body=None)
        self.assertEqual(status, 200)
        self.assertEqual((page["startAt"], page["maxResults"]),
                         (0, double.comment_page))
        self.assertEqual(page["total"], 1)
        comment = page["comments"][0]
        self.assertEqual(comment["author"]["accountId"], "agent")
        self.assertEqual(comment["body"]["type"], "doc")

    def test_a_posted_comment_must_be_adf(self):
        double = self.double()
        status, body, _reply = self.call(
            double, "POST", "/issue/PROJ-1/comment", body={"body": "plain text"})
        self.assertEqual(status, 400)
        self.assertIn("ADF", body["errorMessages"][0])
        status, row, _reply = self.call(
            double, "POST", "/issue/PROJ-1/comment",
            body={"body": jira_double.adf("a comment")})
        self.assertEqual(status, 201)
        self.assertEqual(row["author"]["accountId"], "agent")


class Transitions(Base):
    """GET/POST /rest/api/3/issue/{key}/transitions."""

    def test_the_expand_carries_required_fields(self):
        double = self.double()
        double.transitions["CODING"][0]["fields"] = {
            "resolution": {"required": True}}
        _status, body, _reply = self.call(
            double, path="/issue/PROJ-1/transitions",
            body=None)
        # without the expand the fields are not there
        self.assertNotIn("fields", body["transitions"][0])
        reply = double("GET", API + "/issue/PROJ-1/transitions"
                       "?expand=transitions.fields", [AUTH])
        body = json.loads(reply.body.decode("utf-8"))
        self.assertTrue(body["transitions"][0]["fields"]["resolution"]["required"])

    def test_a_transition_jira_does_not_offer_is_400(self):
        status, body, _reply = self.call(
            self.double(), "POST", "/issue/PROJ-5/transitions",
            body={"transition": {"id": "21"}})
        self.assertEqual(status, 400)
        self.assertIn("not valid", body["errorMessages"][0])

    def test_a_required_field_that_was_not_sent_is_named(self):
        double = self.double()
        double.transitions["CODING"][0]["fields"] = {
            "resolution": {"required": True}}
        status, body, _reply = self.call(
            double, "POST", "/issue/PROJ-1/transitions",
            body={"transition": {"id": "11"}})
        self.assertEqual(status, 400)
        self.assertIn("resolution", body["errorMessages"][0])

    def test_an_offered_transition_is_204_and_the_status_moves(self):
        double = self.double()
        status, _body, _reply = self.call(
            double, "POST", "/issue/PROJ-1/transitions",
            body={"transition": {"id": "11"}})
        self.assertEqual(status, 204)
        _status, body, _reply = self.call(double, path="/issue/PROJ-1")
        self.assertEqual(body["fields"]["status"]["name"], "VERIFY")


class Changelog(Base):
    """GET /rest/api/3/issue/{key}/changelog."""

    def test_the_history_is_paged_and_names_the_author(self):
        double = self.double()
        self.call(double, "POST", "/issue/PROJ-1/transitions",
                  body={"transition": {"id": "11"}})
        status, page, _reply = self.call(
            double, path="/issue/PROJ-1/changelog")
        self.assertEqual(status, 200)
        self.assertEqual(page["total"], 1)
        item = page["values"][0]["items"][0]
        self.assertEqual((item["field"], item["toString"]), ("status", "VERIFY"))
        self.assertEqual(page["values"][0]["author"]["accountId"], "agent")


class Metadata(Base):
    """GET /field and /status."""

    def test_fields_carry_their_id_and_name(self):
        status, fields, _reply = self.call(self.double(), path="/field")
        self.assertEqual(status, 200)
        by_name = {one["name"]: one["id"] for one in fields}
        self.assertEqual(by_name["assignment"], "customfield_10001")

    def test_statuses_carry_their_category(self):
        status, statuses, _reply = self.call(self.double(), path="/status")
        self.assertEqual(status, 200)
        done = [one for one in statuses
                if one["statusCategory"]["key"] == "done"]
        self.assertEqual([one["name"] for one in done], ["DONE"])


class Refusals(Base):
    """The platform's own refusals, and where Retry-After lives."""

    def test_rate_limited_is_429_with_retry_after_in_a_header(self):
        double = self.double(rate_limited=1)
        status, _body, reply = self.call(double, path="/myself")
        self.assertEqual(status, 429)
        self.assertEqual(reply.header("Retry-After"), "1")
        self.assertEqual(reply.header("X-RateLimit-Remaining"), "0")
        # the next call is answered: one 429 is one back-off, not a lock
        self.assertEqual(self.call(double, path="/myself")[0], 200)

    def test_a_right_the_credential_lacks_is_403(self):
        status, _body, _reply = self.call(self.double(forbidden=True),
                                          path="/myself")
        self.assertEqual(status, 403)

    def test_a_hidden_issue_is_404(self):
        status, _body, _reply = self.call(self.double(), path="/issue/PROJ-11")
        self.assertEqual(status, 404)


if __name__ == "__main__":
    unittest.main()


class OverTheSeam(Base):
    """The product's transport over this double: the suite, the owner, one tick."""

    SITE = "https://acme.atlassian.net"

    def setUp(self):
        super().setUp()
        import os
        sys.path.insert(0, str(_HERE.parents[2] / "core"))
        import selftest_gate
        import jira_adapter
        os.environ[selftest_gate.ENV] = jira_adapter.selftest_token()
        self.addCleanup(os.environ.pop, selftest_gate.ENV, None)

    def adapter(self):
        import jira_adapter
        double = self.double()
        seeds = jira_double.suite_world()["seed"]
        # the shipped construction: the callable, the site and account as names,
        # and the token from a reader (S5's `JiraHttpTransport` wraps the callable)
        return jira_adapter.JiraTrackerAdapter(
            transport=double, site=self.SITE, account="agent@example.invalid",
            credential=lambda: "token", seed=seeds)

    #: The one scenario Jira REST cannot answer, and why — see
    #: `test_the_tracker_conditions_are_read_as_far_as_rest_goes`.
    UNREACHABLE = ("the tracker conditions are read with their state",)

    def test_the_frozen_suite_is_green_on_jira_over_the_double(self):
        """TRK-2#0: the TrackerAdapter contract, implemented mode, no skip.

        Method set, documented refusals, return types and every scenario but the
        tracker conditions, which REST cannot state (the node below shows what it
        can, and names the limit). Each scenario gets a fresh adapter and its own
        seeds, as the suite's own loop does.
        """
        import contract_suite
        adapter = self.adapter()
        seeds = contract_suite.seed_values(adapter)
        missing = [name for name in
                   contract_suite.SEED_REQUIRED["TrackerAdapter"]
                   if seeds.get(name) in (None, "", [], {})]
        self.assertEqual(missing, [])
        contract_suite.check_method_set(self, "TrackerAdapter", adapter)
        contract_suite.check_documented_refusals(self, "TrackerAdapter",
                                                 adapter, expect="implemented")
        contract_suite.check_return_types(self, "TrackerAdapter", adapter,
                                          expect="implemented")
        for scenario in contract_suite.SCENARIOS:
            if scenario.interface != "TrackerAdapter":
                continue
            if scenario.name in self.UNREACHABLE:
                continue
            with self.subTest(scenario=scenario.name):
                fresh = contract_suite._fresh(None, self.adapter,
                                              "TrackerAdapter")
                try:
                    contract_suite._require_seeds(fresh, "TrackerAdapter")
                    scenario.run(fresh)
                except contract_suite.ContractError as exc:
                    self.fail(str(exc))
                except contract_suite.SkipCall as exc:
                    self.fail("a seed is missing: %s" % (exc,))

    def test_the_tracker_conditions_are_read_as_far_as_rest_goes(self):
        """CFG-2 over REST: the done category is stated, owner_only cannot be.

        Get all statuses (`GET /status`) states each status's category, so
        `done_statuses` is real. There is no REST v3 resource for a workflow
        condition — who may transition a status is not exposed — so
        `owner_only:<status>` is `unknown`, and the suite's demand that it be
        `present` is a demand Jira cannot meet over REST. The difference is the
        documentation's: the read is honest, the suite's scenario is not
        reachable on a real Jira, and it runs on the fake world instead
        (`core/tests/test_adapter_doubles.py`).
        """
        adapter = self.adapter()
        stated = {one.name: one.state for one in adapter.read_settings()}
        self.assertEqual(stated.get("done_statuses"), "present", stated)
        self.assertEqual(stated.get("owner_only:DONE"), "unknown", stated)

    def test_a_link_to_an_issue_the_credential_cannot_see_is_not_readable(self):
        """The limit: REST filters the link out, so [] is not "no blocker".

        Issue links are filtered by the linked issue's permission: a ticket whose
        blocker is invisible reads with `issuelinks: []`, and an empty list is
        indistinguishable from "no blocker". The adapter can only say what it
        sees — the readiness check reads "no dependencies" for it — and that is
        the documented limit, named here rather than papered over by a refusal
        the platform never sends.
        """
        adapter = self.adapter()
        view = adapter.read_ticket("PROJ-12")
        self.assertEqual(tuple(view.dependencies), ())
        self.assertEqual(self.call(self.double(), path="/issue/PROJ-12")[1]
                         ["fields"]["issuelinks"], [])

    def test_a_comment_is_the_owners_by_account_id(self):
        """The owner channel compares account ids; the double carries them."""
        adapter = self.adapter()
        rows = adapter.read_comments("PROJ-1")
        self.assertTrue(rows)
        self.assertEqual(rows[0].author_id, "agent")


if __name__ == "__main__":
    unittest.main()
