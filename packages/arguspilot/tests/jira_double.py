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
| `PUT /issue/{key}` | **204**; 400 `"Field '…' cannot be set. It is not on the appropriate screen, or unknown."`; **409** when the edit meets another edit of the same issue (api-rest-api-3-issue-issueidorkey-put) |
| `GET /issue/{key}/changelog` | paged `startAt`/`maxResults`/`total`, `values[].items[]` with `field`/`fromString`/`toString`/`author.accountId` (api-rest-api-3-issue-issueidorkey-changelog-get) |
| `GET /field`, `GET /status` | the field descriptors (`id`, `name`) and the statuses with `statusCategory.key` |
| `GET /myself` | the account the credential belongs to (`accountId`); 401 without one |
| any request, rate limited | **429** with **`Retry-After` as a header** (and `X-RateLimit-*`), never a body field |

A **403** and a **409** happen only when the test sets them (`forbidden`,
`conflict`): the platform's own answers for a right the credential lacks and for
an edit that raced another, not a per-field version this API does not have.

Test code only: nothing here is imported by the product, no socket is opened.
"""
from __future__ import annotations

import copy
import json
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
        self.statuses = []
        self.transitions = {}
        self._comment_rows = {}
        self._history_rows = {}
        self._setting_rows = []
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
                                 "writable": bool(descriptor.get("writable"))}
        self.statuses = [dict(one) for one in world.get("statuses") or ()]
        self.transitions = copy.deepcopy(world.get("transitions") or {})
        self._setting_rows = [dict(one) for one in world.get("settings") or ()]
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
                {"id": str(1000 + index),
                 "author": {"accountId": one.get("by") or self.account},
                 "created": one.get("created") or "2026-12-20T10:00:00",
                 "body": one.get("body_adf") if one.get("body_adf") is not None
                 else adf(one.get("body") or "")}
                for index, one in enumerate(ticket.get("comments") or ())]
            for index, row in enumerate(self._comment_rows[key]):
                row["_seq"] = 0        # seeded history, visible to a search
            self._comment_id = 1000 + max(
                [len(self._comment_rows[key]) - 1, 0])
            self._history_rows[key] = [dict(one) for one in
                                       ticket.get("history") or ()]
        return self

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
        if self.bad_gateway:
            return _reply(502, None,
                          (("Content-Type", "text/html"),))
        if self.rate_limited > 0:
            self.rate_limited -= 1
            return _reply(429, {"errorMessages": []},
                          (("Retry-After", "1"),
                           ("X-RateLimit-Remaining", "0")))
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
                return self._issue_doc(key)
            if tail is None and method == "PUT":
                return self._put_fields(key, sent)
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

    #: The JQL this double understands: `field operator "value"`, optionally
    #: followed by `order by`. The OpenAPI file on `jql`: "this parameter
    #: requires a **bounded query**. A bounded query is a query with a search
    #: restriction" — `order by key desc` is its own example of an unbounded one,
    #: and a bare key has no restriction at all.
    OPERATORS = ("not in", "!~", "!=", ">=", "<=", "~", "=", ">", "<", "in")

    @classmethod
    def _bounded(cls, jql):
        """(field, operator, value) of the one restriction, or None if unbounded."""
        head = " ".join(str(jql or "").split())
        if not head:
            return None
        head = head.split(" order by ")[0].strip()
        padded = " %s " % head
        for operator in cls.OPERATORS:
            marker = " %s " % operator
            if marker in padded:
                field, _sep, value = padded.partition(marker)
                field, value = field.strip(), value.strip()
                if not field or not value:
                    return None
                if value.startswith('"') and value.endswith('"'):
                    return field, operator, value.strip('"')
                if operator in ("in", "not in") and value.startswith("(") \
                        and value.endswith(")"):
                    first = value[1:-1].split(",")[0].strip().strip('"')
                    if first:
                        return field, operator, first
                return None
        return None

    def _search_jql(self, sent):
        jql = str(sent.get("jql") or "")
        clause = self._bounded(jql)
        if clause is None:
            # 400: not a query the platform would run
            return _reply(400, {"errorMessages": [
                "The JQL query is not a bounded, well-formed query: %r" % (jql,)]})
        _field, _operator, needle = clause
        keys = [key for key in sorted(self.issues)
                if needle and any(needle in text_of(one["body"])
                                  and int(one.get("_seq") or 0)
                                  <= self.search_floor
                                  for one in self._comment_rows.get(key, ()))]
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

    def _post_comment(self, key, sent):
        if key not in self.issues:
            return self._missing(key)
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
             "by": self.account})
        return _reply(204, None)

    def _put_fields(self, key, sent):
        issue = self.issues.get(key)
        if issue is None:
            return self._missing(key)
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
            descriptor = self.fields.get(name)
            if descriptor is None:
                return _reply(400, {"errors": {name: (
                    "Field '%s' cannot be set. It is not on the appropriate "
                    "screen, or unknown." % name)}})
            if not descriptor["writable"]:
                return _reply(400, {"errors": {name: (
                    "Field '%s' cannot be set." % name)}})
            issue["fields"][name] = value
        return _reply(204, None)

    def _changelog(self, key, query):
        if key not in self.issues:
            return self._missing(key)
        start = int(query.get("startAt") or 0)
        size = int(query.get("maxResults") or self.page)
        rows = []
        for one in self._history_rows.get(key, []):
            rows.append({"created": "2026-12-20T10:00:00",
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
    return {
        "account": "agent",
        "fields": {"assignment": {"id": "customfield_10001", "writable": True},
                   "readonly": {"id": "customfield_10002", "writable": False}},
        "statuses": [{"name": "CODING", "category": "indeterminate"},
                     {"name": "VERIFY", "category": "indeterminate"},
                     {"name": "REVIEW", "category": "indeterminate"},
                     {"name": "DONE", "category": "done"}],
        "transitions": {"CODING": [{"id": "11", "to": "VERIFY"},
                                   {"id": "21", "to": "REVIEW"},
                                   {"id": "31", "to": "DONE"}],
                        "VERIFY": [{"id": "21", "to": "REVIEW"}],
                        "REVIEW": [{"id": "31", "to": "DONE"}]},
        "settings": [{"name": "done_statuses", "state": "present",
                      "value": "DONE"}],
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
