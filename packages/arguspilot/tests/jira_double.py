#!/usr/bin/env python3
"""jira_double — Jira Cloud REST v3 at the HTTP seam, from the documentation.

`bar/hosts.py`'s transport is one callable, `(method, url, headers, body) ->
Reply(status, body, headers)`; this is the tracker's answer at that seam, and
every rule below is Atlassian's **current** Cloud REST v3 documentation, quoted
where it is used — never what this repository's adapter happens to expect. Base:
`https://<site>/rest/api/3`.

| endpoint | the documentation's rule, as this double applies it |
|---|---|
| any request | **401** `{"errorMessages": ["Unauthorized"]}` when no `Authorization` header is sent; the header is read, never echoed (api-group-myself, "Authentication") |
| `GET /search` | **410 Gone** — the legacy search was removed (CHANGE-2046); the body says so |
| `POST /search/jql` | the only search: `jql`, explicit `fields`, `maxResults`; paged by **`nextPageToken`**, ending at **`isLast: true`**; **no `total`** (api-rest-api-3-search-jql-post) |
| `GET /issue/{key}` | the issue with `fields`; `description` as ADF; `issuelinks` holds the links this credential may see — a link to an issue it may not see is **omitted** (issue links are filtered by the linked issue's permission) (api-rest-api-3-issue-issueidorkey-get) |
| `GET /issue/{key}/comment` | paged `startAt`/`maxResults`/`total`, each comment with `author.accountId` and an **ADF** `body` (api-rest-api-3-issue-issueidorkey-comment-get) |
| `POST /issue/{key}/comment` | the body must be an ADF document; **201** with the created comment; 400 otherwise (api-rest-api-3-issue-issueidorkey-comment-post) |
| `GET /issue/{key}/transitions?expand=transitions.fields` | the transitions offered from the issue's own status; with the expand each carries its `fields`, a required one marked `required: true` (api-rest-api-3-issue-issueidorkey-transitions-get) |
| `POST /issue/{key}/transitions` | **204**; 400 `"Transition id '…' is not valid for this issue."`; 400 naming a required field the body did not send |
| `PUT /issue/{key}` | **204** with **zero bytes** (no JSON body); 400 `"Field '…' cannot be set. It is not on the appropriate screen, or unknown."`; 400 when the value's shape does not match the field's schema (`description`/`environment`/a `textarea` take an **ADF document**, a single-line `textfield` "accept[s] a string and don't handle" ADF); **409** when the edit meets another edit of the same issue (api-rest-api-3-issue-issueidorkey-put) |
| `GET /issue/{key}/editmeta` | `IssueUpdateMetadata.fields`: each `FieldMetadata` with `key`, `name`, `operations`, `required`, `schema`; `description` is `{"type": "string", "system": "description"}`, a textarea is `{"type": "string", "custom": "…customfieldtypes:textarea"}` (api-rest-api-3-issue-issueidorkey-editmeta-get) |
| `GET /issue/{key}/changelog` | paged `startAt`/`maxResults`/`total`, `values[].items[]` with `field`/`fromString`/`toString`/`author.accountId` (api-rest-api-3-issue-issueidorkey-changelog-get) |
| `GET /field`, `GET /status` | the field descriptors (`id`, `name`) and the statuses with `statusCategory.key` — `/status` is the **whole site**, statuses of other projects included |
| `GET /project/{key}/statuses` | the project's own statuses, grouped by issue type; 404 for an unknown project (api-rest-api-3-project-projectidorkey-statuses-get) |
| `GET /workflows/search?expand=values.transitions` | `values[]` `JiraWorkflow`: its `statuses` are `WorkflowReferenceStatus` (a `statusReference` only) and each transition's `toStatusReference` is a reference; the top-level `statuses` are `JiraWorkflowStatus` (each with its own `id`); a transition's `conditions` is a `ConditionGroupConfiguration` (`operation` ANY or ALL, `conditions[]` `WorkflowRuleConfiguration` with `ruleKey`/`parameters`, `conditionGroups` for nesting); administer Jira is required (403) (api-rest-api-3-workflows-search-get) |
| `GET /workflow/rule/config` | `PageBeanWorkflowTransitionRules`: `values[]` with `workflowId.name` and the `conditions`/`postFunctions`/`validators` it carries, each an `AppWorkflowTransitionRule` (`id`, `key`, `configuration.value`); paged by `startAt` with `isLast` and a `nextPage` **URL** — there is no cursor token (api-rest-api-3-workflow-rule-config-get) |
| `GET /myself` | the account the credential belongs to (`accountId`); 401 without one |
| any request, rate limited | **429** with **`Retry-After` as a header** (and `X-RateLimit-*`), never a body field |

This file's OpenAPI (`swagger-v3.v3.json`) has **no automation-rule resource**:
the paths with "automation" in them are none. The rules a transition carries are
the paged list above; what runs them (the Automation API, a public API of its
own, `https://api.atlassian.com/automation/public/jira/{cloudid}` or the site's
`/gateway/api/automation/public/jira/{cloudid}`) answers `GET /rest/v1/rule/summary`
paged by an **opaque cursor** in `links.next` (query parameters only since
2025-08-11), `data[]` a list of `RuleSummary` and `links` both required, 403 to
a caller who is not a global admin; `limit` is 1 to 100.

A **403** and a **409** happen only when the test sets them (`forbidden`,
`conflict`): the platform's own answers for a right the credential lacks and for
an edit that raced another, not a per-field version this API does not have.

Test code only: nothing here is imported by the product, no socket is opened.
"""
from __future__ import annotations

import base64
import copy
import json
import re
import sys
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

_HERE = Path(__file__).resolve().parent
if str(_HERE.parents[2] / "core") not in sys.path:
    sys.path.insert(0, str(_HERE.parents[2] / "core"))

try:                                   # the reply shape the hosts read
    from bar.hosts import Reply  # noqa: E402
except Exception:                      # pragma: no cover - package layout
    class Reply(tuple):                # the same fields, when hosts is not importable
        def __new__(cls, status, body=b"", headers=()):
            return super().__new__(cls, (status, body, tuple(headers)))

        status = property(lambda self: self[0])
        body = property(lambda self: self[1])
        headers = property(lambda self: self[2])

        def header(self, name):
            for key, value in self.headers:
                if str(key).lower() == str(name).lower():
                    return value
            return None


ADF_DOC = "doc"
PATH = "/rest/api/3"


