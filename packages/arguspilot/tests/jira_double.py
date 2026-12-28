#!/usr/bin/env python3
"""jira_double — the smallest Jira Cloud platform at the transport seam (TRK-2#0).

`jira_adapter.JiraTrackerAdapter(transport=...)` speaks one seam: `view`,
`comments`, `search`, `comment`, `transition`, `set_field`, `read_field`,
`settings`, `history` and `seed` (the live `AccliTransport` answers exactly these
over the `accli` CLI, which is itself a thin shell over Atlassian REST v3). This
double answers **Jira's own** shapes: each seam call is a REST v3 request whose
endpoint, payload, status codes and paging are the documentation's, not this
repository's expectations — so a place where the adapter reads something Jira
never sends is a finding on `jira_adapter.py`.

The endpoints, cited where each is used (Atlassian Cloud REST v3):

  * `GET  /rest/api/3/issue/{issueIdOrKey}` — the issue with its `fields`
    (`summary`, `status.name`, `description` as ADF, `issuelinks`); 200, or 404
    `{"errorMessages": [...]}` for an issue that is not there.
    api-group-issues — `api-rest-api-3-issue-issueidorkey-get`
  * `GET  /rest/api/3/issue/{key}/comment` — paged: `startAt`, `maxResults`,
    `total`, `comments`; 200, 404.
    api-group-issue-comments — `api-rest-api-3-issue-issueidorkey-comment-get`
  * `POST /rest/api/3/issue/{key}/comment` — the comment body is **ADF** in v3;
    201 with the created comment; 400 on a body that is not a document.
    api-group-issue-comments — `api-rest-api-3-issue-issueidorkey-comment-post`
  * `GET  /rest/api/3/issue/{key}/transitions` — the transitions this issue may
    take now: `{"transitions": [{"id", "name", "to": {"name"}}]}`; 200, 404.
  * `POST /rest/api/3/issue/{key}/transitions` — `{"transition": {"id"}}`; 204,
    or 400 `"Transition id '…' is not valid for this issue."` when the status is
    not offered from the issue's own status.
    api-group-issues — `api-rest-api-3-issue-issueidorkey-transitions-get`/-post
  * `PUT  /rest/api/3/issue/{key}` — `{"fields": {"<id or name>": value}}`; 204,
    400 `"Field '…' cannot be set. It is not on the appropriate screen, or
    unknown."` for a field the platform will not write, 404 for no issue, and
    **409** when a version the caller holds is stale.
    api-group-issues — `api-rest-api-3-issue-issueidorkey-put`
  * `GET  /rest/api/3/issue/{key}?expand=changelog` — the change history
    (`changelog.histories[].items[]` with `field: "status"`, `fromString`,
    `toString`, `author.accountId`); 200, 404.
  * `GET  /rest/api/3/search` — `jql`, `startAt`, `maxResults`, `fields`;
    `{"startAt", "maxResults", "total", "issues": [...]}`; 200, 400 for a JQL
    the platform does not parse. (`accli comment list --jql` composes this with
    the comments read; there is no cross-issue comment endpoint in REST.)
    api-group-issue-search — `api-rest-api-3-search-get`
  * `GET  /rest/api/3/field` — every field descriptor, `id` and `name`.
  * `GET  /rest/api/3/status` — every status with its category
    (`statusCategory.key` is `done` for a done status).
  * `GET  /rest/api/3/myself` — the authenticated account (`accountId`); 401
    when the credential is not there.
    api-group-myself — `api-rest-api-3-myself-get`
  * **429** with `Retry-After` on any endpoint while the platform is rate
    limiting (the "Rate limiting" page of the same documentation).

When a call the seam makes has no REST v3 endpoint behind it, the double says so
in its own words rather than inventing one.

Test code only: nothing here is imported by the product, and no call leaves the
process.
"""
from __future__ import annotations

import copy
import json

ADF_DOC = "doc"


