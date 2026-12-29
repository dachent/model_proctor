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
import os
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
        self.assertEqual(body["accountId"], "harness-bot")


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
            double, "PUT", "/issue/PROJ-1",
            body={"fields": {"customfield_10001": "x"}})
        self.assertEqual(status, 409)

    def test_a_good_write_is_204_and_reads_back(self):
        double = self.double()
        status, _body, _reply = self.call(
            double, "PUT", "/issue/PROJ-1",
            body={"fields": {"customfield_10001": "v1"}})
        self.assertEqual(status, 204)
        _status, body, _reply = self.call(double, path="/issue/PROJ-1")
        self.assertEqual(body["fields"]["customfield_10001"], "v1")
        # and the display name is not a key of `fields` (the id is)
        status, body, _reply = self.call(
            double, "PUT", "/issue/PROJ-1",
            body={"fields": {"assignment": "v2"}})
        self.assertEqual(status, 400)
        self.assertIn("unknown", body["errors"]["assignment"])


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
        self.assertEqual(row["author"]["accountId"], "harness-bot")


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
        self.assertEqual(page["values"][0]["author"]["accountId"], "harness-bot")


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
            transport=double, site=self.SITE,
            account="harness-bot@example.invalid",
            credential=lambda: "token", project="PROJ", owner="agent",
            owner_account="agent", seed=seeds)

    #: Nothing is skipped: every TrackerAdapter scenario runs over this double.
    UNREACHABLE = ()

    def test_the_frozen_suite_is_green_on_jira_over_the_double(self):
        """TRK-2#0: the TrackerAdapter contract, implemented mode, no skip.

        Method set, documented refusals, return types and every scenario but the
        tracker conditions, which the adapter does not read yet (the node below
        shows REST does state them). Each scenario gets a fresh adapter and its
        own seeds, as the suite's own loop does.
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
        """CFG-2 over REST: the done category and the owner rule are both read.

        `GET /project/{key}/statuses` states each of the project's statuses and
        its category, so `done_statuses` is real. Who may make a transition is
        REST v3 too: `GET /workflows/search?expand=values.transitions` carries
        each transition's condition group, and `system:restrict-issue-transition`
        names the accounts, roles, groups and permissions it allows
        (`SettingsScenes` proves the four scenes at the seam). The world's
        transitions into DONE are each one user rule naming the credential's own
        account, so `owner_only:DONE` is `present`.

        Red on r23's adapter: it maps a workflow's statuses by an `id` key that
        `WorkflowReferenceStatus` does not have (the references resolve through
        the response's top-level `JiraWorkflowStatus` list) and filters
        workflows by `projects`/`isDefault`, which `JiraWorkflow` does not
        document either — so the answer is `unknown`, and this node says so.
        """
        adapter = self.adapter()
        stated = {one.name: one.state for one in adapter.read_settings()}
        self.assertEqual(stated.get("done_statuses"), "present", stated)
        self.assertEqual(stated.get("owner_only:DONE"), "present", stated)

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


def owner_only(group, owner):
    """The reading of a condition group: exactly one account, no other right.

    `system:restrict-issue-transition` with `accountIds` naming only the
    credential's own account, `ALL`, and no role/group/permission rule: that is
    "only the owner may make this transition". Anything more is not.
    """
    if not group or group.get("operation") != "ALL":
        return False
    rules = group.get("conditions") or []
    if len(rules) != 1 or group.get("conditionGroups"):
        return False
    rule = rules[0]
    if rule.get("ruleKey") != "system:restrict-issue-transition":
        return False
    parameters = rule.get("parameters") or {}

    def listed(name):
        return [one.strip() for one in str(parameters.get(name) or "").split(",")
                if one.strip()]

    return (listed("accountIds") == [owner]
            and not listed("roleIds") and not listed("groupIds")
            and not listed("permissionKeys"))


class EditMeta(Base):
    """GET /issue/{key}/editmeta and the shape rules of PUT /issue/{key}."""

    TEXTAREA = {"type": "string",
                "custom": "com.atlassian.jira.plugin.system.customfieldtypes:"
                          "textarea"}

    def world(self, **over):
        world = jira_double.suite_world()
        world["fields"]["notes"] = {"id": "customfield_10010", "writable": True,
                                    "schema": dict(self.TEXTAREA)}
        world.update(over)
        return world

    def test_editmeta_states_each_fields_key_name_and_schema(self):
        double = jira_double.JiraHttpDouble(self.world(),
                                            site="acme.atlassian.net")
        status, body, _reply = self.call(double, path="/issue/PROJ-1/editmeta")
        self.assertEqual(status, 200)
        description = body["fields"]["description"]
        for required in ("key", "name", "operations", "required", "schema"):
            self.assertIn(required, description)
        self.assertEqual(description["schema"],
                         {"type": "string", "system": "description"})
        self.assertTrue(body["fields"]["notes"]["schema"]["custom"]
                        .endswith(":textarea"))

    def test_a_plain_string_for_description_is_400(self):
        status, body, _reply = self.call(
            jira_double.JiraHttpDouble(self.world(), site="acme.atlassian.net"),
            "PUT", "/issue/PROJ-1",
            body={"fields": {"description": "a sentence, not a document"}})
        self.assertEqual(status, 400)
        self.assertIn("Atlassian Document Format", body["errors"]["description"])

    def test_adf_for_description_is_204_zero_bytes_and_reads_back(self):
        double = jira_double.JiraHttpDouble(self.world(),
                                            site="acme.atlassian.net")
        document = jira_double.adf("the text as a document")
        status, _body, reply = self.call(
            double, "PUT", "/issue/PROJ-1",
            body={"fields": {"description": document}})
        self.assertEqual(status, 204)
        self.assertEqual(reply.body, b"")
        _status, issue, _reply = self.call(double, path="/issue/PROJ-1")
        self.assertEqual(jira_double.text_of(issue["fields"]["description"]),
                         "the text as a document")

    def test_a_textarea_takes_a_document_and_refuses_a_string(self):
        double = jira_double.JiraHttpDouble(self.world(),
                                            site="acme.atlassian.net")
        status, body, _reply = self.call(
            double, "PUT", "/issue/PROJ-1",
            body={"fields": {"customfield_10010": "a string"}})
        self.assertEqual(status, 400)
        self.assertIn("Atlassian Document Format",
                      body["errors"]["customfield_10010"])
        status, _body, reply = self.call(
            double, "PUT", "/issue/PROJ-1",
            body={"fields": {"customfield_10010":
                             jira_double.adf("in the textarea")}})
        self.assertEqual(status, 204)
        self.assertEqual(reply.body, b"")

    def test_a_single_line_textfield_refuses_a_document(self):
        double = jira_double.JiraHttpDouble(self.world(),
                                            site="acme.atlassian.net")
        status, body, _reply = self.call(
            double, "PUT", "/issue/PROJ-1",
            body={"fields": {"customfield_10001":
                             jira_double.adf("in a textfield")}})
        self.assertEqual(status, 400)
        self.assertIn("does not handle ADF", body["errors"]["customfield_10001"])
        status, _body, reply = self.call(
            double, "PUT", "/issue/PROJ-1",
            body={"fields": {"customfield_10001": "a plain string"}})
        self.assertEqual(status, 204)
        self.assertEqual(reply.body, b"")


class RealWords(Base):
    """The statuses' real words, several transitions to Done, the project list."""

    def double(self, **over):
        return jira_double.JiraHttpDouble(jira_double.condition_world(**over),
                                          site="acme.atlassian.net")

    def test_status_is_the_whole_site_other_projects_included(self):
        status, rows, _reply = self.call(self.double(), path="/status")
        self.assertEqual(status, 200)
        names = [one["name"] for one in rows]
        self.assertIn("Waiting for Support", names)
        done = [one["name"] for one in rows
                if one["statusCategory"]["key"] == "done"]
        self.assertEqual(done, ["Done"])

    def test_the_projects_own_list_is_narrower_than_the_site(self):
        status, rows, _reply = self.call(self.double(),
                                         path="/project/PROJ/statuses")
        self.assertEqual(status, 200)
        self.assertEqual([one["name"] for one in rows], ["Task"])
        names = [one["name"] for one in rows[0]["statuses"]]
        self.assertEqual(names, ["To Do", "In Progress", "Done"])
        self.assertNotIn("Waiting for Support", names)
        status, _body, _reply = self.call(self.double(),
                                          path="/project/NOPE/statuses")
        self.assertEqual(status, 404)

    def test_two_transitions_lead_to_done_and_one_needs_a_resolution(self):
        double = self.double()
        _status, body, _reply = self.call(
            double, path="/issue/PROJ-1/transitions?expand=transitions.fields")
        done = [one for one in body["transitions"]
                if one["to"]["name"] == "Done"]
        self.assertEqual(sorted(one["id"] for one in done), ["31", "32"])
        needs = [one for one in done if one["id"] == "32"][0]
        self.assertTrue(needs["fields"]["resolution"]["required"])
        status, body, _reply = self.call(
            double, "POST", "/issue/PROJ-1/transitions",
            body={"transition": {"id": "32"}})
        self.assertEqual(status, 400)
        self.assertIn("resolution", body["errorMessages"][0])
        status, _body, _reply = self.call(
            double, "POST", "/issue/PROJ-1/transitions",
            body={"transition": {"id": "32"},
                  "fields": {"resolution": {"name": "Done"}}})
        self.assertEqual(status, 204)
        _status, issue, _reply = self.call(double, path="/issue/PROJ-1")
        self.assertEqual(issue["fields"]["status"]["name"], "Done")


class WorkflowRules(Base):
    """GET /workflows/search, in the documented shape and its own refusals."""

    def double(self, **over):
        return jira_double.JiraHttpDouble(jira_double.condition_world(**over),
                                          site="acme.atlassian.net")

    def test_the_top_level_statuses_carry_ids_and_the_workflows_references(self):
        status, body, _reply = self.call(
            self.double(), path="/workflows/search?expand=values.transitions")
        self.assertEqual(status, 200)
        top = {one["name"]: one for one in body["statuses"]}
        self.assertEqual(top["Done"]["id"], "4")
        self.assertEqual(top["Done"]["statusReference"], "4")
        workflow = body["values"][0]
        self.assertEqual(workflow["statuses"],
                         [{"statusReference": "1"},
                          {"statusReference": "3"},
                          {"statusReference": "4"}])
        for one in workflow["statuses"]:
            self.assertNotIn("id", one)
        done = [one for one in workflow["transitions"]
                if one["id"] == "31"][0]
        self.assertEqual(done["toStatusReference"], "4")
        self.assertIn("id", done)

    def test_the_transitions_come_only_with_the_expand(self):
        _status, body, _reply = self.call(self.double(),
                                          path="/workflows/search")
        self.assertNotIn("transitions", body["values"][0])
        _status, body, _reply = self.call(
            self.double(), path="/workflows/search?expand=values.transitions")
        self.assertIn("transitions", body["values"][0])

    def test_the_condition_is_the_documented_rule_with_its_parameters(self):
        _status, body, _reply = self.call(
            self.double(), path="/workflows/search?expand=values.transitions")
        done = [one for one in body["values"][0]["transitions"]
                if one["id"] == "31"][0]
        group = done["conditions"]
        self.assertEqual(group["operation"], "ALL")
        rule = group["conditions"][0]
        self.assertEqual(rule["ruleKey"], "system:restrict-issue-transition")
        self.assertEqual(rule["parameters"], {"accountIds": "agent"})
        second = [one for one in body["values"][0]["transitions"]
                  if one["id"] == "32"][0]
        self.assertEqual(
            second["conditions"]["conditions"][0]["parameters"],
            {"permissionKeys": "TRANSITION_ISSUES"})

    def test_a_credential_without_administration_is_403(self):
        status, body, _reply = self.call(
            self.double(can_administer=False), path="/workflows/search")
        self.assertEqual(status, 403)
        self.assertIn("administer", body["errorMessages"][0])


class SettingsScenes(Base):
    """Who may finish a ticket: the scenes the settings read must tell apart."""

    OWNER = "agent"

    def group(self, **over):
        double = jira_double.JiraHttpDouble(jira_double.condition_world(**over),
                                            site="acme.atlassian.net")
        _status, body, _reply = self.call(
            double, path="/workflows/search?expand=values.transitions")
        done = [one for one in body["values"][0]["transitions"]
                if one["id"] == "31"][0]
        return done["conditions"]

    def test_the_owner_alone_is_owner_only(self):
        self.assertTrue(owner_only(self.group(), self.OWNER))

    def test_the_owner_and_the_harness_account_is_not_owner_only(self):
        self.assertFalse(owner_only(
            self.group(account_ids=("agent", "harness")), self.OWNER))

    def test_a_role_is_a_right_but_not_an_account(self):
        group = self.group(account_ids=(), role_ids=("Administrators",))
        self.assertFalse(owner_only(group, self.OWNER))
        self.assertEqual(group["conditions"][0]["parameters"]["roleIds"],
                         "Administrators")

    def test_operation_any_or_a_nested_group_is_not_the_single_rule(self):
        self.assertFalse(owner_only(self.group(operation="ANY"), self.OWNER))
        nested = {"operation": "ALL",
                  "conditions": [{"id": "cond-9",
                                  "ruleKey": "system:view-workflow",
                                  "parameters": {}}]}
        self.assertFalse(owner_only(self.group(second=nested), self.OWNER))


class RuleSummary(Base):
    """GET /workflow/rule/config — the documented paged rule list, no cursor."""

    def world(self, workflows=2):
        world = jira_double.condition_world()
        extra = []
        for index in range(2, workflows + 1):
            extra.append({"workflow": "Workflow %d" % index,
                          "conditions": [{
                              "id": "rule-%d" % index,
                              "key": "system:restrict-issue-transition",
                              "configuration": {"value": "{}"}}]})
        world["rule_config"] = world["rule_config"] + extra
        return world

    def test_the_list_pages_by_start_at_with_the_next_page_url(self):
        double = jira_double.JiraHttpDouble(self.world(),
                                            site="acme.atlassian.net", page=1)
        status, first, _reply = self.call(double, path="/workflow/rule/config")
        self.assertEqual(status, 200)
        self.assertEqual(first["startAt"], 0)
        self.assertEqual(first["total"], 2)
        self.assertFalse(first["isLast"])
        self.assertIn("startAt=1", first["nextPage"])
        self.assertEqual(first["values"][0]["workflowId"],
                         {"name": "Software Simplified Workflow"})
        rule = first["values"][0]["conditions"][0]
        self.assertEqual(rule["key"], "system:restrict-issue-transition")
        self.assertIn("value", rule["configuration"])
        status, second, _reply = self.call(
            double, path="/workflow/rule/config?startAt=1")
        self.assertEqual(status, 200)
        self.assertTrue(second["isLast"])
        self.assertNotIn("nextPage", second)

    def test_an_undocumented_rule_resource_is_404(self):
        status, body, _reply = self.call(
            jira_double.JiraHttpDouble(self.world(), site="acme.atlassian.net"),
            path="/automation/rule/summary")
        self.assertEqual(status, 404)
        self.assertEqual(body["errorMessages"], ["no such endpoint"])


class OneGovernorTick(Base):
    """One shipped tick, end to end, over the Jira double's real words.

    `gov/tick.py`'s `Governor.run_tick()` is started as it ships and handed an
    `Adapters` tuple whose tracker is the product's `JiraTrackerAdapter` over
    this double — nothing is called in the adapter's place. The project declares
    the platform's own words (`tracker.statuses.done = ["Done"]`), and the board
    holds PROJ-1 in "To Do" and PROJ-3 in "Done": the tick's readiness must name
    PROJ-1 ready and PROJ-3 blocked by its state, the dispatch must stop at the
    boundary the fixture has no session host for, and the double must hold no
    write of the tick's at all.
    """

    def setUp(self):
        import types
        self.saved = {}
        self._saved_prefix = sys.pycache_prefix
        sys.pycache_prefix = None
        import gov_kit
        self.roots = gov_kit.Roots()
        wt = self.roots.tmp / "wt"
        wt.mkdir(parents=True, exist_ok=True)
        for name, value in (("BVH_PATH_WT", str(wt)),
                            ("PYTHONPYCACHEPREFIX", None)):
            self.saved[name] = os.environ.get(name)
            if value is None:
                os.environ.pop(name, None)
            else:
                os.environ[name] = value

    def tearDown(self):
        try:
            self.roots.close()
        finally:
            for name, value in self.saved.items():
                if value is None:
                    os.environ.pop(name, None)
                else:
                    os.environ[name] = value
            sys.pycache_prefix = self._saved_prefix

    def governor(self):
        import copy
        import gov_kit
        import adapters
        import tick
        import selftest_gate
        os.environ[selftest_gate.ENV] = jira_adapter.selftest_token()
        self.addCleanup(os.environ.pop, selftest_gate.ENV, None)
        self.roots.migrated_store()
        double = jira_double.JiraHttpDouble(
            jira_double.condition_world(), site="acme.atlassian.net")
        tracker = jira_adapter.JiraTrackerAdapter(
            transport=double, site="https://acme.atlassian.net",
            account="harness-bot@example.invalid", credential=lambda: "token",
            project="PROJ", owner="agent", owner_account="agent",
            done_statuses=["Done"])
        target = {"key": "t-1", "lane": "s3/lane-a", "repo": "example/name",
                  "tracker_ticket": "PROJ-1", "base_ref": "integration/s1",
                  "data_policy": {"scan": "secret-engine/v1", "fail_closed": True},
                  "selection": {"keys": ["PROJ-1", "PROJ-3"]}}
        project = copy.deepcopy(gov_kit.PROJECT)
        project["tracker"]["statuses"] = {"workable": ["To Do", "In Progress"],
                                          "done": ["Done"], "held": []}
        project["selection"] = {"keys": ["PROJ-1", "PROJ-3"]}
        config = self.roots.config(targets=[target], project=project)
        config["adapters"] = {"family": "kimi-code"}
        governor = tick.Governor(config, adapters=adapters.Adapters(
            family="jira-double", tracker=tracker, code_host=None,
            session_host=None))
        return governor, double, tracker

    def test_one_tick_reads_the_boards_words_and_writes_nothing(self):
        governor, double, tracker = self.governor()
        try:
            report = governor.run_tick()
        finally:
            governor.close()
        self.assertEqual(report.adapters["tracker"], "JiraTrackerAdapter")
        self.assertFalse(report.refused, report.refused)
        readiness = report.dispatch["readiness"]
        self.assertEqual([one["key"] for one in readiness["ready"]], ["PROJ-1"],
                         readiness)
        blocked = {one["key"]: one for one in readiness["blocked"]}
        self.assertEqual(blocked["PROJ-3"]["reason"], "state_not_workable")
        # the dispatch ends at the boundary this fixture has no session host for,
        # and names it -- a refusal on the governor's own path, not a crash
        self.assertEqual([one["target"] for one in report.dispatch["no_start"]],
                         ["t-1"])
        self.assertIn("no session adapter",
                      report.dispatch["no_start"][0]["detail"])
        # the board still says what it said, in its own word
        _status, issue, _reply = self.call(double, path="/issue/PROJ-3")
        self.assertEqual(issue["fields"]["status"]["name"], "Done")
        _status, issue, _reply = self.call(double, path="/issue/PROJ-1")
        self.assertEqual(issue["fields"]["status"]["name"], "To Do")
        self.assertEqual(tracker.read_ticket("PROJ-3").state, "Done")
        # a ticket the ledger holds no row for is NAMED, not paged (S3-O44,
        # the lead's r42 ruling): the owner would otherwise hear it every tick
        drift = report.closure_drift or {}
        rows = [one for one in drift.get("rows") or ()
                if one.get("ticket") == "PROJ-1"]
        self.assertTrue(rows, drift)
        self.assertIn(rows[0].get("kind"), ("no_ledger", "route_pending"), rows)
        # and the tick writes nothing at all to the board
        _status, page, _reply = self.call(double, path="/issue/PROJ-1/comment")
        self.assertEqual(page["total"], 0, page)
        _status, page, _reply = self.call(double, path="/issue/PROJ-3/comment")
        self.assertEqual(page["total"], 0, page)
        self.assertEqual([one for one in double.calls if one[0] != "GET"], [])

    def test_a_real_drift_is_one_page_and_the_next_tick_posts_none(self):
        """A ledger state the board's word contradicts: one page, then silence."""
        import ledger as ledger_module
        governor, double, _tracker = self.governor()
        try:
            conn = governor.store().connection()
            ledger = ledger_module.Ledger(conn=conn)
            ledger.create_ticket(conn, "PROJ-1", "an invented ticket",
                                 at="2026-12-29T00:00:00")
            for step in ("PLAN_PUBLISHED", "PLAN_VERIFIED", "CODING", "VERIFY",
                         "REVIEW", "INTEGRATE", "DONE"):
                ledger.advance_ticket(
                    conn, "PROJ-1", step,
                    ledger.current_revision(conn, "ticket", "PROJ-1"),
                    at="2026-12-29T00:00:00")
            report = governor.run_tick()
            after_first = [one for one in double._comment_rows.get("PROJ-1") or []
                           if "bvh:page:closure_drift"
                           in jira_double.text_of(one["body"])]
            again = governor.run_tick()
            after_second = [one for one in double._comment_rows.get("PROJ-1") or []
                            if "bvh:page:closure_drift"
                            in jira_double.text_of(one["body"])]
        finally:
            governor.close()
        self.assertFalse(report.refused, report.refused)
        drift = report.closure_drift or {}
        kinds = {one.get("kind") for one in drift.get("rows") or ()
                 if one.get("ticket") == "PROJ-1"}
        self.assertIn("closed_not_on_tracker", kinds, drift)
        # the drift raised two flags here (the ledger's DONE is a drift AND a
        # closed route): one page per new flag, each ADF, read from the
        # platform's side, each naming its reason and its own page key
        self.assertEqual(len(after_first), 2, after_first)
        rows = after_first
        for one in rows:
            self.assertEqual(one["body"]["type"], "doc")
        joined = "\n".join(jira_double.text_of(one["body"]) for one in rows)
        self.assertIn("closed_not_on_tracker", joined)
        self.assertIn("closed_route", joined)
        self.assertIn("bvh:page:closure_drift", joined)
        # the next tick reads the same board: unchanged, and no second drift
        # page (another condition of the same tick may page its own)
        self.assertEqual((again.closure_drift or {}).get("state"), "unchanged",
                         again.closure_drift)
        self.assertEqual(len(after_second), len(after_first), after_second)



class _LedgerBase(Base):
    """A control store, the gate, the writer and the double's real adapter."""

    def world(self, **over):
        world = jira_double.condition_world()
        world["tickets"]["PROJ-7"] = {"status": "In Progress"}
        world.update(over)
        return world

    def refused_by_the_version(self, call):
        """A send refused by the row's version: an outcome or a raised refusal."""
        try:
            out = call()
        except Exception as exc:                     # noqa: BLE001 - named below
            self.assertIn("duplicate_event", str(exc))
            return None
        self.assertFalse(out.confirmed, out)
        # the rule is "not confirmed, nothing sent": a named refusal or an
        # outcome, whichever side the writer states it on
        self.assertTrue(str(out.why or "").strip(), out)
        return out

    def restarted(self, roots, policy=None):
        """A writer whose clock is past the settle window (the retry's own)."""
        import lease_store
        import remote_writes
        import time as _time
        later = _time.time() + 3600
        return remote_writes.RemoteWriter(
            roots.db, lane="s3j/probe",
            policy=policy or {"scan": "secret-engine/v1", "fail_closed": False},
            repo="example/name", settle_seconds=30,
            sleep=lambda seconds: None,
            lease_store=lease_store.LeaseStore(
                roots.db, clock=lambda: remote_writes._iso(later)),
            clock=lambda: later)

    def project(self, owner_comment=None):
        import gov_kit
        import grant_register
        import ledger as ledger_module
        import lease_store
        import outbound_gate
        import remote_writes
        import selftest_gate
        os.environ[selftest_gate.ENV] = jira_adapter.selftest_token()
        self.addCleanup(os.environ.pop, selftest_gate.ENV, None)
        roots = gov_kit.Roots()
        self.addCleanup(roots.close)
        conn = roots.migrated_store()
        world = self.world()
        if owner_comment is not None:
            world["tickets"]["PROJ-7"]["comments"] = [owner_comment]
        double = jira_double.JiraHttpDouble(world, site="acme.atlassian.net")
        adapter = jira_adapter.JiraTrackerAdapter(
            transport=double, site="https://acme.atlassian.net",
            account="harness-bot@example.invalid", credential=lambda: "token",
            project="PROJ", owner="agent", owner_account="agent",
            done_statuses=["Done"])
        policy = {"scan": "secret-engine/v1", "fail_closed": False}
        gate = outbound_gate.OutboundGate(conn=conn, lane="s3j/probe",
                                          policy=policy)
        ledger = ledger_module.Ledger(conn=conn)
        register = grant_register.AuthorityRegister(ledger)
        leases = lease_store.LeaseStore(roots.db)
        writer = remote_writes.RemoteWriter(
            roots.db, lane="s3j/probe", policy=policy, repo="example/name",
            settle_seconds=30, sleep=lambda seconds: None,
            lease_store=leases)
        self.addCleanup(writer.close)
        return roots, conn, double, gate, gate.gated_tracker(adapter), writer, register


class PageAboutTheSubject(_LedgerBase):
    """A page about PROJ-7 written on the page ticket (r25 1, r26's reading).

    `intent.target` is the page ticket and `ticket_key` is the subject: the
    target's own listing (the adapter's first line, read off the platform's body)
    confirms the write at the first send. The crash the r25 test was for is the
    real one below: a process killed after the POST and before the reply is
    recorded, restarted, reconciled once, one comment.
    """

    PAGE = "PROJ-1"
    SUBJECT = "PROJ-7"
    KEY = "bvh:page:s3j-page-1"
    BODY = "a page about PROJ-7, written on the page ticket"

    def test_the_reply_confirms_the_page_at_the_first_send(self):
        _roots, _conn, double, _gate, gated, writer, _register = self.project()
        out = writer.send(gated, self.call, kind="comment", target=self.PAGE,
                          body=self.BODY, key=self.KEY,
                          ticket_key=self.SUBJECT, ttl_seconds=60)
        self.assertTrue(out.sent)
        passed = [one for one in writer.intents() if one.key == self.KEY]
        self.assertEqual([one.state for one in passed], ["CONFIRMED"], passed)
        self.assertEqual(len(double._comment_rows.get(self.PAGE) or []), 1)
        self.assertEqual(double._comment_rows.get(self.SUBJECT) or [], [])

    def test_a_process_killed_after_the_post_leaves_one_page(self):
        """The process dies after the POST, before the reply is recorded."""
        import gov_kit
        import lease_store
        import outbound_gate
        import remote_writes
        import subprocess
        import time as _time
        roots = gov_kit.Roots()
        self.addCleanup(roots.close)
        conn = roots.migrated_store()
        platform = roots.tmp / "platform.json"
        world = roots.tmp / "world.json"
        world.write_text(json.dumps(self.world()), encoding="utf-8")
        done = subprocess.run(
            [sys.executable, str(Path(__file__).resolve()), "--crash-page",
             str(roots.db), str(platform), str(world)],
            capture_output=True, text=True, encoding="utf-8", timeout=180,
            cwd=str(roots.tmp), env=dict(os.environ, PYTHONIOENCODING="utf-8"))
        self.assertEqual(done.returncode, 9, done.stderr[-1200:])
        double = jira_double.FileDouble(
            platform, json.loads(world.read_text(encoding="utf-8")),
            site="acme.atlassian.net")
        first = double.snapshot()
        self.assertEqual(len(first["_comment_rows"].get(self.PAGE) or []), 1,
                         "the POST did not land")
        self.assertEqual(first["_comment_rows"].get(self.SUBJECT) or [], [])
        # the restart: the same store, the settle window passed (a moved clock)
        import selftest_gate
        os.environ[selftest_gate.ENV] = jira_adapter.selftest_token()
        self.addCleanup(os.environ.pop, selftest_gate.ENV, None)
        policy = {"scan": "secret-engine/v1", "fail_closed": False}
        gate = outbound_gate.OutboundGate(conn=conn, lane="s3j/probe",
                                          policy=policy)
        adapter = jira_adapter.JiraTrackerAdapter(
            transport=double, site="https://acme.atlassian.net",
            account="harness-bot@example.invalid", credential=lambda: "token",
            project="PROJ", owner="agent", owner_account="agent",
            done_statuses=["Done"])
        later = _time.time() + 3600
        writer = remote_writes.RemoteWriter(
            roots.db, lane="s3j/probe", policy=policy, repo="example/name",
            settle_seconds=30, sleep=lambda seconds: None,
            lease_store=lease_store.LeaseStore(
                roots.db, clock=lambda: remote_writes._iso(later)),
            clock=lambda: later)
        self.addCleanup(writer.close)
        outcomes = writer.reconcile(gate.gated_tracker(adapter))
        self.assertEqual(len(outcomes), 1, outcomes)
        passed = [one for one in writer.intents() if one.key == self.KEY]
        self.assertEqual([one.state for one in passed], ["CONFIRMED"],
                         "%r / %r" % (passed, [one.why for one in outcomes]))
        after = double.snapshot()
        self.assertEqual(len(after["_comment_rows"].get(self.PAGE) or []), 1,
                         "the page was written twice")

    @staticmethod
    def call(watched, intent_key):
        return watched.comment(PageAboutTheSubject.PAGE,
                               PageAboutTheSubject.BODY, intent_key)


def _crash_page(argv):
    """Run one page write and die after the POST, before the reply is recorded.

    The child's platform is the file the parent reads afterwards: the comment is
    on it, the store's row has the attempt and no result, exactly the state a
    kill inside the call leaves.
    """
    db, platform, world = argv
    import lease_store
    import outbound_gate
    import remote_writes
    import selftest_gate
    import state_schema
    os.environ[selftest_gate.ENV] = jira_adapter.selftest_token()
    double = jira_double.FileDouble(
        platform, json.loads(Path(world).read_text(encoding="utf-8")),
        site="acme.atlassian.net")
    policy = {"scan": "secret-engine/v1", "fail_closed": False}
    conn = state_schema.open_control(Path(db), create=False)
    gate = outbound_gate.OutboundGate(conn=conn, lane="s3j/probe",
                                      policy=policy)
    adapter = jira_adapter.JiraTrackerAdapter(
        transport=double, site="https://acme.atlassian.net",
        account="harness-bot@example.invalid", credential=lambda: "token",
        project="PROJ", owner="agent", owner_account="agent",
        done_statuses=["Done"])
    writer = remote_writes.RemoteWriter(
        Path(db), lane="s3j/probe", policy=policy, repo="example/name",
        settle_seconds=30, sleep=lambda seconds: None,
        lease_store=lease_store.LeaseStore(Path(db)))

    def call(watched, intent_key):
        try:
            watched.comment(PageAboutTheSubject.PAGE, PageAboutTheSubject.BODY,
                            intent_key)
        except BaseException:
            import traceback
            traceback.print_exc()
            os._exit(11)
        os._exit(9)          # the process dies: the reply is never recorded

    out = writer.send(gate.gated_tracker(adapter), call, kind="comment",
                      target=PageAboutTheSubject.PAGE,
                      body=PageAboutTheSubject.BODY,
                      key=PageAboutTheSubject.KEY,
                      ticket_key=PageAboutTheSubject.SUBJECT, ttl_seconds=60)
    sys.stderr.write("the send returned: %r\n" % (out,))
    os._exit(10)             # unreachable: the send dies inside the call


class ClosingToDone(_LedgerBase):
    """PROJ-7 closed to the platform's own word, through the shipped wrapper.

    The ask is the owner's DONE line (`done_ask.done_line`); the answer is a
    comment authored by the owner's accountId (`jira:comment:<id>`); the write is
    `TransitionWrapper.transition`, which goes through the writer's lookup, the
    adapter's transition, its read-back and the ledger's record. The platform
    calls its status "Done"; the harness state is "DONE" -- the one map the
    adapter owns (r25 2).
    """

    TICKET = "PROJ-7"
    RECORD = "abcdef012345"

    def close(self, wrapper, intent_key, state="DONE"):
        return wrapper.transition(self.TICKET, state, source_id="jira:comment:1000",
                                  intent_key=intent_key, ticket_key=self.TICKET,
                                  record_hash=self.RECORD)

    def wrapper(self, double, gated, writer, register):
        import transition_wrapper
        return transition_wrapper.TransitionWrapper(
            writer, gated, owner_account="agent", register=register)

    def restarted(self, roots, double, gated):
        """A writer whose clock is past the settle window (the retry's own)."""
        import lease_store
        import remote_writes
        import time as _time
        later = _time.time() + 3600
        return remote_writes.RemoteWriter(
            roots.db, lane="s3j/probe",
            policy={"scan": "secret-engine/v1", "fail_closed": False},
            repo="example/name", settle_seconds=30,
            sleep=lambda seconds: None,
            lease_store=lease_store.LeaseStore(
                roots.db, clock=lambda: remote_writes._iso(later)),
            clock=lambda: later)

    def test_the_close_lands_in_the_platforms_own_word(self):
        _roots, _conn, double, _gate, gated, writer, register = self.project(
            owner_comment={"body": "DONE %s %s" % (self.TICKET, self.RECORD),
                           "by": "agent"})
        wrapper = self.wrapper(double, gated, writer, register)
        out = self.close(wrapper, "bvh:close-1")
        self.assertTrue(out.confirmed,
                        "%s %s %s" % (out.state, out.code, out.why))
        self.assertEqual(out.observed, "Done")
        self.assertEqual(double.issues[self.TICKET]["fields"]["status"]["name"],
                         "Done")
        self.assertEqual(len(double._history_rows.get(self.TICKET) or []), 1)
        notes = [one for one in double._comment_rows.get(self.TICKET) or []
                 if "bvh:close-1" in jira_double.text_of(one["body"])]
        self.assertEqual(len(notes), 1)
        intents = [one for one in writer.intents() if one.key == "bvh:close-1"]
        self.assertEqual([one.state for one in intents], ["CONFIRMED"])

    def test_a_kill_before_the_transition_writes_it_once(self):
        roots, _conn, double, _gate, gated, writer, register = self.project(
            owner_comment={"body": "DONE %s %s" % (self.TICKET, self.RECORD),
                           "by": "agent"})
        double.transition_failures = 1
        wrapper = self.wrapper(double, gated, writer, register)
        first = self.close(wrapper, "bvh:close-2")
        self.assertEqual(double.issues[self.TICKET]["fields"]["status"]["name"],
                         "In Progress",
                         "%s %s %s" % (first.state, first.code, first.why))
        self.assertFalse(first.confirmed)
        double.advance()
        restart = self.restarted(roots, double, gated)
        self.addCleanup(restart.close)
        restart.reconcile(gated)
        again = self.close(self.wrapper(double, gated, restart, register),
                           "bvh:close-2")
        self.assertTrue(again.confirmed,
                        "%s %s %s" % (again.state, again.code, again.why))
        self.assertEqual(len(double._history_rows.get(self.TICKET) or []), 1)

    def test_a_kill_after_the_transition_does_not_move_it_twice(self):
        roots, _conn, double, _gate, gated, writer, register = self.project(
            owner_comment={"body": "DONE %s %s" % (self.TICKET, self.RECORD),
                           "by": "agent"})
        double.transition_drop = 1
        wrapper = self.wrapper(double, gated, writer, register)
        first = self.close(wrapper, "bvh:close-3")
        # the board moved, the caller never heard the answer -- and the record
        # settles from the board's own history: the write landed, once
        self.assertEqual(double.issues[self.TICKET]["fields"]["status"]["name"],
                         "Done",
                         "%s %s %s" % (first.state, first.code, first.why))
        self.assertEqual(len(double._history_rows.get(self.TICKET) or []), 1)
        double.advance()
        restart = self.restarted(roots, double, gated)
        self.addCleanup(restart.close)
        restart.reconcile(gated)
        # the record already knows the write landed: the retry is "already
        # confirmed" (nothing sent) or the version's refusal -- never a second
        # move
        try:
            again = self.close(self.wrapper(double, gated, restart, register),
                               "bvh:close-3")
        except Exception as exc:                    # noqa: BLE001 - named below
            self.assertIn("duplicate_event", str(exc))
        else:
            self.assertFalse(again.sent, again)
        self.assertEqual(len(double._history_rows.get(self.TICKET) or []), 1)



class ErrorText(Base):
    """A secret anywhere in the platform's error text is never quoted (r27 5).

    `errorMessages` is a list; the platform's second line may carry a secret. A
    refusal that reproduces any of the platform's text would put it in a log,
    a receipt and a page: the refusal's detail is the code and the call only.
    """

    def test_a_secret_on_the_second_line_is_not_quoted(self):
        import gov_kit  # noqa: F401  (the store's tables are the kit's)
        import selftest_gate
        os.environ[selftest_gate.ENV] = jira_adapter.selftest_token()
        self.addCleanup(os.environ.pop, selftest_gate.ENV, None)
        world = jira_double.condition_world()
        world["secret_in_error"] = True
        double = jira_double.JiraHttpDouble(world, site="acme.atlassian.net")
        adapter = jira_adapter.JiraTrackerAdapter(
            transport=double, site="https://acme.atlassian.net",
            account="harness-bot@example.invalid", credential=lambda: "token",
            project="PROJ", owner="agent", owner_account="agent")
        with self.assertRaises(Exception) as caught:
            adapter.read_ticket("PROJ-1")
        text = str(caught.exception)
        self.assertNotIn("EXAMPLE-NOT-A-REAL-SECRET", text)
        self.assertNotIn("token=", text)
        # the refusal names its own code and nothing of the platform's text
        self.assertIn("adapter_", text)


class AutomationScopes(Base):
    """Who a rule runs for (r28's ruling): a listing that was read is read whole.

    A `RuleSummary.ruleScopeARIs` that is no project ARI is a site-wide scope:
    the rule can act on this project, so an enabled one is not left out. Only a
    rule whose every scope is another project's is another project's -- and when
    that is the only rule, the listing WAS read completely, so "no enabled rule"
    is the answer (`present`), not doubt. The paging link is read with
    `urlsplit` whatever its shape: a link with no query part leaves the listing
    unread (`unknown`), and a relative link is followed to its page.
    """

    CLOUD = "cloud-1"
    #: over the endpoint's own default page size (100), so a link exists
    MANY = 101

    def adapter(self, rules, **over):
        import selftest_gate
        os.environ[selftest_gate.ENV] = jira_adapter.selftest_token()
        self.addCleanup(os.environ.pop, selftest_gate.ENV, None)
        world = jira_double.condition_world()
        world["automation_rules"] = rules
        world.update(over)
        double = jira_double.JiraHttpDouble(world, site="acme.atlassian.net")
        return jira_adapter.JiraTrackerAdapter(
            transport=double, site="https://acme.atlassian.net",
            account="harness-bot@example.invalid", credential=lambda: "token",
            project="PROJ", owner="agent", owner_account="agent",
            cloud_id=self.CLOUD, done_statuses=["Done"])

    @staticmethod
    def rule(index=1, state="ENABLED", scopes=()):
        return {"uuid": "rule-%d" % index, "name": "Rule %d" % index,
                "state": state, "ruleScopeARIs": list(scopes), "labels": [],
                "created": 1743568964.174, "updated": 1743568964.174,
                "authorAccountId": "harness-bot"}

    def many(self, last_state="DISABLED", last_scopes=()):
        """One full page of rules and a second one holding exactly the last."""
        rows = [self.rule(index, state="DISABLED") for index in range(1, self.MANY)]
        rows.append(self.rule(self.MANY, state=last_state,
                              scopes=last_scopes))
        return rows

    def setting(self, adapter):
        return {one.name: (one.state, one.value)
                for one in adapter.read_settings()}

    def test_a_site_wide_enabled_rule_is_not_another_projects(self):
        adapter = self.adapter([self.rule(
            scopes=["ari:cloud:jira:%s:jql" % self.CLOUD])])
        stated = self.setting(adapter)
        self.assertEqual(stated.get("transition_automations_off"),
                         ("absent", "1 enabled"), stated)

    def test_another_projects_rule_only_is_a_listing_that_was_read(self):
        # the lead's ruling (r40): read completely, no rule reaches this project
        # -- that IS the proof (present); the value text is the product's own
        adapter = self.adapter([self.rule(
            scopes=["ari:cloud:jira:%s:project/10002" % self.CLOUD])])
        stated = self.setting(adapter)
        self.assertEqual(stated.get("transition_automations_off"),
                         ("present", "no enabled rule"), stated)

    def test_a_next_link_without_a_query_part_is_unknown(self):
        adapter = self.adapter(self.many(last_state="ENABLED"),
                               automation_link_style="bare")
        stated = self.setting(adapter)
        self.assertEqual(stated.get("transition_automations_off"),
                         ("unknown", ""), stated)

    def test_a_relative_next_link_is_followed_to_its_page(self):
        adapter = self.adapter(self.many(last_state="ENABLED"),
                               automation_link_style="relative")
        stated = self.setting(adapter)
        # the enabled rule is on page two: following the link finds it
        self.assertEqual(stated.get("transition_automations_off"),
                         ("absent", "1 enabled"), stated)



class LateLanding(_LedgerBase):
    """A POST that lands after the client's timeout, with a sweep in between (r27 1).

    The settle window covers a request still under way, not only the lagging
    search: the client gave up at its timeout, the platform writes the comment a
    moment later. A sweep inside the window sees an honest "not there" and must
    send nothing -- an absence is final only after `settle_seconds`.
    """

    PAGE = "PROJ-1"
    SUBJECT = "PROJ-7"
    KEY = "bvh:page:s3j-late-1"
    BODY = "a page about PROJ-7 that lands late"

    def test_a_sweep_in_the_window_sends_nothing_and_the_late_post_is_one(self):
        import time as _time
        _roots, _conn, double, _gate, gated, writer, _register = self.project()

        def timeout(watched, intent_key):
            raise TimeoutError("the client gave up before the answer")

        writer.send(gated, timeout, kind="comment", target=self.PAGE,
                    body=self.BODY, key=self.KEY, ticket_key=self.SUBJECT,
                    ttl_seconds=60)
        writer.reconcile(gated)          # the sweep, inside the window
        self.assertEqual(len(double._comment_rows.get(self.PAGE) or []), 0,
                         "a sweep inside the settle window wrote the page")
        # the platform writes it, after the client's timeout
        gated.comment(self.PAGE, self.BODY, self.KEY)
        self.assertEqual(len(double._comment_rows.get(self.PAGE) or []), 1)
        # the window has passed: the sweep confirms, and writes no second one
        import lease_store
        import outbound_gate
        import remote_writes
        conn = _roots.migrated_store()
        policy = {"scan": "secret-engine/v1", "fail_closed": False}
        later = _time.time() + 3600
        second = remote_writes.RemoteWriter(
            _roots.db, lane="s3j/probe", policy=policy, repo="example/name",
            settle_seconds=30, sleep=lambda seconds: None,
            lease_store=lease_store.LeaseStore(
                _roots.db, clock=lambda: remote_writes._iso(later)),
            clock=lambda: later)
        self.addCleanup(second.close)
        second.reconcile(outbound_gate.OutboundGate(
            conn=conn, lane="s3j/probe", policy=policy).gated_tracker(
                jira_adapter.JiraTrackerAdapter(
                    transport=double, site="https://acme.atlassian.net",
                    account="harness-bot@example.invalid",
                    credential=lambda: "token", project="PROJ", owner="agent",
                    owner_account="agent", done_statuses=["Done"])))
        passed = [one for one in second.intents() if one.key == self.KEY]
        self.assertEqual([one.state for one in passed], ["CONFIRMED"], passed)
        self.assertEqual(len(double._comment_rows.get(self.PAGE) or []), 1,
                         "the page was written twice")


class OldMove(_LedgerBase):
    """Somebody else's Done is not ours (r28's ruling): the whole path.

    The adapter alone answers "already in the state asked" and claims nothing;
    the claim is the **writer's**, which knows when its attempt stood. PROJ-7
    stood on In Progress when the write was attempted; by settle time it reads
    Done, and the history shows the change was another account's. Nothing may be
    confirmed as ours, and nothing sent a second time.
    """

    TICKET = "PROJ-7"
    RECORD = "abcdef012345"

    def owner_comment(self):
        return {"body": "DONE %s %s" % (self.TICKET, self.RECORD),
                "by": "agent"}

    def close(self, wrapper, intent_key, state="DONE"):
        return wrapper.transition(self.TICKET, state,
                                  source_id="jira:comment:1000",
                                  intent_key=intent_key, ticket_key=self.TICKET,
                                  record_hash=self.RECORD)

    def test_somebody_elses_done_is_not_confirmed_as_ours(self):
        import transition_wrapper
        roots, _conn, double, _gate, gated, writer, register = self.project(
            owner_comment=self.owner_comment())
        double.transition_failures = 1          # the attempt wrote nothing
        wrapper = transition_wrapper.TransitionWrapper(
            writer, gated, owner_account="agent", register=register)
        first = self.close(wrapper, "bvh:old-move-1")
        self.assertFalse(first.confirmed, first)
        # somebody else moves it to Done after our attempt
        double.issues[self.TICKET]["fields"]["status"] = {"name": "Done"}
        double._history_rows.setdefault(self.TICKET, []).append(
            {"field": "status", "from": "In Progress", "to": "Done",
             "by": "agent", "at": "2026-12-29T00:00:01"})
        double.advance()
        import lease_store
        import remote_writes
        import time as _time
        later = _time.time() + 3600
        restart = remote_writes.RemoteWriter(
            roots.db, lane="s3j/probe",
            policy={"scan": "secret-engine/v1", "fail_closed": False},
            repo="example/name", settle_seconds=30,
            sleep=lambda seconds: None,
            lease_store=lease_store.LeaseStore(
                roots.db, clock=lambda: remote_writes._iso(later)),
            clock=lambda: later)
        self.addCleanup(restart.close)
        restart.reconcile(gated)
        self.refused_by_the_version(
            lambda: self.close(transition_wrapper.TransitionWrapper(
                restart, gated, owner_account="agent", register=register),
                "bvh:old-move-1"))
        moves = [one for one in double._history_rows.get(self.TICKET) or []
                 if one.get("by") == "harness-bot"]
        self.assertEqual(len(moves), 0, moves)


class ClosedReopened(_LedgerBase):
    """Closed by us, reopened, closed again: the second close moves it (r28 a)."""

    TICKET = "PROJ-7"
    RECORD = "abcdef012345"

    def test_a_ticket_we_closed_once_and_somebody_reopened_moves_again(self):
        import transition_wrapper
        _roots, _conn, double, _gate, gated, writer, register = self.project(
            owner_comment={"body": "DONE %s %s" % (self.TICKET, self.RECORD),
                           "by": "agent"})
        double._history_rows[self.TICKET] = [
            {"field": "status", "from": "In Progress", "to": "Done",
             "by": "harness-bot"},
            {"field": "status", "from": "Done", "to": "In Progress",
             "by": "agent"}]
        wrapper = transition_wrapper.TransitionWrapper(
            writer, gated, owner_account="agent", register=register)
        out = wrapper.transition(self.TICKET, "DONE",
                                 source_id="jira:comment:1000",
                                 intent_key="bvh:reclose-1",
                                 ticket_key=self.TICKET, record_hash=self.RECORD)
        self.assertTrue(out.confirmed, "%s %s %s" % (out.state, out.code,
                                                     out.why))
        moves = [one for one in double._history_rows.get(self.TICKET) or []
                 if one.get("by") == "harness-bot"]
        self.assertEqual(len(moves), 2, moves)
        self.assertEqual(double.issues[self.TICKET]["fields"]["status"]["name"],
                         "Done")


class LandedNotePending(_LedgerBase):
    """Our move landed, the note never was, nobody touched it (r41).

    The store holds the attempt and no result; the ticket reads the state the
    intent meant; the history shows our move from the word the intent stood on.
    The next start CONFIRMS the write and posts exactly one note -- once, not on
    every tick.
    """

    TICKET = "PROJ-7"
    KEY = "bvh:close-note-pending-1"
    BODY = "DONE"

    def test_the_next_start_confirms_and_posts_one_note(self):
        import time as _time
        roots, _conn, double, _gate, gated, writer, _register = self.project()

        def timeout(watched, intent_key):
            raise TimeoutError("the process died after the move")

        writer.send(gated, timeout, kind="status_write", target=self.TICKET,
                    body=self.BODY, key=self.KEY, ticket_key=self.TICKET,
                    ttl_seconds=60, expected_version="")
        # the move landed before the process died; nobody touched it since
        after = _time.strftime("%Y-%m-%dT%H:%M:%S",
                               _time.gmtime(_time.time() + 1))
        double.issues[self.TICKET]["fields"]["status"] = {"name": "Done"}
        double._history_rows[self.TICKET] = [
            {"field": "status", "from": "In Progress", "to": "Done",
             "by": "harness-bot", "at": after}]
        double.advance()
        restart = self.restarted(roots)
        self.addCleanup(restart.close)
        outcomes = restart.reconcile(gated)
        self.assertEqual(len(outcomes), 1, outcomes)
        passed = [one for one in restart.intents() if one.key == self.KEY]
        self.assertEqual([one.state for one in passed], ["CONFIRMED"],
                         "%r / %r" % (passed, [one.why for one in outcomes]))
        notes = [one for one in double._comment_rows.get(self.TICKET) or []
                 if self.KEY in jira_double.text_of(one["body"])]
        self.assertEqual(len(notes), 1, notes)
        self.assertEqual(len(double._history_rows.get(self.TICKET) or []), 1)


class LandedNoteLost(_LedgerBase):
    """Our move landed, its note was lost, a person reopened: nothing sent (r28 b).

    The store holds the attempt and no result. The ticket stands on the state the
    intent expected (In Progress) because a person reopened it after our move;
    the history shows our move to Done **since the attempt**, so the write landed
    and was moved on -- a restart must send nothing and say so.
    """

    TICKET = "PROJ-7"
    KEY = "bvh:close-lost-note-1"
    BODY = "DONE"

    def test_a_lost_note_and_a_reopen_send_nothing(self):
        import time as _time
        roots, _conn, double, _gate, gated, writer, _register = self.project()

        def timeout(watched, intent_key):
            raise TimeoutError("the client gave up before the answer")

        writer.send(gated, timeout, kind="status_write", target=self.TICKET,
                    body=self.BODY, key=self.KEY, ticket_key=self.TICKET,
                    ttl_seconds=60, expected_version="")
        # our move landed (the platform shows it after the attempt), the note was
        # never written, and a person opened the ticket again
        after = _time.strftime("%Y-%m-%dT%H:%M:%S", _time.gmtime(_time.time() + 1))
        double.issues[self.TICKET]["fields"]["status"] = {"name": "In Progress"}
        double._history_rows[self.TICKET] = [
            {"field": "status", "from": "In Progress", "to": "Done",
             "by": "harness-bot", "at": after},
            {"field": "status", "from": "Done", "to": "In Progress",
             "by": "agent", "at": after}]
        double.advance()
        import lease_store
        import remote_writes
        later = _time.time() + 3600
        restart = remote_writes.RemoteWriter(
            roots.db, lane="s3j/probe",
            policy={"scan": "secret-engine/v1", "fail_closed": False},
            repo="example/name", settle_seconds=30,
            sleep=lambda seconds: None,
            lease_store=lease_store.LeaseStore(
                roots.db, clock=lambda: remote_writes._iso(later)),
            clock=lambda: later)
        self.addCleanup(restart.close)
        before = len(double._history_rows.get(self.TICKET) or [])
        outcomes = restart.reconcile(gated)
        self.assertEqual(len(outcomes), 1, outcomes)
        self.assertEqual(len(double._history_rows.get(self.TICKET) or []), before,
                         "a transition was sent after the move had landed")
        self.assertEqual(double.issues[self.TICKET]["fields"]["status"]["name"],
                         "In Progress")
        # the move landed and a person moved it on: said so, never sent again
        self.assertIn("moved", str(outcomes[0].why or "").lower(),
                      outcomes[0])
        self.assertFalse(outcomes[0].sent, outcomes[0])


class HeldByAPerson(_LedgerBase):
    """A person moved the ticket to HELD while our close was open (r29 2).

    Our attempt wrote nothing; a person put PROJ-7 on HELD; the restart's retry
    must send nothing -- `expected_version` is the state the intent stood on, and
    a state a person chose is not ours to move. Today the absence rule reads a
    ticket in neither the old nor the intended state as absent, and a later send
    moves it out of HELD.
    """

    TICKET = "PROJ-7"
    RECORD = "abcdef012345"

    def world(self, **over):
        world = super().world(**over)
        world["statuses"].append({"id": "5", "name": "HELD",
                                  "category": "indeterminate"})
        world["projects"]["PROJ"]["issue_types"][0]["statuses"].append(
            {"id": "5", "name": "HELD",
             "statusCategory": {"key": "indeterminate"}})
        world["workflow_statuses"].append(
            {"id": "5", "name": "HELD", "reference": "5",
             "category": "indeterminate"})
        world["workflows"][0]["statuses"].append({"reference": "5"})
        world.setdefault("transitions", {}).setdefault("HELD", [])
        return world

    def close(self, wrapper, intent_key):
        return wrapper.transition(self.TICKET, "DONE",
                                  source_id="jira:comment:1000",
                                  intent_key=intent_key, ticket_key=self.TICKET,
                                  record_hash=self.RECORD)

    def test_a_state_a_person_chose_is_never_moved_by_us(self):
        import transition_wrapper
        roots, _conn, double, _gate, gated, writer, register = self.project(
            owner_comment={"body": "DONE %s %s" % (self.TICKET, self.RECORD),
                           "by": "agent"})
        double.transition_failures = 1          # our attempt wrote nothing
        wrapper = transition_wrapper.TransitionWrapper(
            writer, gated, owner_account="agent", register=register)
        first = self.close(wrapper, "bvh:held-1")
        self.assertFalse(first.confirmed, first)
        # a person moves it to HELD while our close is open
        double.issues[self.TICKET]["fields"]["status"] = {"name": "HELD"}
        double._history_rows.setdefault(self.TICKET, []).append(
            {"field": "status", "from": "In Progress", "to": "HELD",
             "by": "agent"})
        double.advance()
        writes = lambda: [one for one in double.calls if one[0] == "POST"
                          and "transitions" in one[1]]
        before = len(writes())
        restart = self.restarted(roots)
        self.addCleanup(restart.close)
        restart.reconcile(gated)
        self.refused_by_the_version(
            lambda: self.close(transition_wrapper.TransitionWrapper(
                restart, gated, owner_account="agent", register=register),
                "bvh:held-1"))
        self.assertEqual(len(writes()), before,
                         "the ticket was moved out of HELD by our retry")
        self.assertEqual(double.issues[self.TICKET]["fields"]["status"]["name"],
                         "HELD")



class Unparseable201(_LedgerBase):
    """A 201 whose body is lost: the comment stands, one comment (third-s4h 1).

    The file states 201 with the created comment; `_request` treats a 2xx with no
    JSON as a refusal, so the id is lost. `submit`'s own words are: "This
    operation does not provide immediate search after write consistency" -- the
    settle must read the **target's comments**, find the key, and confirm once.
    """

    PAGE = "PROJ-1"
    SUBJECT = "PROJ-7"
    KEY = "bvh:page:s3j-201-1"
    BODY = "a page whose 201 body was stripped"

    def test_the_comment_stands_and_settles_to_one(self):
        import time as _time
        roots, _conn, double, _gate, gated, writer, _register = self.project()
        double.comment_unparsable_201 = True
        double.snapshot()               # the knob is inside the answer path

        def call(watched, intent_key):
            return watched.comment(self.PAGE, self.BODY, intent_key)

        first = writer.send(gated, call, kind="comment", target=self.PAGE,
                            body=self.BODY, key=self.KEY,
                            ticket_key=self.SUBJECT, ttl_seconds=60)
        self.assertEqual(len(double._comment_rows.get(self.PAGE) or []), 1,
                         "the comment did not land")
        # the 201's id is lost; the target's own listing finds the key, so the
        # send settles there and the write is one comment
        passed = [one for one in writer.intents() if one.key == self.KEY]
        self.assertEqual([one.state for one in passed], ["CONFIRMED"], passed)
        self.assertEqual(len(double._comment_rows.get(self.PAGE) or []), 1,
                         "the write was sent twice")


class DocumentedStatuses(Base):
    """The statuses the file states and the adapter did not (third-s4h's table).

    A moved issue answers **200 with the found issue's key** ("a 302 or other
    redirect is not returned"); an archived project answers **400** with
    `errorMessages`; a write too large is **413**; a configuration problem is
    **422**. Each is the platform's own word and must be a named refusal, not a
    generic one.
    """

    def adapter(self, **over):
        import selftest_gate
        os.environ[selftest_gate.ENV] = jira_adapter.selftest_token()
        self.addCleanup(os.environ.pop, selftest_gate.ENV, None)
        world = jira_double.condition_world()
        world["tickets"]["PROJ-9"] = {"status": "In Progress"}
        world.update(over)
        double = jira_double.JiraHttpDouble(world, site="acme.atlassian.net")
        return double, jira_adapter.JiraTrackerAdapter(
            transport=double, site="https://acme.atlassian.net",
            account="harness-bot@example.invalid", credential=lambda: "token",
            project="PROJ", owner="agent", owner_account="agent",
            done_statuses=["Done"])

    def test_a_moved_issue_is_refused_with_both_keys(self):
        # ruling r25 (6b): the moved ticket may be in another project, so the
        # read is refused (request_not_bound) naming the old and the found key,
        # and nothing is written to either ticket
        double, adapter = self.adapter(moved={"PROJ-8": "PROJ-9"})
        with self.assertRaises(Exception) as caught:
            adapter.read_ticket("PROJ-8")
        text = str(caught.exception)
        self.assertIn("request_not_bound", text)
        self.assertIn("PROJ-8", text)
        self.assertIn("PROJ-9", text)
        writes = [one for one in double.calls if one[0] != "GET"]
        self.assertEqual(writes, [])

    def test_an_archived_project_is_400_with_the_platforms_message(self):
        double, adapter = self.adapter(archived_projects=["PROJ"])
        with self.assertRaises(Exception) as caught:
            adapter.comment("PROJ-1", "a body", "bvh:archived-1")
        self.assertIn("archived", str(caught.exception).lower())

    def test_a_too_large_comment_is_named_413(self):
        double, adapter = self.adapter(payload_limit=50)
        with self.assertRaises(Exception) as caught:
            adapter.comment("PROJ-1", "x" * 400, "bvh:too-large-1")
        self.assertIn("413", str(caught.exception))

    def test_a_configuration_problem_is_named_422(self):
        double, adapter = self.adapter(transition_config_error=True)
        with self.assertRaises(Exception) as caught:
            adapter.transition("PROJ-1", "DONE", "jira:comment:1000",
                               "bvh:config-422-1")
        self.assertIn("422", str(caught.exception))


class RestrictedAnswer(Base):
    """A restricted comment is readable, and the ask says how to answer (r25 6a)."""

    def test_the_ask_says_answer_in_a_normal_comment(self):
        import types
        import done_ask
        record = types.SimpleNamespace(record_hash="abcdef012345",
                                       landed_commit="0" * 40,
                                       waiver_ids=(), ticket="PROJ-7")
        verdict = types.SimpleNamespace(verdict="approve", findings=(),
                                        items=())
        text = done_ask.ask_body("PROJ-7", record, verdict, [])
        self.assertIn("normal comment", text.lower(), text[:400])
        self.assertIn("restricted", text.lower(), text[:400])


class EditedAnswer(_LedgerBase):
    """The owner edits the line between ask and close (third-s4h 4).

    Nothing is closed on a text that is gone: the close re-reads the comment and
    refuses; the ask is not re-posted, and the owner's own record must say what
    is needed now (the shipped ask text names the line and its record).
    """

    TICKET = "PROJ-7"
    RECORD = "abcdef012345"

    def test_an_edited_line_closes_nothing(self):
        import transition_wrapper
        _roots, _conn, double, _gate, gated, writer, register = self.project(
            owner_comment={"body": "DONE %s %s" % (self.TICKET, self.RECORD),
                           "by": "agent"})
        # the owner fixes a typo: the line is gone
        double.edit_comment(self.TICKET, "1000",
                            "DONE %s %s (fixed)" % (self.TICKET, self.RECORD))
        wrapper = transition_wrapper.TransitionWrapper(
            writer, gated, owner_account="agent", register=register)
        with self.assertRaises(Exception) as caught:
            wrapper.transition(self.TICKET, "DONE",
                               source_id="jira:comment:1000",
                               intent_key="bvh:edited-1",
                               ticket_key=self.TICKET, record_hash=self.RECORD)
        self.assertIn("not_an_owner_act", str(caught.exception))
        self.assertEqual(double.issues[self.TICKET]["fields"]["status"]["name"],
                         "In Progress")


class RateLimitedSettle(_LedgerBase):
    """A 429 for one ticket's settle does not stop the others (third-s4h 5)."""

    def test_the_other_intents_go_on(self):
        roots, _conn, double, _gate, gated, writer, _register = self.project()

        # both attempts wrote nothing (the client gave up); PROJ-3 is then
        # rate-limited for ever, and its window must not starve PROJ-1's sweep
        def timeout(watched, intent_key):
            raise TimeoutError("the client gave up")

        writer.send(gated, timeout, kind="comment", target="PROJ-1",
                    body="a page", key="bvh:page:s3j-rl-1",
                    ticket_key="PROJ-1", ttl_seconds=60)
        writer.send(gated, timeout, kind="comment", target="PROJ-3",
                    body="a page", key="bvh:page:s3j-rl-2",
                    ticket_key="PROJ-3", ttl_seconds=60)
        double.advance()
        double.rate_limited_tickets["PROJ-3"] = -1
        restart = self.restarted(roots)
        self.addCleanup(restart.close)
        outcomes = restart.reconcile(gated)
        self.assertEqual(len(outcomes), 2, outcomes)
        why = {one.intent.key: str(one.why or "") for one in outcomes}
        self.assertIn("bvh:page:s3j-rl-1", why, why)
        self.assertNotIn("rate", why["bvh:page:s3j-rl-1"].lower(), why)
        self.assertIn("bvh:page:s3j-rl-2", why, why)




class AutomationSummary(Base):
    """The Automation API's rule summary: an opaque cursor, `links` and `data`.

    Base paths (developer.atlassian.com/cloud/automation/api/base-paths):
    `https://api.atlassian.com/automation/public/jira/{cloudid}` and the site's
    gateway variant `https://{site}/gateway/api/automation/public/jira/{cloudid}`.
    `GET /rest/v1/rule/summary` pages by `cursor` — "the first call should be
    made without a cursor", "cursors are returned in the response body and
    should not be constructed manually" — with `limit` 1 to 100 (default 100).
    Since 1 August 2025 `links` carries the query parameters, not absolute URLs.
    A caller who is not a global admin is refused 403.
    """

    CLOUD = "cloud-1"

    def world(self, rules=3, **over):
        world = jira_double.suite_world()
        world["automation_cloud_id"] = self.CLOUD
        world["automation_rules"] = [
            {"uuid": "rule-%d" % index, "name": "Rule %d" % index,
             "state": "ENABLED" if index % 2 else "DISABLED",
             "labels": [], "created": 1743568964.174,
             "updated": 1743568964.174, "authorAccountId": "agent",
             "description": "a rule"}
            for index in range(1, rules + 1)]
        world.update(over)
        return world

    def call(self, double, path, host="api.atlassian.com"):
        reply = double("GET", "https://%s%s" % (host, path), [AUTH])
        payload = json.loads(reply.body.decode("utf-8")) if reply.body else None
        return reply.status, payload, reply

    def summary(self, query=""):
        return "/automation/public/jira/%s/rest/v1/rule/summary%s" % (
            self.CLOUD, query)

    def test_the_first_page_carries_data_and_the_next_cursor(self):
        double = jira_double.JiraHttpDouble(self.world(),
                                            site="acme.atlassian.net")
        status, body, _reply = self.call(double, self.summary("?limit=2"))
        self.assertEqual(status, 200)
        self.assertEqual(sorted(body), ["data", "links"])
        self.assertEqual([one["uuid"] for one in body["data"]],
                         ["rule-1", "rule-2"])
        self.assertEqual(body["data"][0]["state"], "ENABLED")
        self.assertTrue(body["links"]["next"].startswith("?cursor="))
        self.assertIn("limit=2", body["links"]["next"])

    def test_the_returned_cursor_reads_the_next_page(self):
        double = jira_double.JiraHttpDouble(self.world(),
                                            site="acme.atlassian.net")
        _status, first, _reply = self.call(double, self.summary("?limit=2"))
        status, second, _reply = self.call(double, self.summary(
            first["links"]["next"]))
        self.assertEqual(status, 200)
        self.assertEqual([one["uuid"] for one in second["data"]], ["rule-3"])
        self.assertIsNone(second["links"]["next"])

    def test_a_cursor_this_api_did_not_issue_is_400(self):
        double = jira_double.JiraHttpDouble(self.world(),
                                            site="acme.atlassian.net")
        status, body, _reply = self.call(double, self.summary("?cursor=mine"))
        self.assertEqual(status, 400)
        self.assertIn("cursor", body["errorMessages"][0])

    def test_a_limit_outside_one_to_a_hundred_is_400(self):
        double = jira_double.JiraHttpDouble(self.world(),
                                            site="acme.atlassian.net")
        self.assertEqual(self.call(double, self.summary("?limit=0"))[0], 400)
        self.assertEqual(self.call(double, self.summary("?limit=101"))[0], 400)

    def test_the_gateway_base_path_answers_the_same_way(self):
        double = jira_double.JiraHttpDouble(self.world(),
                                            site="acme.atlassian.net")
        status, body, _reply = self.call(
            double, "/gateway/api" + self.summary("?limit=2"),
            host="acme.atlassian.net")
        self.assertEqual(status, 200)
        self.assertEqual(len(body["data"]), 2)

    def test_a_caller_who_is_not_a_global_admin_is_403(self):
        double = jira_double.JiraHttpDouble(self.world(automation_admin=False),
                                            site="acme.atlassian.net")
        status, body, _reply = self.call(double, self.summary())
        self.assertEqual(status, 403)
        self.assertIn("global admin", body["errorMessages"][0])

    def test_the_rule_service_failing_is_500(self):
        double = jira_double.JiraHttpDouble(self.world(automation_broken=True),
                                            site="acme.atlassian.net")
        self.assertEqual(self.call(double, self.summary())[0], 500)

    def test_an_unknown_cloud_id_is_404(self):
        double = jira_double.JiraHttpDouble(self.world(),
                                            site="acme.atlassian.net")
        status, _body, _reply = self.call(
            double, "/automation/public/jira/other/rest/v1/rule/summary")
        self.assertEqual(status, 404)


if __name__ == "__main__":
    if len(sys.argv) > 1 and sys.argv[1] == "--crash-page":
        _crash_page(sys.argv[2:])
    else:
        unittest.main()