def adf(text):
    """A paragraph document — REST v3's only comment body shape."""
    body = str(text or "")
    if not body:
        return {"type": ADF_DOC, "version": 1, "content": []}
    return {"type": ADF_DOC, "version": 1,
            "content": [{"type": "paragraph",
                         "content": [{"type": "text", "text": body}]}]}


def text_of(document):
    if isinstance(document, str):
        return document
    out = []

    def walk(node):
        if isinstance(node, dict):
            if node.get("type") == "text":
                out.append(node.get("text") or "")
            for one in node.get("content") or ():
                walk(one)
        elif isinstance(node, list):
            for one in node:
                walk(one)

    walk(document)
    return "".join(out)


def _reply(status, payload=None, headers=()):
    if payload is None:
        body = b""
    else:
        body = json.dumps(payload).encode("utf-8")
    return Reply(status, body, tuple(headers))


def _public(row):
    """A comment as the platform serves it: the double's own sequence removed."""
    return {key: value for key, value in row.items() if not key.startswith("_")}


class JiraHttpDouble:
    """One Jira Cloud site's REST v3, answering the hosts' transport callable."""

    #: v3's page sizes; a smaller comment page makes a caller that forgets to
    #: page lose a row in plain sight.
    PAGE = 2
    COMMENT_PAGE = 2

    def __init__(self, world=None, *, site="acme.atlassian.net", page=None,
                 comment_page=None):
        self.site = site
        self.page = self.PAGE if page is None else int(page)
        self.comment_page = (self.COMMENT_PAGE if comment_page is None
                             else int(comment_page))
        self.issues = {}
        self.fields = {}
        self.fields_by_id = {}
        self.statuses = []
        self.transitions = {}
        self._comment_rows = {}
        self._history_rows = {}
        self._setting_rows = []
        self.projects = {}        # key -> [issue type with its statuses]
        self.workflows = []       # the workflows search answers
        self.workflow_statuses = []  # the site's statuses, by reference
        self.can_administer = True
        self.rule_config = []     # the transition rules, per workflow
        self.hidden = set()       # issues this credential may not see
        self.hidden_links = set()  # linked issues whose link is filtered out
        self.forbidden = False
        self.conflict = False
        self.rate_limited = 0
        self.account = "agent"
        self.required_headers = ("Authorization",)
        self.calls = []
        #: Search is not read-after-write (the OpenAPI file on `POST
        #: /search/jql`: "Recent updates might not be immediately visible in the
        #: returned search results"): a comment is visible to a search only once
        #: its sequence is at or below this floor, which `advance()` moves. The
        #: comment read (`GET .../comment`) has no such floor and shows it at
        #: once.
        self.search_floor = 0
        #: A gateway that answers an HTML page instead of JSON (a misdirected
        #: address or an outage page), as a 502.
        self.bad_gateway = False
        self._comment_id = 1000
        self._seed = {}
        if world is not None:
            self.load(world)

    # -- the world ---------------------------------------------------------
    def load(self, world):
        world = copy.deepcopy(world)
        self._seed = dict(world.get("seed") or {})
        self.account = world.get("account") or self.account
        self.hidden = set(world.get("hidden") or ())
        self.hidden_links = set(world.get("hidden_links") or ())
        self.forbidden = bool(world.get("forbidden"))
        self.rate_limited = int(world.get("rate_limited") or 0)
        for name, descriptor in (world.get("fields") or {}).items():
            self.fields[name] = {"id": descriptor.get("id"),
                                 "writable": bool(descriptor.get("writable")),
                                 "schema": dict(descriptor.get("schema") or {})}
        self.fields_by_id = {str(one["id"]): one for one in self.fields.values()
                             if one.get("id")}
        self.statuses = [dict(one) for one in world.get("statuses") or ()]
        self.transitions = copy.deepcopy(world.get("transitions") or {})
        self._setting_rows = [dict(one) for one in world.get("settings") or ()]
        self.projects = copy.deepcopy(world.get("projects") or {})
        self.workflows = copy.deepcopy(world.get("workflows") or [])
        self.workflow_statuses = copy.deepcopy(
            world.get("workflow_statuses") or [])
        self.can_administer = bool(world.get("can_administer", True))
        self.rule_config = copy.deepcopy(world.get("rule_config") or [])
        self.automation_cloud_id = str(world.get("automation_cloud_id")
                                        or "cloud-1")
        self.automation_rules = copy.deepcopy(
            world.get("automation_rules") or [])
        self.automation_admin = bool(world.get("automation_admin", True))
        self.automation_broken = bool(world.get("automation_broken", False))
        self.automation_link_style = str(world.get("automation_link_style")
                                         or "query")
        # a transition service that fails before the write, and a reply lost
        # after it: the two states a kill leaves (r36)
        self.transition_failures = int(world.get("transition_failures") or 0)
        self.transition_drop = int(world.get("transition_drop") or 0)
        self.secret_in_error = bool(world.get("secret_in_error", False))
        # the documented answers the double never produced before (r40)
        self.comment_unparsable_201 = bool(world.get("comment_unparsable_201"))
        self.moved = {str(one).upper(): str(two).upper()
                      for one, two in (world.get("moved") or {}).items()}
        self.archived_projects = {str(one).upper()
                                  for one in world.get("archived_projects") or ()}
        self.payload_limit = int(world.get("payload_limit") or 0)
        self.transition_config_error = bool(world.get("transition_config_error"))
        self.rate_limited_tickets = {str(one).upper(): int(two) for one, two in
                                     (world.get("rate_limited_tickets") or {}).items()}
        for key, ticket in (world.get("tickets") or {}).items():
            if key in self.hidden:
                continue
            self.issues[key] = {
                "id": ticket.get("id") or str(10000 + len(self.issues)),
                "key": key,
                "fields": {
                    "summary": ticket.get("summary") or key,
                    "status": {"name": ticket.get("status") or "CODING"},
                    "description": ticket.get("description_adf")
                    if ticket.get("description_adf") is not None
                    else adf(ticket.get("description") or ""),
                    "issuelinks": [dict(one) for one in ticket.get("links") or ()],
                    **{name: value
                       for name, value in (ticket.get("custom") or {}).items()},
                },
            }
            self._comment_rows[key] = [
                dict({"id": str(1000 + index),
                      "author": {"accountId": one.get("by") or self.account},
                      "created": one.get("created") or "2026-12-20T10:00:00",
                      "body": one.get("body_adf")
                      if one.get("body_adf") is not None
                      else adf(one.get("body") or "")},
                     **({"visibility": dict(one["visibility"])}
                        if one.get("visibility") else {}))
                for index, one in enumerate(ticket.get("comments") or ())]
            for index, row in enumerate(self._comment_rows[key]):
                row["_seq"] = 0        # seeded history, visible to a search
            self._comment_id = 1000 + max(
                [len(self._comment_rows[key]) - 1, 0])
            self._history_rows[key] = [dict(one) for one in
                                       ticket.get("history") or ()]
        return self

    #: Everything a second process must see: the board, its comments, its
    #: history, the counters and the kill knobs. The world itself is rebuilt from
    #: the same document on each call.
    STATE = ("issues", "fields", "statuses", "transitions", "_comment_rows",
             "_history_rows", "search_floor", "_comment_id", "hidden",
             "hidden_links", "transition_failures", "transition_drop",
             "secret_in_error")

    #: The two attributes that are sets, so JSON keeps them as lists
    MUTABLE_SETS = ("hidden", "hidden_links")

    def snapshot(self):
        """The platform's own state, as JSON-able data (a file-backed double)."""
        out = {}
        for name in self.STATE:
            value = getattr(self, name, None)
            if name in self.MUTABLE_SETS:
                value = sorted(value or ())
            out[name] = copy.deepcopy(value)
        return out

    def restore(self, state):
        """Apply a snapshot taken by `snapshot()` (the other side of a kill)."""
        for name in self.STATE:
            if name not in (state or {}):
                continue
            value = copy.deepcopy(state[name])
            if name in self.MUTABLE_SETS:
                value = set(value or ())
            setattr(self, name, value)
        self.fields_by_id = {str(one["id"]): one for one in self.fields.values()
                             if one.get("id")}
        return self

    def now(self):
        """The platform's own clock, as Jira stamps a changelog row."""
        import datetime
        return datetime.datetime.now(datetime.timezone.utc).strftime(
            "%Y-%m-%dT%H:%M:%S")

    TICKET_IN_PATH = re.compile(r"([A-Za-z][A-Za-z0-9_]*-\d+)")

    def _ticket_rate_limited(self, path):
        """429 with `Retry-After` for one ticket's own window (per-issue limits)."""
        if not self.rate_limited_tickets:
            return None
        found = self.TICKET_IN_PATH.search(path or "")
        if not found:
            return None
        key = found.group(1).upper()
        left = self.rate_limited_tickets.get(key)
        if not left:
            return None
        if left > 0:
            self.rate_limited_tickets[key] = left - 1
        return _reply(429, {"errorMessages": [
            "Too many requests for this issue; try again later."]},
            (("Retry-After", "1"),))

    def advance(self):
        """Let a search see what has been written: the platform catches up."""
        self.search_floor = self._comment_id

    def seed(self):
        return dict(self._seed)

    # -- the callable ------------------------------------------------------
    def __call__(self, method, url, headers, body=None):
        parts = urlsplit(str(url))
        if self.bad_gateway:
            self.calls.append((method, parts.path))
            return Reply(502, b"<html><body><h1>502 Bad Gateway</h1>"
                              b"<p>An outage page, not JSON.</p></body></html>",
                         (("Content-Type", "text/html"),))
        self.calls.append((method, parts.path))
        if isinstance(headers, dict):
            given = {str(key).lower() for key in headers}
        else:
            given = {str(key).lower() for key, _value in (headers or ())}
        if any(name.lower() not in given for name in self.required_headers):
            # 401 before anything else: no credential, no answer
            return _reply(401, {"errorMessages": ["Unauthorized"]})
        if parts.scheme != "https":
            return _reply(400, {"errorMessages": ["https only"]})
        automation = self._automation_path(parts.path)
        if automation is not None:
            return self._automation(method, parts, automation)
        limited = self._ticket_rate_limited(parts.path)
        if limited is not None:
            return limited
        if self.bad_gateway:
            return _reply(502, None,
                          (("Content-Type", "text/html"),))
        if self.rate_limited > 0:
            self.rate_limited -= 1
            return _reply(429, {"errorMessages": []},
                          (("Retry-After", "1"),
                           ("X-RateLimit-Remaining", "0")))
        if self.secret_in_error:
            # the platform's own text, with a secret on its second line: a
            # refusal that quotes any of it must not quote this
            return _reply(400, {"errorMessages": [
                "The request was refused.",
                "detail: token=EXAMPLE-NOT-A-REAL-SECRET-0123456789"]})
        if self.forbidden:
            return _reply(403, {"errorMessages": ["You do not have permission "
                                                  "to perform this action."]})
        if parts.path != PATH and not parts.path.startswith(PATH + "/"):
            return _reply(404, {"errorMessages": ["no such endpoint"]})
        rest = [one for one in parts.path[len(PATH):].split("/") if one]
        query = {key: one[0] for key, one in parse_qs(parts.query).items()}
        sent = {}
        if body:
            try:
                sent = json.loads(body.decode("utf-8")
                                  if isinstance(body, (bytes, bytearray))
                                  else body)
            except (ValueError, UnicodeDecodeError):
                return _reply(400, {"errorMessages": ["the body is not JSON"]})
        if rest == ["search"]:
            # CHANGE-2046: the legacy search is gone
            return _reply(410, {"errorMessages": [
                "The requested API has been removed."]})
        if rest == ["search", "jql"] and method == "POST":
            return self._search_jql(sent)
        if rest == ["myself"] and method == "GET":
            return _reply(200, {"accountId": self.account,
                                "displayName": "the double"})
        if rest == ["field"] and method == "GET":
            return _reply(200, [{"id": one["id"], "name": name, "custom": True}
                                for name, one in sorted(self.fields.items())])
        if rest[:1] == ["project"] and len(rest) == 2 and method == "GET":
            return self._project(rest[1])
        if rest[:1] == ["project"] and len(rest) == 3 \
                and rest[2] == "statuses" and method == "GET":
            return self._project_statuses(rest[1])
        if rest == ["workflows", "search"] and method == "GET":
            return self._workflows_search(query)
        if rest == ["workflow", "rule", "config"] and method == "GET":
            return self._rule_config(query)
        if rest == ["status"] and method == "GET":
            return _reply(200, [{"name": one["name"],
                                 "statusCategory": {
                                     "key": one.get("category")
                                     or "indeterminate"}}
                                for one in self.statuses])
        if rest[:1] == ["issue"] and len(rest) >= 2:
            key = rest[1]
            tail = rest[2] if len(rest) > 2 else None
            if tail is None and method == "GET":
                key = self.moved.get(key.upper(), key)
                return self._issue_doc(key)
            if tail is None and method == "PUT":
                return self._put_fields(key, sent)
            if tail == "editmeta" and method == "GET":
                return self._editmeta(key)
            if tail == "comment" and method == "GET":
                return self._comment_page(key, query)
            if tail == "comment" and method == "POST":
                return self._post_comment(key, sent)
            if tail == "transitions" and method == "GET":
                return self._transition_list(key, query)
            if tail == "transitions" and method == "POST":
                return self._post_transition(key, sent)
            if tail == "changelog" and method == "GET":
                return self._changelog(key, query)
        return _reply(404, {"errorMessages": ["no such endpoint"]})

    # -- the resources -----------------------------------------------------
    def _missing(self, key):
        return _reply(404, {"errorMessages": [
            "Issue does not exist or you do not have permission to see it."]})

    def _issue_doc(self, key):
        issue = self.issues.get(key)
        if issue is None:
            return self._missing(key)
        found = copy.deepcopy(issue)
        # issue links are filtered by the linked issue's permission: a link to an
        # issue this credential may not see is omitted, not an error
        found["fields"]["issuelinks"] = [
            one for one in found["fields"].get("issuelinks") or ()
            if ((one.get("inwardIssue") or one.get("outwardIssue") or {})
                .get("key")) not in self.hidden_links]
        return _reply(200, found)

    #: The JQL this double understands: one or more `field operator value`
    #: clauses joined by AND, then an optional `order by`. The OpenAPI file on
    #: `jql`: "this parameter requires a **bounded query**. A bounded query is a
    #: query with a search restriction" — `order by key desc` is its own example
    #: of an unbounded one, and a bare key has no restriction at all.
    OPERATORS = ("not in", "!~", "!=", ">=", "<=", "~", "=", ">", "<", "in")
    CLAUSE_FIELDS = ("text", "comment", "summary", "description", "key",
                     "project", "status", "updated", "created", "resolution")

    @classmethod
    def _clauses(cls, jql):
        """{field: (operator, value)} of every restriction, or None if unbounded."""
        head = " ".join(str(jql or "").split())
        if not head:
            return None
        head = re.split(r"\s+order\s+by\s+", head, flags=re.IGNORECASE)[0].strip()
        if not head:
            return None
        head = head.replace("(", " ").replace(")", " ")
        out = {}
        for part in re.split(r"\s+and\s+", head, flags=re.IGNORECASE):
            part = part.strip()
            if not part:
                continue
            found = None
            padded = " %s " % part
            for operator in cls.OPERATORS:
                marker = " %s " % operator
                if marker in padded:
                    field, _sep, value = padded.partition(marker)
                    found = (field.strip().lower(), operator, value.strip())
                    break
            if found is None:
                return None
            field, operator, value = found
            if field not in cls.CLAUSE_FIELDS:
                return None
            if len(value) >= 2 and value.startswith('"') and value.endswith('"'):
                value = value[1:-1]
            elif operator in ("in", "not in") and value.startswith("(") \
                    and value.endswith(")"):
                first = value[1:-1].split(",")[0].strip().strip('"')
                if not first:
                    return None
                value = first
            elif not re.match(r"^-?\d+$", value):
                return None
            out[field] = (operator, value)
        return out or None

    def _search_jql(self, sent):
        jql = str(sent.get("jql") or "")
        clauses = self._clauses(jql)
        if clauses is None:
            # 400: not a query the platform would run
            return _reply(400, {"errorMessages": [
                "The JQL query is not a bounded, well-formed query: %r" % (jql,)]})
        needles = [(clauses[name][1], name) for name in
                   ("text", "comment", "summary", "description")
                   if name in clauses]
        keys = [key for key in sorted(self.issues)
                if all(needle and any(needle in text_of(one["body"])
                                      and int(one.get("_seq") or 0)
                                      <= self.search_floor
                                      for one in self._comment_rows.get(key, ()))
                       for needle, _field in needles)]
        if "key" in clauses:
            keys = [key for key in keys if key == clauses["key"][1]]
        if "project" in clauses:
            keys = [key for key in keys
                    if key.split("-")[0] == clauses["project"][1]]
        fields = sent.get("fields") or []
        size = int(sent.get("maxResults") or self.page)
        token = str(sent.get("nextPageToken") or "0")
        start = int(token) if token.isdigit() else 0
        chunk = keys[start:start + size]
        rows = []
        for key in chunk:
            issue = self.issues[key]
            body = {"summary": issue["fields"]["summary"],
                    "status": issue["fields"]["status"]}
            if "comment" in fields:
                # the field is a *part*: its own `total` and its first page,
                # never the whole list (the comment field's own shape)
                visible = [_public(one)
                           for one in self._comment_rows.get(key, [])
                           if int(one.get("_seq") or 0) <= self.search_floor]
                body["comment"] = {
                    "comments": visible[:self.comment_page],
                    "total": len(visible), "maxResults": self.comment_page}
            rows.append({"id": issue["id"], "key": key, "fields": body})
        answer = {"issues": rows, "isLast": start + len(chunk) >= len(keys)}
        if not answer["isLast"]:
            answer["nextPageToken"] = str(start + len(chunk))
        return _reply(200, answer)

    def edit_comment(self, key, comment_id, body):
        """The platform's own edit: the stored body is replaced."""
        for row in self._comment_rows.get(key, []):
            if str(row.get("id")) == str(comment_id):
                row["body"] = body if isinstance(body, dict) else adf(body)
                return True
        return False

    def _comment_page(self, key, query):
        if key not in self.issues:
            return self._missing(key)
        start = int(query.get("startAt") or 0)
        size = int(query.get("maxResults") or self.comment_page)
        rows = self._comment_rows.get(key, [])
        return _reply(200, {"startAt": start, "maxResults": size,
                            "total": len(rows),
                            "comments": [_public(one)
                                         for one in rows[start:start + size]]})

    def _archived(self, key):
        """A ticket of an archived project: 400 with `errorMessages`."""
        if str(key).split("-")[0].upper() in self.archived_projects:
            return _reply(400, {"errorMessages": [
                "The project %s is archived, so it cannot be changed."
                % str(key).split("-")[0]]})
        return None

    def _post_comment(self, key, sent):
        if key not in self.issues:
            return self._missing(key)
        archived = self._archived(key)
        if archived is not None:
            return archived
        if self.payload_limit and len(json.dumps(sent).encode("utf-8")) >                 self.payload_limit:
            return _reply(413, {"errorMessages": [
                "The request is larger than the limit for this issue."]})
        document = sent.get("body")
        if not isinstance(document, dict) or document.get("type") != ADF_DOC:
            return _reply(400, {"errorMessages": [
                "The comment body is not a document (ADF is required in v3)."]})
        self._comment_id += 1
        row = {"id": str(self._comment_id),
               "author": {"accountId": self.account},
               "created": "2026-12-20T10:00:00", "body": document,
               "_seq": self._comment_id}
        self._comment_rows.setdefault(key, []).append(row)
        if self.comment_unparsable_201:
            # 201 is documented with the created comment; a proxy that strips the
            # body is outside the file, but the comment still stands
            return Reply(201, b"", (("Content-Type", "application/json"),))
        return _reply(201, copy.deepcopy(row))

    def _transition_list(self, key, query):
        issue = self.issues.get(key)
        if issue is None:
            return self._missing(key)
        status = issue["fields"]["status"]["name"]
        rows = []
        for one in self.transitions.get(status) or ():
            entry = {"id": one["id"], "name": one["to"], "to": {"name": one["to"]}}
            if "transitions.fields" in str(query.get("expand") or ""):
                entry["fields"] = copy.deepcopy(one.get("fields") or {})
            rows.append(entry)
        return _reply(200, {"transitions": rows})

    def _post_transition(self, key, sent):
        issue = self.issues.get(key)
        if issue is None:
            return self._missing(key)
        if self.transition_config_error:
            return _reply(422, {"errorMessages": [
                "The transition is not valid for this configuration."]})
        if self.transition_failures > 0:
            # the platform never performed the transition
            self.transition_failures -= 1
            return _reply(500, {"errorMessages": [
                "the transition service failed; nothing was moved"]})
        status = issue["fields"]["status"]["name"]
        wanted = str((sent.get("transition") or {}).get("id") or "")
        offered = {one["id"]: one for one in self.transitions.get(status) or []}
        if wanted not in offered:
            return _reply(400, {"errorMessages": [
                "Transition id '%s' is not valid for this issue." % wanted]})
        target = offered[wanted]
        missing = [name for name, field in (target.get("fields") or {}).items()
                   if (field or {}).get("required")
                   and not (field or {}).get("hasDefaultValue")
                   and name not in (sent.get("fields") or {})]
        if missing:
            return _reply(400, {"errorMessages": [
                "The transition needs field(s) the caller did not send: %s"
                % ", ".join(sorted(missing))]})
        issue["fields"]["status"] = {"name": target["to"]}
        self._history_rows.setdefault(key, []).append(
            {"field": "status", "from": status, "to": target["to"],
             "by": self.account, "at": self.now()})
        if self.transition_drop > 0:
            # the transition landed; the reply never reached the caller
            self.transition_drop -= 1
            return _reply(502, None, (("Content-Type", "text/html"),))
        return _reply(204, None)

    def _editmeta(self, key):
        """GET /issue/{key}/editmeta — each editable field and its schema.

        The file on `PUT /issue/{key}`: `description`, `environment` and any
        `textarea` custom field "take Atlassian Document Format content", while
        a single-line `textfield` "accept[s] a string and don't handle" ADF.
        The schema is what says which is which: `description` is
        `{"type": "string", "system": "description"}`, a textarea is
        `{"type": "string", "custom": "...customfieldtypes:textarea"}`.
        """
        issue = self.issues.get(key)
        if issue is None:
            return self._missing(key)
        fields = {"summary": self._field_meta(
                      "summary", "Summary", {"type": "string",
                                             "system": "summary"}, True),
                  "description": self._field_meta(
                      "description", "Description",
                      {"type": "string", "system": "description"}, False)}
        for name, descriptor in self.fields.items():
            if descriptor.get("writable"):
                fields[name] = self._field_meta(
                    str(descriptor.get("id") or name), name,
                    descriptor.get("schema") or {}, False)
        return _reply(200, {"fields": fields})

    @staticmethod
    def _field_meta(key, name, schema, required):
        """One `FieldMetadata`: `key`, `name`, `operations`, `required`, `schema`."""
        return {"key": key, "name": name, "operations": ["set"],
                "required": bool(required), "schema": dict(schema)}

    @staticmethod
    def _takes_adf(schema):
        """ADF for `description`/`environment` and a textarea, a string otherwise."""
        schema = schema or {}
        system = str(schema.get("system") or "")
        custom = str(schema.get("custom") or "")
        return system in ("description", "environment") or \
            custom.endswith(":textarea")

    def _put_fields(self, key, sent):
        issue = self.issues.get(key)
        if issue is None:
            return self._missing(key)
        archived = self._archived(key)
        if archived is not None:
            return archived
        if self.transition_config_error:
            return _reply(422, {"errorMessages": [
                "The field configuration is not valid for this project."]})
        if self.conflict:
            # the documented 409: the edit met another edit of the same issue
            self.conflict = False
            return _reply(409, {"errorMessages": [
                "The issue was edited by someone else while this request was in "
                "flight; read it again."]})
        fields = sent.get("fields")
        if not isinstance(fields, dict) or not fields:
            return _reply(400, {"errors": {"fields": "no fields to set"}})
        for name, value in fields.items():
            # the issue's fields are keyed by the field's id (`customfield_10000`,
            # `summary`, `description`); a display name is not one of those keys
            descriptor = self.fields_by_id.get(name)
            if name == "description":
                descriptor = {"id": "description", "writable": True,
                              "schema": {"type": "string",
                                         "system": "description"}}
            if name == "summary":
                descriptor = {"id": "summary", "writable": True,
                              "schema": {"type": "string", "system": "summary"}}
            if descriptor is None:
                return _reply(400, {"errors": {name: (
                    "Field '%s' cannot be set. It is not on the appropriate "
                    "screen, or unknown." % name)}})
            if not descriptor["writable"]:
                return _reply(400, {"errors": {name: (
                    "Field '%s' cannot be set." % name)}})
            schema = descriptor.get("schema") or {}
            if self._takes_adf(schema):
                if not (isinstance(value, dict)
                        and value.get("type") == ADF_DOC):
                    return _reply(400, {"errors": {name: (
                        "Field '%s' takes Atlassian Document Format content, not "
                        "%s" % (name, type(value).__name__))}})
            elif not isinstance(value, str):
                return _reply(400, {"errors": {name: (
                    "Field '%s' accepts a string and does not handle ADF" % name)}})
            issue["fields"][name] = value
        return _reply(204, None)

    def _project(self, key):
        """GET /project/{key} — the project's own id (workflows are read by it)."""
        project = self.projects.get(key)
        if not isinstance(project, dict):
            return self._missing_project(key)
        return _reply(200, {"id": str(project.get("id") or ""), "key": key,
                            "name": project.get("name") or key,
                            "projectTypeKey": project.get("type") or "software"})

    def _missing_project(self, key):
        return _reply(404, {"errorMessages": [
            "No project could be found with key '%s'." % key]})

    #: The Automation REST API's base paths (developer.atlassian.com/cloud/
    #: automation/api/base-paths): `https://api.atlassian.com/automation/public/
    #: {product}/{cloudid}` and the site's own gateway variant.
    AUTOMATION_BASES = ("/gateway/api/automation/public/jira/",
                        "/automation/public/jira/")

    def _automation_path(self, path):
        """(cloud id, the rest of the path) for an Automation API call, or None."""
        for base in self.AUTOMATION_BASES:
            if path.startswith(base):
                rest = [one for one in path[len(base):].split("/") if one]
                if len(rest) >= 2:
                    return rest[0], rest[1:]
        return None

    def _automation(self, method, parts, route):
        """`GET /rest/v1/rule/summary` — rule summaries, paged by an opaque cursor.

        The Automation API's own words: the first call is made "without a
        cursor", "cursors are returned in the response body and should not be
        constructed manually", `limit` is 1 to 100 (default 100), and the answer
        is a `RuleSummaryResponse` — `{"links": {"self"/"next"/"prev"}, "data":
        [RuleSummary]}`, both required; since 1 August 2025 `links` carries the
        query parameters only (e.g. `?cursor=…&limit=100`), not absolute URLs.
        A caller who is not a global admin is refused 403.
        """
        cloud_id, rest = route
        if cloud_id != self.automation_cloud_id:
            return _reply(404, {"errorMessages": ["unknown cloud id"]})
        if not self.automation_admin:
            return _reply(403, {"errorMessages": [
                "User is not authenticated, or user is not a global admin."]})
        if self.automation_broken:
            return _reply(500, {"errorMessages": ["the rule service failed"]})
        if method != "GET" or rest != ["rest", "v1", "rule", "summary"]:
            return _reply(404, {"errorMessages": ["no such endpoint"]})
        query = {key: one[0] for key, one in parse_qs(parts.query).items()}
        try:
            limit = int(query.get("limit") or 100)
        except ValueError:
            return _reply(400, {"errorMessages": ["limit must be a number"]})
        if not 1 <= limit <= 100:
            return _reply(400, {"errorMessages": [
                "limit must be between 1 and 100"]})
        start, ok = self._cursor_offset(query.get("cursor") or "")
        if not ok:
            return _reply(400, {"errorMessages": [
                "the cursor was not issued by this API"]})
        chunk = self.automation_rules[start:start + limit]
        answer = {"links": {"self": "?limit=%d" % limit,
                            "next": None, "prev": None},
                  "data": [dict(one) for one in chunk]}
        if start + len(chunk) < len(self.automation_rules):
            query = "?cursor=%s&limit=%d" % (
                self._cursor_token(start + len(chunk)), limit)
            style = self.automation_link_style
            if style == "relative":
                query = "/automation/public/jira/%s/rest/v1/rule/summary%s" % (
                    self.automation_cloud_id, query)
            elif style == "bare":
                query = ""
            answer["links"]["next"] = query
        if start > 0:
            answer["links"]["prev"] = "?cursor=%s&limit=%d" % (
                self._cursor_token(max(start - limit, 0)), limit)
        return _reply(200, answer)

    @staticmethod
    def _cursor_token(offset):
        return base64.b64encode(
            json.dumps({"offset": int(offset)}).encode("utf-8")).decode("ascii")

    def _cursor_offset(self, token):
        """(offset, True) for a token this double issued, else (0, False)."""
        if not token:
            return 0, True
        try:
            found = json.loads(base64.b64decode(token.encode("ascii"))
                               .decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            return 0, False
        offset = found.get("offset") if isinstance(found, dict) else None
        if not isinstance(offset, int) or offset < 0 \
                or offset > len(self.automation_rules):
            return 0, False
        return offset, True

    def _project_statuses(self, key):
        """GET /project/{key}/statuses — the project's own statuses, by type."""
        project = self.projects.get(key)
        if not isinstance(project, dict):
            return self._missing_project(key)
        rows = []
        for issue_type in project.get("issue_types") or ():
            rows.append({"id": issue_type.get("id"), "name": issue_type.get("name"),
                         "statuses": [dict(one) for one in
                                      issue_type.get("statuses") or ()]})
        return _reply(200, rows)

    def _workflows_search(self, query):
        """GET /workflows/search?expand=values.transitions — the documented shape.

        `WorkflowSearchResponse`: top-level `statuses` are `JiraWorkflowStatus`
        (each with its `id`), and every reference *inside* a workflow is a
        `statusReference` — the workflow's own `statuses` and each transition's
        `toStatusReference`. A transition's `conditions` is a
        `ConditionGroupConfiguration`: `operation` ANY or ALL, `conditions` a list
        of `WorkflowRuleConfiguration` (`ruleKey`, `parameters`), and
        `conditionGroups` for nesting. The file's own example: `ruleKey`
        `system:restrict-issue-transition` with `parameters.accountIds`,
        `roleIds`, `groupIds`, `permissionKeys`. Administer Jira is required.
        """
        if not self.can_administer:
            return _reply(403, {"errorMessages": [
                "You do not have permission to administer Jira."]})
        expand = str(query.get("expand") or "")
        start = int(query.get("startAt") or 0)
        size = int(query.get("maxResults") or self.page)
        values = []
        for workflow in self.workflows:
            entry = {"id": workflow["id"], "name": workflow["name"],
                     "statuses": [{"statusReference": one["reference"]}
                                  for one in workflow["statuses"]]}
            if "values.transitions" in expand:
                entry["transitions"] = [
                    {"id": one["id"], "name": one["name"],
                     "toStatusReference": one["to"],
                     "conditions": copy.deepcopy(one.get("conditions") or {})}
                    for one in workflow["transitions"]]
            values.append(entry)
        chunk = values[start:start + size]
        answer = {
            "values": chunk,
            # the top-level list is the statuses themselves: ids here, references
            # inside the workflows
            "statuses": [{"id": one["id"], "name": one["name"],
                          "statusReference": one["reference"],
                          "statusCategory": one.get("category")
                          or "indeterminate"}
                         for one in self.workflow_statuses],
            "startAt": start, "maxResults": size,
            "isLast": start + len(chunk) >= len(values),
            "total": len(values),
            "self": "https://%s/rest/api/3/workflows/search?startAt=%d"
                    % (self.site, start)}
        if not answer["isLast"]:
            answer["nextPage"] = (
                "https://%s/rest/api/3/workflows/search?startAt=%d"
                % (self.site, start + len(chunk)))
        return _reply(200, answer)

    def _rule_config(self, query):
        """GET /workflow/rule/config — the rules a transition carries, paged.

        `PageBeanWorkflowTransitionRules`: `values[]` are `WorkflowTransitionRules`
        (`workflowId` a `WorkflowId` — `name` required), each with the
        `conditions`, `postFunctions` and `validators` it carries, every one an
        `AppWorkflowTransitionRule` (`id`, `key` and a `configuration` whose
        `value` is required). Paging is `startAt`/`maxResults` with `isLast`, and
        `nextPage` a URL — there is no cursor token, and this file's OpenAPI has
        no automation-rule resource at all (see the module table).
        """
        start = int(query.get("startAt") or 0)
        size = int(query.get("maxResults") or self.page)
        rows = []
        for entry in self.rule_config:
            row = {"workflowId": {"name": entry["workflow"]}}
            for kind in ("conditions", "postFunctions", "validators"):
                row[kind] = copy.deepcopy(entry.get(kind) or [])
            rows.append(row)
        chunk = rows[start:start + size]
        answer = {"values": chunk, "startAt": start, "maxResults": size,
                  "total": len(rows),
                  "isLast": start + len(chunk) >= len(rows),
                  "self": "https://%s/rest/api/3/workflow/rule/config?startAt=%d"
                          % (self.site, start)}
        if not answer["isLast"]:
            answer["nextPage"] = (
                "https://%s/rest/api/3/workflow/rule/config?startAt=%d"
                % (self.site, start + len(chunk)))
        return _reply(200, answer)

    def _changelog(self, key, query):
        if key not in self.issues:
            return self._missing(key)
        start = int(query.get("startAt") or 0)
        size = int(query.get("maxResults") or self.page)
        rows = []
        for one in self._history_rows.get(key, []):
            rows.append({"created": one.get("at") or "2026-12-20T10:00:00",
                         "author": {"accountId": one.get("by") or self.account},
                         "items": [{"field": one.get("field"),
                                    "fromString": one.get("from"),
                                    "toString": one.get("to")}]})
        return _reply(200, {"startAt": start, "maxResults": size,
                            "total": len(rows),
                            "values": rows[start:start + size]})


def suite_world():
    """The board the frozen suite asks for, in REST shapes (one world, one seed)."""
    blocked = {"type": {"name": "Blocks"}, "inwardIssue": {"key": "PROJ-3"}}
    cycle_a = {"type": {"name": "Blocks"}, "inwardIssue": {"key": "PROJ-8"}}
    cycle_b = {"type": {"name": "Blocks"}, "inwardIssue": {"key": "PROJ-7"}}
    owner_rule = {"operation": "ALL", "conditions": [
        {"id": "cond-owner", "ruleKey": "system:restrict-issue-transition",
         "parameters": {"accountIds": "agent"}}]}
    statuses = [{"id": "1", "name": "CODING", "category": "indeterminate"},
                {"id": "2", "name": "VERIFY", "category": "indeterminate"},
                {"id": "3", "name": "REVIEW", "category": "indeterminate"},
                {"id": "4", "name": "DONE", "category": "done"}]
    return {
        # the credential is the harness's own account; the owner is a person
        "account": "harness-bot",
        "fields": {"assignment": {"id": "customfield_10001", "writable": True},
                   "readonly": {"id": "customfield_10002", "writable": False}},
        "statuses": statuses,
        "transitions": {"CODING": [{"id": "11", "to": "VERIFY"},
                                   {"id": "21", "to": "REVIEW"},
                                   {"id": "31", "to": "DONE"}],
                        "VERIFY": [{"id": "21", "to": "REVIEW"}],
                        "REVIEW": [{"id": "31", "to": "DONE"}]},
        "settings": [{"name": "done_statuses", "state": "present",
                      "value": "DONE"}],
        # the project, its statuses and the workflow that leads into DONE: the
        # transition into DONE is the owner's alone (one user rule naming the
        # credential's own account), so `owner_only:DONE` is read, not guessed
        "projects": {"PROJ": {
            "id": "10000", "name": "Project",
            "issue_types": [{
                "id": "10000", "name": "Task",
                "statuses": [{"id": one["id"], "name": one["name"],
                              "statusCategory": {"key": one["category"]}}
                             for one in statuses]}]}},
        "workflow_statuses": [{"id": one["id"], "name": one["name"],
                               "reference": one["id"],
                               "category": one["category"]}
                              for one in statuses],
        "workflows": [{
            "id": "wf-1", "name": "Software Simplified Workflow",
            "statuses": [{"reference": one["id"]} for one in statuses],
            "transitions": [
                {"id": "11", "name": "Start progress", "to": "2"},
                {"id": "21", "name": "Review", "to": "3"},
                {"id": "31", "name": "Done", "to": "4",
                 "conditions": copy.deepcopy(owner_rule)},
                {"id": "32", "name": "Done", "to": "4",
                 "conditions": copy.deepcopy(owner_rule)}]}],
        "tickets": {
            "PROJ-1": {"status": "CODING", "comments": [
                {"body": "plan: PROJ-1 d1\nbvh:seeded-plan", "by": "agent"}]},
            "PROJ-2": {"status": "CODING"},
            "PROJ-3": {"status": "DONE"},
            "PROJ-4": {"status": "DONE"},
            "PROJ-5": {"status": "DONE"},
            "PROJ-6": {"status": "CODING"},
            "PROJ-7": {"status": "CODING", "links": [cycle_a]},
            "PROJ-8": {"status": "CODING", "links": [cycle_b]},
            "PROJ-9": {"status": "CODING", "links": [blocked]},
            "PROJ-10": {"status": "CODING"},
            "PROJ-12": {"status": "CODING", "links": [
                {"type": {"name": "Blocks"},
                 "inwardIssue": {"key": "PROJ-11"}}]},
        },
        # PROJ-12's only link is to an issue this credential cannot see: the link
        # is filtered out of the list (REST's rule), so the ticket reads with [].
        # PROJ-10 itself is an issue the credential may not see at all (404), which
        # is the one shape the suite's "unreadable link" wants to be refused.
        "hidden": ["PROJ-10", "PROJ-11"],
        "hidden_links": ["PROJ-11"],
        "seed": {"ticket_key": "PROJ-1", "second_ticket_key": "PROJ-2",
                 "planless_key": "PROJ-6", "field_name": "assignment",
                 "unwritable_field": "readonly",
                 "board_keys": ["PROJ-1", "PROJ-3", "PROJ-4", "PROJ-5",
                                "PROJ-2", "PROJ-6"],
                 "open_keys": ["PROJ-1", "PROJ-2", "PROJ-6"],
                 "cycle_keys": ["PROJ-7", "PROJ-8"],
                 "blocked_pairs": [["PROJ-9", "PROJ-3"]],
                 "unreadable_link_key": "PROJ-10",
                 "raw_states": {"PROJ-1": "CODING", "PROJ-3": "DONE"},
                 "tracker_settings": {"done_statuses": "present"}},
    }


def condition_world(*, account_ids=("agent",), role_ids=(), group_ids=(),
                    permission_keys=(), operation="ALL", second=None,
                    can_administer=True):
    """A board whose Done transition is restricted, in the documented words.

    Who may make a transition is a rule of the transition's own condition group
    (`GET /workflows/search?expand=values.transitions`, `ConditionGroupConfiguration`
    -> `WorkflowRuleConfiguration.ruleKey`, `system:restrict-issue-transition`,
    with `parameters.accountIds`/`roleIds`/`groupIds`/`permissionKeys`): naming
    only the credential's own account is "owner only", adding a second account
    (the harness's) is not, a `roleIds` entry is a role and not an account, and
    `operation` is the group's own ANY or ALL. The statuses are the real words,
    two transitions lead to Done and one of them needs a `resolution`.

    `second` is a second condition group nested under `conditionGroups`.
    """
    # the documented shape of a rule's parameters: a comma-separated list in a
    # string ({"accountIds": "allow-reporter,5e68ac137d64450d01a77fa0"})
    parameters = {}
    if account_ids:
        parameters["accountIds"] = ",".join(account_ids)
    if role_ids:
        parameters["roleIds"] = ",".join(role_ids)
    if group_ids:
        parameters["groupIds"] = ",".join(group_ids)
    if permission_keys:
        parameters["permissionKeys"] = ",".join(permission_keys)
    group = {"operation": operation,
             "conditions": [{"id": "cond-1",
                             "ruleKey": "system:restrict-issue-transition",
                             "parameters": parameters}]}
    if second:
        group["conditionGroups"] = [copy.deepcopy(second)]
    world = suite_world()
    world["statuses"] = [{"name": "To Do", "category": "new"},
                         {"name": "In Progress", "category": "indeterminate"},
                         {"name": "Done", "category": "done"},
                         # the site carries a status of another project too
                         {"name": "Waiting for Support", "category": "new"}]
    world["projects"] = {"PROJ": {
        "id": "10001", "name": "Project",
        "issue_types": [{
            "id": "10001", "name": "Task",
            "statuses": [{"id": "1", "name": "To Do",
                          "statusCategory": {"key": "new"}},
                         {"id": "3", "name": "In Progress",
                          "statusCategory": {"key": "indeterminate"}},
                         {"id": "4", "name": "Done",
                          "statusCategory": {"key": "done"}}]}]}}
    # a status's `statusReference` is opaque; here it is the status's own id
    world["workflow_statuses"] = [
        {"id": "1", "name": "To Do", "reference": "1", "category": "new"},
        {"id": "3", "name": "In Progress", "reference": "3",
         "category": "indeterminate"},
        {"id": "4", "name": "Done", "reference": "4", "category": "done"}]
    world["workflows"] = [{
        "id": "wf-1", "name": "Software Simplified Workflow",
        "statuses": [{"reference": "1"},
                     {"reference": "3"},
                     {"reference": "4"}],
        "transitions": [
            {"id": "21", "name": "Start progress", "to": "3"},
            {"id": "31", "name": "Done", "to": "4",
             "conditions": copy.deepcopy(group)},
            {"id": "32", "name": "Done", "to": "4",
             "conditions": {"operation": "ALL", "conditions": [
                 {"id": "cond-2", "ruleKey": "system:restrict-issue-transition",
                  "parameters": {"permissionKeys": "TRANSITION_ISSUES"}}]}}]}]
    world["rule_config"] = [{
        "workflow": "Software Simplified Workflow",
        "conditions": [{"id": "rule-1",
                        "key": "system:restrict-issue-transition",
                        "configuration": {"value": json.dumps(parameters)}}]}]
    world["transitions"] = {
        "To Do": [{"id": "21", "to": "In Progress"},
                  {"id": "31", "to": "Done"},
                  {"id": "32", "to": "Done",
                   "fields": {"resolution": {"required": True}}}],
        "In Progress": [{"id": "31", "to": "Done"}]}
    world["tickets"] = {"PROJ-1": {"status": "To Do"},
                        "PROJ-3": {"status": "Done"}}
    world["hidden"] = []
    world["hidden_links"] = []
    world["can_administer"] = bool(can_administer)
    return world


class FileDouble:
    """`JiraHttpDouble` over a JSON file: two processes, one platform.

    A kill between the POST and the caller's record leaves the comment on the
    platform and the caller's ledger without it; only a double whose state
    outlives the process can show that. Each call rebuilds the platform from the
    same world and applies the file's snapshot, answers, and saves it back.
    """

    def __init__(self, path, world, *, site="acme.atlassian.net"):
        self.path = Path(path)
        self.world = copy.deepcopy(world)
        self.site = site
        self._double = self._load()

    def _load(self):
        double = JiraHttpDouble(copy.deepcopy(self.world), site=self.site)
        if self.path.exists():
            try:
                saved = json.loads(self.path.read_text(encoding="utf-8"))
            except ValueError:
                saved = None
            if isinstance(saved, dict):
                double.restore(saved.get("state") or {})
        return double

    def _save(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_text(json.dumps({"state": self._double.snapshot()},
                                        sort_keys=True), encoding="utf-8")

    def __call__(self, method, url, headers, body=None):
        # the world may have been rebound by the caller (a knob a test sets)
        self._double.site = self.site
        reply = self._double(method, url, headers, body)
        self._save()
        return reply

    def advance(self):
        self._double.advance()
        self._save()

    def snapshot(self):
        return self._double.snapshot()

    def restore(self, state):
        self._double.restore(state)
        self._save()

    def __getattr__(self, name):
        return getattr(self._double, name)