def adf(text):
    """A paragraph document, the only body shape REST v3 accepts for a comment."""
    if not text:
        return {"type": ADF_DOC, "version": 1, "content": []}
    return {"type": ADF_DOC, "version": 1,
            "content": [{"type": "paragraph",
                         "content": [{"type": "text", "text": str(text)}]}]}


def text_of(document):
    """The text of an ADF document (the one shape v3 sends)."""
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


class JiraRefused(RuntimeError):
    """A refusal Jira itself would answer: a status code and its payload."""

    def __init__(self, status, payload):
        self.status = status
        self.payload = payload
        detail = payload.get("errorMessages") or payload.get("errors") or payload
        super().__init__("%d: %s" % (status, json.dumps(detail)[:300]))


class JiraTransport:
    """The seam `JiraTrackerAdapter` takes, answering REST v3 (see the module)."""

    #: v3's default page for a comment read is 50; a smaller one here makes a
    #: caller that forgets to page lose a row in plain sight.
    PAGE = 2

    def __init__(self, world=None, *, account="agent", page=None):
        self.account = account
        self.page = self.PAGE if page is None else page
        self.issues = {}
        self.fields = {}          # name -> {"id", "writable"}
        self.statuses = []        # [{"name", "category"}]
        self.transitions = {}     # status -> [{"id", "to"}]
        self._comment_rows = {}        # key -> [comment]
        self._history_rows = {}         # key -> [row]
        self._setting_rows = []        # setting rows, as the project states them
        self.rate_limited = 0     # answer 429 this many times, then behave
        self.stale = set()        # field names whose write answers 409
        self.calls = []
        self._comment_id = 1000
        self._seed = {}
        if world is not None:
            self.load(world)

    # -- the world ---------------------------------------------------------
    def load(self, world):
        """Build the platform from one document (see `suite_world`)."""
        world = copy.deepcopy(world)
        self._seed = dict(world.get("seed") or {})
        for name, descriptor in (world.get("fields") or {}).items():
            self.fields[name] = {"id": descriptor.get("id"),
                                 "writable": bool(descriptor.get("writable"))}
        self.statuses = [dict(one) for one in world.get("statuses") or ()]
        self.transitions = copy.deepcopy(world.get("transitions") or {})
        self._setting_rows = [dict(one) for one in world.get("settings") or ()]
        for key in world.get("hidden") or ():
            # no field-level restriction exists: an issue whose links the
            # credential may not see is an issue it may not see at all (404)
            self.issues.pop(key, None)
        for key, ticket in (world.get("tickets") or {}).items():
            if key in (world.get("hidden") or ()):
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
                    # GET /rest/api/3/issue — `issuelinks` is a field like any
                    # other: [] when the issue has none, never absent
                    "issuelinks": [dict(one) for one in ticket.get("links") or ()],
                    **{name: value
                       for name, value in (ticket.get("custom") or {}).items()},
                },
            }
            self._comment_rows[key] = [
                {"id": str(1000 + index), "author": {"accountId": one.get("by")
                                                     or self.account},
                 "created": one.get("created") or "2026-12-20T10:00:00",
                 "body": one.get("body_adf") if one.get("body_adf") is not None
                 else adf(one.get("body") or "")}
                for index, one in enumerate(ticket.get("comments") or ())]
            self._comment_id = 1000 + len(self._comment_rows[key]) - 1
            self._history_rows[key] = [dict(one) for one in ticket.get("history") or ()]
        if world.get("stale_fields"):
            self.stale = set(world["stale_fields"])
        if world.get("rate_limited"):
            self.rate_limited = int(world["rate_limited"])
        return self

    def seed(self):
        """The suite's own seed: the world above, in the shapes it names."""
        return dict(self._seed)

    # -- REST --------------------------------------------------------------
    def _limit(self, path):
        if self.rate_limited > 0:
            self.rate_limited -= 1
            raise JiraRefused(429, {"errorMessages": [],
                                    "Retry-After": "1"})
        return path

    def _issue(self, key):
        found = self.issues.get(str(key))
        if found is None:
            # GET /rest/api/3/issue/{issueIdOrKey} — 404
            raise JiraRefused(404, {"errorMessages": [
                "Issue does not exist or you do not have permission to see it."]})
        return found

    def request(self, method, path, *, params=None, body=None):
        """One REST v3 request: (status, payload), or `JiraRefused`."""
        self.calls.append((method, path))
        self._limit(path)
        parts = [one for one in path.split("?")[0].split("/") if one]
        # /rest/api/3/...
        if parts[:3] != ["rest", "api", "3"]:
            raise JiraRefused(404, {"errorMessages": ["no such endpoint"]})
        rest = parts[3:]
        params = dict(params or {})
        if method == "GET" and rest == ["myself"]:
            if not self.account:
                raise JiraRefused(401, {"errorMessages": ["Unauthorized"]})
            return 200, {"accountId": self.account, "displayName": "the double"}
        if method == "GET" and rest == ["field"]:
            return 200, [{"id": one["id"], "name": name, "custom": True}
                         for name, one in sorted(self.fields.items())]
        if method == "GET" and rest == ["status"]:
            return 200, [{"name": one["name"],
                          "statusCategory": {"key": one.get("category") or
                                             "indeterminate"}}
                         for one in self.statuses]
        if method == "GET" and rest == ["search"]:
            return self._search(params)
        if rest and rest[0] == "issue":
            key = rest[1]
            if len(rest) == 2 and method == "GET":
                issue = self._issue(key)
                payload = copy.deepcopy(
                    {one: issue[one] for one in ("id", "key")})
                payload["fields"] = copy.deepcopy(issue["fields"])
                if params.get("expand") == "changelog":
                    payload["changelog"] = {"histories": [
                        {"created": "2026-12-20T10:00:00",
                         "author": {"accountId": one.get("by") or self.account},
                         "items": [{"field": "status",
                                    "fromString": one.get("from"),
                                    "toString": one.get("to")}]}
                        for one in self._history_rows.get(key, [])]}
                return 200, payload
            if len(rest) == 2 and method == "PUT":
                return self._set_fields(key, body)
            if len(rest) == 3 and rest[2] == "comment":
                if method == "GET":
                    return self._comments(key, params)
                if method == "POST":
                    return self._comment(key, body)
            if len(rest) == 3 and rest[2] == "transitions":
                if method == "GET":
                    return self._transitions(key)
                if method == "POST":
                    return self._transition(key, body)
        raise JiraRefused(404, {"errorMessages": ["no such endpoint"]})

    def _search(self, params):
        """GET /rest/api/3/search — the issues the JQL names, paged."""
        jql = str(params.get("jql") or "")
        keys = []
        for key, issue in self.issues.items():
            if jql and key in jql:
                keys.append(key)
                continue
            # `text ~ "..."` / `comment ~ "..."`: the words the issues carry
            needle = jql.split('"')[1] if '"' in jql else ""
            if needle and any(needle in text_of(one["body"])
                              for one in self._comment_rows.get(key, ())):
                keys.append(key)
        start = int(params.get("startAt") or 0)
        size = int(params.get("maxResults") or self.page)
        rows = []
        for key in sorted(keys)[start:start + size]:
            issue = self.issues[key]
            rows.append({"id": issue["id"], "key": key, "fields": {
                "summary": issue["fields"]["summary"],
                "status": issue["fields"]["status"]}})
        return 200, {"startAt": start, "maxResults": size, "total": len(keys),
                     "issues": rows}

    def _comments(self, key, params):
        """GET /rest/api/3/issue/{key}/comment — paged by startAt/maxResults."""
        self._issue(key)
        start = int(params.get("startAt") or 0)
        size = int(params.get("maxResults") or self.page)
        rows = self._comment_rows.get(key, [])
        return 200, {"startAt": start, "maxResults": size, "total": len(rows),
                     "comments": copy.deepcopy(rows[start:start + size])}

    def _comment(self, key, body):
        """POST /rest/api/3/issue/{key}/comment — ADF only, 201 with the row."""
        self._issue(key)
        document = (body or {}).get("body")
        if not isinstance(document, dict) or document.get("type") != ADF_DOC:
            raise JiraRefused(400, {"errorMessages": [
                "The comment body is not a document (ADF is required in v3)."]})
        self._comment_id += 1
        row = {"id": str(self._comment_id),
               "author": {"accountId": self.account},
               "created": "2026-12-20T10:00:00", "body": document}
        self._comment_rows.setdefault(key, []).append(row)
        return 201, copy.deepcopy(row)

    def _transitions(self, key):
        """GET /rest/api/3/issue/{key}/transitions — offered from this status."""
        issue = self._issue(key)
        status = issue["fields"]["status"]["name"]
        offered = self.transitions.get(status) or []
        return 200, {"transitions": [{"id": one["id"], "name": one["to"],
                                      "to": {"name": one["to"]}}
                                     for one in offered]}

    def _transition(self, key, body):
        """POST /rest/api/3/issue/{key}/transitions — 204, or 400 not offered."""
        issue = self._issue(key)
        status = issue["fields"]["status"]["name"]
        wanted = str(((body or {}).get("transition") or {}).get("id") or "")
        offered = {one["id"]: one for one in self.transitions.get(status) or []}
        if wanted not in offered:
            raise JiraRefused(400, {"errorMessages": [
                "Transition id '%s' is not valid for this issue." % wanted]})
        target = offered[wanted]["to"]
        self._history_rows.setdefault(key, []).append(
            {"field": "status", "from": status, "to": target,
             "by": self.account})
        issue["fields"]["status"] = {"name": target}
        return 204, None

    def _set_fields(self, key, body):
        """PUT /rest/api/3/issue/{key} — 204, 400 unknown/unwritable, 409 stale."""
        issue = self._issue(key)
        fields = (body or {}).get("fields")
        if not isinstance(fields, dict) or not fields:
            raise JiraRefused(400, {"errors": {"fields": "no fields to set"}})
        for name, value in fields.items():
            descriptor = self.fields.get(name)
            if descriptor is None:
                raise JiraRefused(400, {"errors": {name: (
                    "Field '%s' cannot be set. It is not on the appropriate "
                    "screen, or unknown." % name)}})
            if not descriptor["writable"] or name in self.stale:
                raise JiraRefused(409 if name in self.stale else 400, {
                    "errors": {name: ("Field '%s' cannot be set: a version the "
                                      "caller holds is stale" % name
                                      if name in self.stale else
                                      "Field '%s' cannot be set." % name)}})
            issue["fields"][name] = value
        return 204, None

    # -- the seam the adapter speaks --------------------------------------
    def _pages(self, read, key):
        """Page a comment read the way `accli --paginate` does (startAt loop)."""
        out, start = [], 0
        while True:
            status, payload = read(key, {"startAt": start,
                                         "maxResults": self.page})
            out.extend(payload["comments"])
            start += len(payload["comments"])
            if not payload["comments"] or start >= payload["total"]:
                return out

    def view(self, key):
        _status, payload = self.request("GET", "/rest/api/3/issue/%s" % key)
        return payload

    def comments(self, key):
        return self._pages(lambda one, params: self.request(
            "GET", "/rest/api/3/issue/%s/comment" % one, params=params), key)

    def search(self, jql):
        """`accli comment list --jql`: the issues, then their matching comments."""
        needle = jql if not isinstance(jql, str) else jql
        status, payload = self.request("GET", "/rest/api/3/search",
                                       params={"jql": 'comment ~ "%s"' % needle,
                                               "maxResults": self.page})
        rows = []
        while True:
            for issue in payload.get("issues") or ():
                for row in self._comment_rows.get(issue["key"], ()):
                    if str(needle) in text_of(row["body"]):
                        rows.append(dict(copy.deepcopy(row),
                                         ticketKey=issue["key"]))
            start = payload["startAt"] + len(payload["issues"])
            if not payload["issues"] or start >= payload["total"]:
                return rows
            _status, payload = self.request(
                "GET", "/rest/api/3/search",
                params={"jql": 'comment ~ "%s"' % needle, "startAt": start,
                        "maxResults": self.page})

    def comment(self, key, body):
        # `accli comment add --body` takes text and builds the ADF v3 demands
        document = body if isinstance(body, dict) else adf(body)
        _status, payload = self.request(
            "POST", "/rest/api/3/issue/%s/comment" % key,
            body={"body": document})
        return {"id": payload["id"]}

    def transition(self, key, state):
        _status, payload = self.request(
            "GET", "/rest/api/3/issue/%s/transitions" % key)
        for one in payload["transitions"]:
            if one["to"]["name"] == state:
                self.request("POST", "/rest/api/3/issue/%s/transitions" % key,
                             body={"transition": {"id": one["id"]}})
                return {"key": key, "state": state}
        raise JiraRefused(400, {"errorMessages": [
            "Transition id '%s' is not valid for this issue." % state]})

    def set_field(self, key, field, value):
        _status, _payload = self.request(
            "PUT", "/rest/api/3/issue/%s" % key, body={"fields": {field: value}})
        return {"id": "%s/%s" % (key, field)}

    def read_field(self, key, field):
        _status, payload = self.request("GET", "/rest/api/3/issue/%s" % key)
        return payload["fields"].get(field)

    def settings(self):
        return [dict(one) for one in self._setting_rows]

    def history(self, key):
        _status, payload = self.request(
            "GET", "/rest/api/3/issue/%s" % key, params={"expand": "changelog"})
        rows = []
        for entry in (payload.get("changelog") or {}).get("histories") or ():
            for item in entry.get("items") or ():
                rows.append({"field": item["field"], "from": item.get("fromString"),
                             "to": item.get("toString"),
                             "by": (entry.get("author") or {}).get("accountId"),
                             "at_ms": 0})
        return rows


def suite_world():
    """The board the frozen suite asks for, in REST shapes (one world, one seed).

    It is the same world the scene tests declare, restated as Jira holds it:
    statuses with a done category, Blocks links, custom fields by id, the plan
    note as an ADF comment, and a ticket whose links are not there at all.
    """
    blocked = {"type": {"name": "Blocks"}, "inwardIssue": {"key": "PROJ-3"}}
    cycle_a = {"type": {"name": "Blocks"}, "inwardIssue": {"key": "PROJ-8"}}
    cycle_b = {"type": {"name": "Blocks"}, "inwardIssue": {"key": "PROJ-7"}}
    tickets = {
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
    }
    hidden = ["PROJ-10"]
    return {
        "account": "agent",
        "fields": {"assignment": {"id": "customfield_10001", "writable": True},
                   "readonly": {"id": "customfield_10002", "writable": False}},
        "statuses": [{"name": "CODING", "category": "indeterminate"},
                     {"name": "REVIEW", "category": "indeterminate"},
                     {"name": "DONE", "category": "done"}],
        # the project's workflow: what an issue may become from where it stands
        "transitions": {"CODING": [{"id": "11", "to": "VERIFY"},
                                   {"id": "21", "to": "REVIEW"},
                                   {"id": "31", "to": "DONE"}],
                        "VERIFY": [{"id": "21", "to": "REVIEW"}],
                        "REVIEW": [{"id": "31", "to": "DONE"}]},
        "settings": [{"name": "done_statuses", "state": "present", "value": "DONE"},
                     {"name": "owner_only:DONE", "state": "present",
                      "value": "owner only"},
                     {"name": "transition_automations_off", "state": "present",
                      "value": "off"},
                     {"name": "smart_commits_off", "state": "unknown",
                      "value": None}],
        "tickets": tickets, "hidden": hidden,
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
                 "tracker_settings": {"done_statuses": "present",
                                      "owner_only:DONE": "present",
                                      "transition_automations_off": "present",
                                      "smart_commits_off": "unknown"}},
    }
