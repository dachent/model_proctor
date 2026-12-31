"""Jira tracker adapter: the `TrackerAdapter` of `core/interfaces.py`, over Jira
Cloud's REST v3 (the transport below, on the one callable HTTP seam).

arguspilot source: dachent/argus-pilot@591a5e2873262a1f1e14dc4b31e4882d6aea9321
source path: src/jira_plan.py (the live read path; this module adds the tracker
surface and no second transport).

What the interface fixes, and what holds it here:

  * `read_ticket` binds the key it was asked for and reports the tracker's own
    status text; `state` is never translated. Dependencies are the keys that must
    be complete first, read only from the project's configured blocks link (name
    and direction given at construction); a link list that cannot be read makes
    the ticket unreadable, never dependency-free.
  * every write carries an intent key (`bvh:<intent id>`, LED-4) and is idempotent
    by what stands on the ticket: the status already at its target is not changed
    again, a note with this key is not posted twice, and the next call makes only
    the missing step. `lookup_by_key` answers the kind of what it found
    (`comment`, `plan`, `transition`, `field`) and only from a recognised answer --
    an error body, another key or a missing page is never "absent".
  * `transition`, `publish_plan` and `set_field` read the platform back and report
    what they read.
  * a field write reads a version first and writes over it (`VERSION_CONFLICT`,
    nothing written); the value alone is the body, the key lives in a note written
    **after** it, and `lookup_by_key` for a field hashes the value read now.
  * `list_ready` filters the finished tickets first and pages until an empty page;
    a key it cannot read is named in the refusal.
  * an answer is decoded in one place: `_listing`. A failure carries the exception's
    type, a status and the ticket -- never the platform's text.

Stdlib only, Python 3.10.
"""
import base64
import datetime
import hashlib
import json
import os
import re
import sys
import urllib.parse

_HERE = os.path.dirname(os.path.abspath(__file__))
_CORE = os.path.join(_HERE, os.pardir, os.pardir, "core")
for _path in (_HERE, os.path.abspath(_CORE), os.path.join(_HERE, "gov")):
    if _path not in sys.path:
        sys.path.insert(0, _path)

import interfaces as ifc  # noqa: E402
import tracker_text  # noqa: E402
import jira_plan  # noqa: E402  (the port's one live read path)
import selftest_gate  # noqa: E402
import state_schema as schema  # noqa: E402

INTERFACE = "TrackerAdapter"
CONTROLS = ("ctl-s6-adapter-key-binding", "ctl-s6-adapter-ticket-vocabulary")

#: The documented base path of Jira Cloud's REST v3 (every call below is one of
#: the endpoints in Atlassian's REST v3 reference, cited at the call).
BASE_PATH = "/rest/api/3"
#: The enhanced search's page size (`maxResults` ≤ 5000 on `/search/jql`); 100
#: keeps one answer small and the page count visible in the store's own counts.
SEARCH_PAGE = 100
COMMENT_PAGE = 100
CHANGELOG_PAGE = 100

_SELFTEST_TOKEN = selftest_gate.mint()
NOTE_KINDS = ("comment", "plan", "transition", "field")
INTENT_PREFIX = "bvh:"
DEFAULT_BLOCKS_LINK = {"name": "Blocks", "direction": "inward"}
DEFAULT_DONE_STATUSES = ("DONE",)


def selftest_token():
    return _SELFTEST_TOKEN


def _selftest_mode():
    raw = os.environ.get(selftest_gate.ENV, "")
    return _SELFTEST_TOKEN in raw.split(",")


def transition_note(key, state, source_id):
    return "transition: %s -> %s (source %s)" % (key, state, source_id)


def comment_body(key, text):
    """The exact bytes a comment posts before its key line: its note and its text.

    One builder, as `plan_body` is for plans: a caller that stores this as the
    writer's body and the adapter's own post are the same bytes (the key line is
    appended once, at the end, by whoever posts), so a lost reply settles by the
    content hash instead of staying in doubt. Export it, never rebuild it.
    """
    text = text or ""
    return "comment: %s%s" % (key, (" " + text) if text.strip() else "")


#: `comment_body`'s older name, kept for its callers.
comment_note = comment_body


def comment_text(body, intent_key=None):
    """The caller's own text of a posted comment: this adapter's marker off.

    The inverse of `comment_body`, and the one function both sides use (r27 2):
    `comment_body(key, text)` puts `comment: <ticket>` and the text on the first
    line, with the key line after. Reading the platform's body back with this
    gives the text the caller passed -- so a hash computed here is the platform's
    answer, never this process's memory, and it holds across a restart. A caller
    that passed a ready note keeps that note whole: the marker comes off once.
    """
    lines = (body or "").splitlines()
    if lines and intent_key and lines[-1].strip().split(" ", 1)[0] == intent_key:
        lines = lines[:-1]
    if lines and lines[0].startswith("comment: "):
        rest = lines[0][len("comment: "):]
        parts = rest.split(" ", 1)
        lines = [(parts[1] if len(parts) == 2 else "")] + lines[1:]
    return "\n".join(lines)


def plan_note(key, digest):
    return "plan: %s %s" % (key, digest)


def plan_body(key, plan):
    """The exact body a plan publish writes: its note, its text, then its key.

    A caller that stores this as the writer's body and the adapter's own post are the
    same bytes, so a lost reply settles by the key instead of staying in doubt. Export
    it, never rebuild it.
    """
    text = getattr(plan, "body", None) or ""
    note = plan_note(key, getattr(plan, "digest", None) or "")
    body = note + ("\n" + text if text else "")
    return body.rstrip("\n") + "\n"


def field_note(key, field, value):
    return "field: %s %s=%s" % (key, field, value)


def _jql_phrase(jql):
    """The text inside a `text ~ "<phrase>"` JQL, or the JQL as it came."""
    match = re.search(r'text\s*~\s*"((?:[^"\\]|\\.)*)"', str(jql or ""))
    if match is None:
        return str(jql or "")
    return match.group(1).replace('\\"', '"').replace("\\\\", "\\")


def _jql_for(intent_key):
    """The one key as a JQL phrase (r23 6): `text ~ "<key>"`.

    A bare key is not valid JQL; inside a quoted phrase it is a text match, and
    the transport binds it to the project (a bounded query) and orders it.
    """
    escaped = str(intent_key or "").replace("\\", "\\\\").replace('"', '\\"')
    return 'text ~ "%s"' % escaped


def kind_of_body(text):
    head = (text or "").strip()
    if not head:
        return None
    token = head.splitlines()[0].split(":", 1)[0].strip().lower()
    return token if token in NOTE_KINDS else None


def intent_key_in(text):
    """The first token of the object's key line -- the key, never its payload."""
    for line in reversed((text or "").splitlines()):
        line = line.strip()
        if line.startswith(INTENT_PREFIX) and len(line) > len(INTENT_PREFIX):
            return line.split(" ", 1)[0].split("\t", 1)[0]
    return None


def key_line(intent_key, digest=None):
    """The one line a write ends with: its key, and a plan's digest beside it."""
    return intent_key if not digest else "%s %s" % (intent_key, digest)


def _text(value):
    return value if isinstance(value, str) else ""


def _comment_id(value):
    """A comment's id as text: a platform that numbers them still names one."""
    if isinstance(value, bool):
        return ""
    if isinstance(value, int):
        return str(value)
    return _text(value).strip()


def _asked(transport, call, name, key=None, *args, **kwargs):
    """One place a transport call is made: any failure is a typed refusal, no text."""
    try:
        return getattr(transport, name)(*args, **kwargs)
    except ifc.InterfaceRefused:
        raise
    except BaseException as exc:
        if isinstance(exc, (KeyboardInterrupt, SystemExit)):
            raise
        raise _refused(call, ifc.ADAPTER_UNKNOWN, exc, key) from None


#: The calls that only read: a platform's 400 to one of these is the adapter's
#: query, not a write the caller asked for (r31).
_READ_CALLS = ("view", "comments", "history", "search", "read_field",
               "read_settings", "myself", "read_ticket")


def _refused(call, code, exc=None, key=None):
    if isinstance(exc, ifc.InterfaceRefused):
        # r31: a typed refusal keeps its own code and its own words -- a 413, a
        # 422 or the platform's archived-project message is not flattened into
        # "the credential is refused"
        return exc
    detail = type(exc).__name__ if exc is not None else code
    status = getattr(exc, "status", None) or getattr(exc, "status_code", None)
    if status is not None:
        detail += " (status %s)" % status
    if key:
        detail += " on %s" % key
    return ifc.InterfaceRefused(INTERFACE, call, code, detail)


LIST_KEYS = ("comments", "results", "values", "issues")


def _page(document):
    """(rows, total, more) of one page of a listing, or None when it is not one.

    An error answer -- an `error` key, `errorMessages`, a numeric status of 400 or
    more -- is not a listing. A page that says it is not the last and names no next
    page, or that carries fewer rows than its own total with no next page, is a
    listing this reader cannot see the end of: not known, never "all of them".
    """
    if isinstance(document, list):
        rows = document
        total = None
        more = False
    elif isinstance(document, dict):
        if "error" in document or document.get("errorMessages"):
            return None
        status = document.get("status")
        if isinstance(status, int) and not isinstance(status, bool) and status >= 400:
            return None
        rows = None
        for name in LIST_KEYS:
            if isinstance(document.get(name), list):
                rows = document[name]
                break
        if rows is None:
            return None
        total = document.get("total")
        if isinstance(total, bool) or not isinstance(total, int):
            total = None
        token = document.get("nextPageToken") or document.get("next")
        more = document.get("isLast") is False and bool(token)
        if document.get("isLast") is False and not token:
            return None
        if total is not None and len(rows) < total and not token \
                and document.get("isLast") is not False:
            return None
    else:
        return None
    if any(not isinstance(row, dict) for row in rows):
        return None
    return rows, total, more


def _is_page(document):
    """A page envelope names rows, an error, a total or its place in a sequence."""
    if not isinstance(document, dict):
        return False
    names = set(LIST_KEYS) | {"error", "errorMessages", "isLast", "total",
                             "nextPageToken", "next", "status"}
    return bool(names & set(document))


def _listing(answer):
    """Every row of a recognised listing, pages included, or None -- never "empty"."""
    if isinstance(answer, list) and not any(_is_page(one) for one in answer):
        answer = [answer]
    documents = answer if isinstance(answer, list) else [answer]
    if not documents:
        return []
    rows = []
    for index, document in enumerate(documents):
        page = _page(document)
        if page is None:
            return None
        rows.extend(page[0])
        if page[2] and index == len(documents) - 1:
            return None
    return rows


def _digest(text):
    return hashlib.sha256((text or "").encode("utf-8")).hexdigest()


def _moment(value):
    """Seconds since the epoch (UTC) of a timestamp, or None when unreadable."""
    text = str(value or "").strip()
    if not text:
        return None
    try:
        return float(text)
    except ValueError:
        pass
    cleaned = text.replace("Z", "+00:00")
    if re.search(r"[+-]\d{4}$", cleaned):
        cleaned = cleaned[:-2] + ":" + cleaned[-2:]
    try:
        moment = datetime.datetime.fromisoformat(cleaned)
    except ValueError:
        return None
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=datetime.timezone.utc)
    return moment.timestamp()


def blocks_link(configured=None):
    if configured is None:
        return dict(DEFAULT_BLOCKS_LINK)
    if not isinstance(configured, dict):
        raise ifc.InterfaceRefused(INTERFACE, "start", ifc.ARGUMENT_MISSING,
                                   "blocks_link is an object with a name and a "
                                   "direction")
    name = configured.get("name")
    direction = configured.get("direction")
    if not isinstance(name, str) or not name.strip():
        raise ifc.InterfaceRefused(INTERFACE, "start", ifc.ARGUMENT_MISSING,
                                   "blocks_link names no link")
    if direction not in ("inward", "outward"):
        raise ifc.InterfaceRefused(INTERFACE, "start", ifc.PREDICATE_EXPRESSION,
                                   "blocks_link's direction is inward or outward")
    return {"name": name.strip(), "direction": direction}


def _statuses(values):
    if values is None:
        return tuple(DEFAULT_DONE_STATUSES)
    if isinstance(values, str) or not isinstance(values, (list, tuple)):
        raise ifc.InterfaceRefused(INTERFACE, "start", ifc.ARGUMENT_MISSING,
                                   "done_statuses is a list of status texts")
    return tuple(str(one) for one in values)


class JiraHttpTransport:
    """Jira Cloud REST v3 over the one callable seam (TRK-2, E2E-A's r32 seam).

    `call(method, url, headers, body) -> Reply`, where `Reply` carries `status`,
    `body` (bytes) and `header(name)` -- the same shape `gov/http_transport.py`
    answers and `bar/hosts.py` reads. The base is `https://<site>/rest/api/3`.
    Every verb below is one endpoint of Atlassian's **current** REST v3
    reference (read 2026-12-28):

      * `view` -- Get issue, `GET /issue/{issueIdOrKey}`
        (api-group-issues `#api-rest-api-3-issue-issueidorkey-get`);
      * `comments` -- Get comments, `GET /issue/{key}/comment`,
        `startAt`/`maxResults`/`total` (`#api-rest-api-3-issue-issueidorkey-comment-get`);
      * `comment` -- Add comment, `POST /issue/{key}/comment`, the body in ADF
        (`#api-rest-api-3-issue-issueidorkey-comment-post`);
      * `search` -- Search for issues using JQL (enhanced), `POST /search/jql`,
        `nextPageToken`/`isLast`, **no `total`** (api-group-issue-search
        `#api-rest-api-3-search-jql-post`); the retired `/rest/api/3/search` is
        gone (410, CHANGE-2046) and is never called;
      * `transition` -- Get transitions, `GET /issue/{key}/transitions`
        `?expand=transitions.fields` (its required fields are refused by name
        before the POST), then Transition issue,
        `POST /issue/{key}/transitions`;
      * `set_field` -- Edit issue, `PUT /issue/{key}` (409 when the edit
        conflicts, named as such);
      * `history` -- Get changelogs, `GET /issue/{key}/changelog`, paged;
      * `read_field` -- Get issue's `fields` (`GET /issue/{key}?fields={field}`);
      * `settings` -- Get all statuses, `GET /status`: `done_statuses` from the
        statuses whose `statusCategory.key` is `done`; a workflow condition (who
        may transition) and a Jira automation are **not** shown by REST, so
        `owner_only:<status>`, `transition_automations_off` and
        `smart_commits_off` are `unknown`, never `present`;
      * `myself` -- Get current user, `GET /myself` (the account a write is made
        as, AUT-2).

    Rate limiting is the platform's own: a 429 carries `Retry-After` **as a
    header** (Atlassian's rate-limiting page; `X-RateLimit-*` beside it), and it
    is refused `LOCK_HELD` naming the seconds. 401/403 is a refused credential,
    404 "not found or not visible", 400 the platform's own `errors` names, 410
    the removed endpoint. No token, header or body ever appears in a detail: the
    detail names the call, the status and the platform's error *fields*.

    A token is read from `credential()` at each exchange (a profile's command,
    already cached by its reader) and put only in this request's Authorization
    header; `account` is the API account's e-mail, a name.
    """

    def __init__(self, transport, site, *, account="", credential=None,
                 page_size=COMMENT_PAGE, search_page=SEARCH_PAGE,
                 project="", owner="", owner_account="", cloud_id=""):
        if not callable(transport):
            raise ifc.InterfaceRefused(
                INTERFACE, "start", ifc.ARGUMENT_MISSING,
                "the transport seam is a callable (method, url, headers, body)")
        text = str(site or "").strip()
        if not re.fullmatch(r"https://[A-Za-z0-9][A-Za-z0-9-]*\.atlassian\.net", text):
            raise ifc.InterfaceRefused(
                INTERFACE, "start", ifc.ARGUMENT_MISSING,
                "the site is https://<label>.atlassian.net exactly (no user info, "
                "port, query, fragment or path), not %r" % (site,))
        self._http = transport
        self.site = text
        self.account = str(account or "").strip()
        if not self.account:
            raise ifc.InterfaceRefused(
                INTERFACE, "start", ifc.ARGUMENT_MISSING,
                "no account: Jira reads Basic <account e-mail>:<api token>, and "
                "no request is made without one")
        if not callable(credential):
            raise ifc.InterfaceRefused(
                INTERFACE, "start", ifc.ARGUMENT_MISSING,
                "no credential reader: an API token is read per exchange and no "
                "request is made without one")
        self._credential = credential
        self.project = str(project or "").strip()
        self.owner = str(owner or "").strip()
        self.cloud_id = str(cloud_id or "").strip()
        #: the owner's own accountId (r24 1): only this one counts as the
        #: owner in a transition condition; a login name is no accountId
        self._owner_account = str(owner_account or "").strip()
        for name, value in (("page_size", page_size), ("search_page", search_page)):
            if isinstance(value, bool) or not isinstance(value, int) or value < 1:
                raise ifc.InterfaceRefused(INTERFACE, "start",
                                           ifc.ARGUMENT_MISSING,
                                           "%s is a positive count" % name)
        self.page_size = int(page_size)
        self.search_page = int(search_page)

    # -- the one exchange ---------------------------------------------------
    def _url(self, path, query=()):
        url = self.site + BASE_PATH + path
        if query:
            url += "?" + "&".join("%s=%s" % (key, urllib.parse.quote(str(value), safe=",:"))
                                  for key, value in query)
        return url

    def _headers(self, body):
        headers = {"Accept": "application/json"}
        if body is not None:
            headers["Content-Type"] = "application/json"
        token = str(self._credential() or "").strip()
        if not token:
            # r23 (3): a reader that answers nothing is a refusal, not a request
            # without Authorization
            raise ifc.InterfaceRefused(
                INTERFACE, "call", ifc.ADAPTER_REFUSED,
                "the credential reader answered nothing: no request is made "
                "without a token")
        pair = "%s:%s" % (self.account, token)
        headers["Authorization"] = "Basic " + base64.b64encode(
            pair.encode("utf-8")).decode("ascii")
        return headers

    def _request(self, method, path, *, call, body=None, query=(),
                 allow_empty=False):
        return self._exchange(method, self._url(path, query), call, body=body,
                              allow_empty=allow_empty)

    def _request_url(self, method, url, *, call, body=None, allow_empty=False):
        """One exchange against an absolute URL (the automation API's host)."""
        return self._exchange(method, url, call, body=body,
                              allow_empty=allow_empty)

    def _exchange(self, method, url, call, *, body=None, allow_empty=False):
        sent = None
        if body is not None:
            sent = json.dumps(body).encode("utf-8")
        try:
            reply = self._http(method, url, self._headers(body), sent)
        except ifc.InterfaceRefused:
            raise
        except Exception as exc:               # noqa: BLE001 - one named refusal
            raise ifc.InterfaceRefused(
                INTERFACE, call, ifc.ADAPTER_UNKNOWN,
                "the exchange failed (%s); the site answered nothing"
                % type(exc).__name__) from None
        status = int(getattr(reply, "status", 0) or 0)
        raw = getattr(reply, "body", b"") or b""
        if isinstance(raw, str):
            raw = raw.encode("utf-8", "surrogatepass")
        payload = None
        if raw.strip():
            try:
                payload = json.loads(raw.decode("utf-8"))
            except (UnicodeDecodeError, ValueError):
                payload = None
        if 200 <= status < 300:
            if payload is None and not (allow_empty and not raw.strip()):
                # r24 (2): Jira answers **204 with an empty body** to the two
                # documented writes (PUT issue, POST transitions); an empty body
                # is right there and a refusal for a read
                raise ifc.InterfaceRefused(
                    INTERFACE, call, ifc.ADAPTER_UNKNOWN,
                    "the answer is not JSON; nothing is read from it")
            return (payload if payload is not None else {}), reply
        # r23 (12): the status comes first -- a 429's Retry-After is the header's,
        # whatever the body says (an HTML error page included)
        if status == 429:
            raise self._rate_limited(reply, call)
        raise self._refused(status, payload if isinstance(payload, dict) else {},
                            call, urllib.parse.urlsplit(url).path or url)

    @staticmethod
    def _refused(status, payload, call, path):
        """The platform's status, as this interface's own refusal."""
        fields = ()
        if isinstance(payload, dict):
            errors = payload.get("errors")
            if isinstance(errors, dict):
                fields = tuple(sorted(str(one) for one in errors))
        named = (" (%s)" % ", ".join(fields)) if fields else ""
        if status == 401:
            return ifc.InterfaceRefused(
                INTERFACE, call, ifc.ADAPTER_REFUSED,
                "401: the credential is refused (a token, an email or a scope "
                "the site does not accept)%s" % named)
        if status == 403:
            # r30: the file's own words for an issue edit -- "Returned if the
            # user uses overrideScreenSecurity or overrideEditableFlag but
            # doesn't have the necessary permission", and for a comment "the user
            # does not have permission to add comments" -- so a 403 is a missing
            # permission or scope, never by itself a refused credential
            return ifc.InterfaceRefused(
                INTERFACE, call, ifc.ADAPTER_REFUSED,
                "403: the platform says this credential lacks the permission "
                "this call needs (a comment needs 'Add comments', an edit needs "
                "'Edit issues'; the file's words: the user does not have the "
                "necessary permission)%s" % named)
        if status == 413:
            # r30: "Returned if the per-issue limit has been breached for one of
            # the following fields: comments, attachments" -- final: nothing is
            # retried, and the owner is paged once (the tick's own page)
            return ifc.InterfaceRefused(
                INTERFACE, call, ifc.REQUEST_INVALID,
                "413: the per-issue limit is reached (the file's words: the "
                "per-issue limit has been breached for comments or attachments); "
                "final, nothing is sent again and the owner is paged once%s"
                % named)
        if status == 422:
            # r30: the file's words for an issue edit -- "Returned if a
            # configuration problem prevents the issue being updated"
            return ifc.InterfaceRefused(
                INTERFACE, call, ifc.REQUEST_INVALID,
                "422: a configuration problem prevents the issue being updated "
                "(the file's words); nothing is retried%s" % named)
        if status == 404:
            return ifc.InterfaceRefused(
                INTERFACE, call, ifc.ADAPTER_UNKNOWN,
                "404: the issue does not exist or the credential may not see it")
        if status == 409:
            return ifc.InterfaceRefused(
                INTERFACE, call, ifc.REQUEST_INVALID,
                "409: the edit conflicts with another change to this issue%s"
                % named)
        if status == 429:
            return ifc.InterfaceRefused(
                INTERFACE, call, ifc.LOCK_HELD,
                "429: the platform's rate limit; nothing was read from this "
                "answer and the call is retried after its window")
        if status == 410:
            return ifc.InterfaceRefused(
                INTERFACE, call, ifc.ADAPTER_REFUSED,
                "410: %s is an endpoint the platform has removed" % path)
        if 400 <= status < 500:
            said = ""
            if isinstance(payload, dict):
                messages = payload.get("errorMessages")
                if isinstance(messages, list):
                    said = " ".join(str(one) for one in messages if one)
            said = _masked(said)[:300]
            # r31: on a READ, a 400 is the adapter's own query the platform would
            # not take (unknown, not a refused write); on a WRITE it is the
            # request itself, which is final
            code = (ifc.ADAPTER_UNKNOWN if call in _READ_CALLS
                    else ifc.REQUEST_INVALID)
            return ifc.InterfaceRefused(
                INTERFACE, call, code,
                "%d: the request was refused%s%s"
                % (status, named, (": " + said) if said else ""))
        return ifc.InterfaceRefused(
            INTERFACE, call, ifc.ADAPTER_UNKNOWN,
            "%d: the platform answered an error%s" % (status, named))

    @staticmethod
    def _retry_after(reply):
        reader = getattr(reply, "header", None)
        if not callable(reader):
            return ""
        value = reader("Retry-After") or reader("retry-after") or ""
        return str(value).strip()

    def _rate_limited(self, reply, call):
        """A 429 named with the header's own seconds (never a guessed window)."""
        seconds = self._retry_after(reply)
        return ifc.InterfaceRefused(
            INTERFACE, call, ifc.LOCK_HELD,
            "429: rate limited; Retry-After %s" % (seconds or "not stated"))

    # -- the verbs ----------------------------------------------------------
    def view(self, key):
        """Get issue -- summary, status, description, links, updated."""
        payload, _reply = self._request(
            "GET", "/issue/%s" % urllib.parse.quote(str(key), safe=""),
            call="view",
            query=(("fields", "summary,status,description,issuelinks,updated"),
                   ))
        fields = payload.get("fields") if isinstance(payload, dict) else None
        answered = str((payload or {}).get("key") or "") if isinstance(payload, dict) else ""
        if not answered:
            raise ifc.InterfaceRefused(
                INTERFACE, "view", ifc.ADAPTER_UNKNOWN,
                "the issue read answered no key for %r: no binding is invented"
                % (key,))
        if answered.lower() != str(key).lower():
            # r25 (6b), restored by r32: the OpenAPI's own words for
            # GET /issue/{idOrKey} -- "a case-insensitive search and check for
            # moved issues is performed ... The issue key returned in the
            # response is the key of the issue found". A moved ticket may now
            # live in ANOTHER PROJECT, outside what this harness may touch, so
            # it is refused with both keys and nothing is written under the old
            # one. (E2E-A's r40 node expects the found key; ruled in E2E-A r41,
            # and left red here.)
            raise ifc.InterfaceRefused(
                INTERFACE, "view", ifc.REQUEST_NOT_BOUND,
                "issue %s is now %s: the ticket moved, and nothing is written "
                "under the old key" % (key, answered))
        return {"key": answered,
                "fields": fields if isinstance(fields, dict) else {},
                "rev": str((fields or {}).get("updated") or "")}

    def comments(self, key):
        """Get comments, every page (`startAt`/`maxResults`/`total`).

        r23 (13): a page that ends before its `total`, a missing `total` or an
        empty page with more to come is a refusal, never a shorter list -- the
        caller's look-up would read a missing note as absent.
        """
        path = "/issue/%s/comment" % urllib.parse.quote(str(key), safe="")
        rows, start = [], 0
        while True:
            payload, _reply = self._request(
                "GET", path, call="comments",
                query=(("startAt", start), ("maxResults", self.page_size),
                       ("orderBy", "created")))
            page = payload.get("comments") if isinstance(payload, dict) else None
            total = payload.get("total") if isinstance(payload, dict) else None
            if not isinstance(page, list) or isinstance(total, bool) \
                    or not isinstance(total, int):
                raise ifc.InterfaceRefused(
                    INTERFACE, "comments", ifc.ADAPTER_UNKNOWN,
                    "the comment page of %s carries no listing or no total, so "
                    "the comments are not known whole" % key)
            rows.extend(page)
            start += len(page)
            if start >= total:
                return rows
            if not page:
                raise ifc.InterfaceRefused(
                    INTERFACE, "comments", ifc.ADAPTER_UNKNOWN,
                    "the comment page of %s ended at %d of %d: not whole"
                    % (key, start, total))

    def _ticket_comments(self, key):
        """Every comment of one ticket, whole and paged (the honest per-hit read)."""
        return self.comments(key)

    def search(self, jql):
        """Enhanced JQL search (`/search/jql`): `nextPageToken`/`isLast`.

        The endpoint's own words (OpenAPI, POST `/search/jql`): "Recent updates
        might not be immediately visible in the returned search results"; the
        caller's window (`remote_writes`' settle) is what makes a miss doubt, and
        here a page that stops early is a refusal, never an answer. The comment
        field inside a result may hold only **part** of a ticket's comments
        (`PageOfComments.total`), so every hit's comments are read whole from its
        own endpoint: the row a caller matches is never a partial view.
        """
        rows, token, seen = [], "", set()
        while True:
            body = {"jql": self._bounded_jql(jql), "maxResults": self.search_page,
                    "fields": ["comment"]}
            if token:
                body["nextPageToken"] = token
            payload, _reply = self._request("POST", "/search/jql", call="search",
                                            body=body)
            issues = payload.get("issues") if isinstance(payload, dict) else None
            if not isinstance(issues, list) or payload.get("warnings"):
                # a truncated/ingestion warning is not a whole answer (r23 13)
                raise ifc.InterfaceRefused(
                    INTERFACE, "search", ifc.ADAPTER_UNKNOWN,
                    "the search answer is not a whole listing (warnings %r)"
                    % (payload.get("warnings"),))
            for issue in issues:
                if not isinstance(issue, dict):
                    continue
                key = str(issue.get("key") or "")
                for row in self._ticket_comments(key) if key else ():
                    rows.append(dict(row, ticketKey=key))
            next_token = str(payload.get("nextPageToken") or "")
            last = payload.get("isLast")
            if next_token and next_token in seen:
                raise ifc.InterfaceRefused(
                    INTERFACE, "search", ifc.ADAPTER_UNKNOWN,
                    "the search answered a page token twice: the listing is not "
                    "whole")
            if last is True and not next_token:
                return rows
            if last is False and not next_token:
                raise ifc.InterfaceRefused(
                    INTERFACE, "search", ifc.ADAPTER_UNKNOWN,
                    "the search says it is not the last page and names no token")
            if last is None and not next_token and not issues:
                return rows
            if not next_token:
                raise ifc.InterfaceRefused(
                    INTERFACE, "search", ifc.ADAPTER_UNKNOWN,
                    "the search ended without saying it was the last page")
            seen.add(next_token)
            token = next_token

    def _bounded_jql(self, jql):
        """The caller's expression bound to this project, built from parts.

        The endpoint requires a bounded query (`SearchAndReconcileRequestBean.jql`
        in the OpenAPI), and r24 (7): the bound is always added and never inferred
        from the caller's text -- a key that contains "project" or "order by" is
        still wrapped. Without a project there is no bound and no search.
        """
        if not self.project:
            raise ifc.InterfaceRefused(
                INTERFACE, "search", ifc.ARGUMENT_MISSING,
                "the tracker names no project: a search is always bounded by one")
        inner = str(jql or "").strip()
        bound = 'project = "%s"' % self.project.replace('"', '\\"')
        query = "%s AND (%s)" % (bound, inner) if inner else bound
        return query + " ORDER BY updated DESC"

    def comment(self, key, body):
        """Add comment, the body as ADF (REST v3 states the body in ADF)."""
        payload, _reply = self._request(
            "POST", "/issue/%s/comment" % urllib.parse.quote(str(key), safe=""),
            call="comment", body={"body": adf(str(body or ""))})
        return payload if isinstance(payload, dict) else {}

    def transition(self, key, state):
        """Get transitions (`expand=transitions.fields`), then transition issue.

        r23 (15): several transitions may end at one state; the one taken is one
        whose required fields are all **satisfied** (a required field with
        `hasDefaultValue` is no obstacle). A state whose every transition needs a
        field this call cannot send is refused **by name before the POST**: a 400
        after the attempt would be a send that cannot be undone.
        """
        path = "/issue/%s/transitions" % urllib.parse.quote(str(key), safe="")
        payload, _reply = self._request(
            "GET", path, call="transition",
            query=(("expand", "transitions.fields"),))
        rows = payload.get("transitions") if isinstance(payload, dict) else None
        if not isinstance(rows, list):
            raise ifc.InterfaceRefused(
                INTERFACE, "transition", ifc.ADAPTER_UNKNOWN,
                "the transitions of %s are not a listing" % key)
        candidates = [row for row in rows
                      if isinstance(row, dict)
                      and isinstance(row.get("to"), dict)
                      and str(row["to"].get("name") or "") == str(state)]
        if not candidates:
            raise ifc.InterfaceRefused(
                INTERFACE, "transition", ifc.ADAPTER_REFUSED,
                "no transition of %s ends at %r (it offers %s)"
                % (key, state, sorted(str((one.get("to") or {}).get("name"))
                                      for one in rows if isinstance(one, dict))))
        chosen, unmet = None, set()
        for row in candidates:
            missing = sorted(
                str(name) for name, spec in (row.get("fields") or {}).items()
                if isinstance(spec, dict) and spec.get("required")
                and spec.get("hasDefaultValue") is not True)
            if missing:
                unmet.update(missing)
            elif chosen is None:
                chosen = row
        if chosen is None:
            raise ifc.InterfaceRefused(
                INTERFACE, "transition", ifc.ADAPTER_REFUSED,
                "every transition of %s to %r needs the field(s) %s, and nothing "
                "is sent without them" % (key, state, sorted(unmet)))
        self._request("POST", path, call="transition",
                      body={"transition": {"id": str(chosen.get("id"))}},
                      allow_empty=True)
        return {"key": str(key), "state": str(state)}

    def set_field(self, key, field, value):
        """Edit issue (`PUT /issue/{key}`); 409 is the concurrent edit.

        r23 (7): the body's shape is the field's own schema (editmeta) — ADF for
        a rich field, the caller's string for a text field. r26 (a)/r27 (4):
        editmeta and the issue's `fields` are keyed by the field's **id** (the
        OpenAPI's own example, `{"customfield_10000": ...}`), the config names a
        display name, so the name is resolved to its id (`GET /field`) and both
        the schema read and the write use it.
        """
        field_id = self._field_id(field, "set_field")
        schema = self._field_schema(key, field_id)
        sent = adf(str(value or "")) if self._takes_adf(schema) else value
        self._request("PUT", "/issue/%s" % urllib.parse.quote(str(key), safe=""),
                      call="set_field", body={"fields": {field_id: sent}},
                      allow_empty=True)
        return {"key": str(key), "field": field_id}

    def read_field(self, key, field):
        """Get issue's one field, as the adapter states it (text or empty).

        r23 (7): a rich field comes back in ADF; it is read as text here (the
        adapter's own flattener), never as "". r26 (a): the issue's `fields` map
        is keyed by the field's **id** for a custom field, so the value is read
        under the id first and under the caller's own word after.
        """
        field_id = self._field_id(field, "read_field")
        payload, _reply = self._request(
            "GET", "/issue/%s" % urllib.parse.quote(str(key), safe=""),
            call="read_field",
            query=(("fields", field_id),))
        fields = payload.get("fields") if isinstance(payload, dict) else None
        value = None
        if isinstance(fields, dict):
            value = fields.get(field_id)
            if value is None and field_id != str(field):
                value = fields.get(str(field))
        return _field_text(value)

    def _field_id(self, field, call):
        """The field's id: an id stands, a display name resolves once (`/field`).

        r26 (a): `GET /field` answers every descriptor with its `id` and `name`;
        editmeta and the issue are keyed by the id, the config by the name. Two
        fields with one name cannot be told apart, so that is a refusal naming
        both ids -- never a guess. The answer is remembered per transport.
        """
        name = str(field or "")
        cache = getattr(self, "_field_ids", None)
        if cache is None:
            cache = self._field_ids = {}
        if name in cache:
            return cache[name]
        payload, _reply = self._request("GET", "/field", call=call)
        rows = payload if isinstance(payload, list) else None
        if rows is None:
            raise ifc.InterfaceRefused(
                INTERFACE, call, ifc.ADAPTER_UNKNOWN,
                "the field list is not a listing, so %r cannot be resolved to its "
                "id and nothing is written by name" % (name,))
        ids = sorted({str(one.get("id")) for one in rows
                      if isinstance(one, dict) and one.get("id")
                      and (str(one.get("id")) == name
                           or str(one.get("name") or "") == name)})
        if len(ids) > 1:
            raise ifc.InterfaceRefused(
                INTERFACE, call, ifc.ADAPTER_REFUSED,
                "%r names %s: two fields with one display name cannot be told "
                "apart, and neither is written" % (name, ", ".join(ids)))
        if not ids:
            raise ifc.InterfaceRefused(
                INTERFACE, call, ifc.ADAPTER_REFUSED,
                "no field of this site is called or identified by %r" % (name,))
        cache[name] = ids[0]
        return ids[0]

    def _field_schema(self, key, field):
        """The field's own schema from editmeta (`GET /issue/{key}/editmeta`).

        r26 (a): `FieldMetadata` carries `key` (the field's id) and `name`; the
        map's own key is the id on a real site, and this reads by the entry's
        `key` too, never by the display name alone.
        """
        payload, _reply = self._request(
            "GET", "/issue/%s/editmeta" % urllib.parse.quote(str(key), safe=""),
            call="set_field")
        fields = payload.get("fields") if isinstance(payload, dict) else None
        one = None
        if isinstance(fields, dict):
            one = fields.get(str(field))
            if not isinstance(one, dict):
                for entry in fields.values():
                    if isinstance(entry, dict) \
                            and str(entry.get("key") or "") == str(field):
                        one = entry
                        break
        if not isinstance(one, dict):
            return None
        schema = one.get("schema")
        return schema if isinstance(schema, dict) else None

    def _takes_adf(self, schema):
        """Does this field take ADF in v3? (description, environment, textarea.)

        The v3 Edit issue endpoint states the body in ADF; the OpenAPI's
        `FieldMetadata.schema` is the platform's own answer for one field: the
        `description` and `environment` system fields and a custom textarea take
        ADF, a textfield takes a string. A field **the platform does not describe**
        (no editmeta entry) is a refusal -- its shape is not guessed (r24 5); a
        field it describes with an empty schema is a plain string.
        """
        if not isinstance(schema, dict):
            raise ifc.InterfaceRefused(
                INTERFACE, "set_field", ifc.ADAPTER_UNKNOWN,
                "the field's schema cannot be read from editmeta, so its body "
                "shape is not guessed")
        system = str(schema.get("system") or "")
        kind = str(schema.get("type") or "")
        custom = str(schema.get("custom") or "")
        # r24 (5): a system field's schema is {"type": "string", "system":
        # "description"} -- the `system` name is what decides
        if system in ("description", "environment"):
            return True
        if kind == "textarea" or "textarea" in custom:
            return True
        return False

    def history(self, key):
        """Get changelogs, every page; the status rows the adapter reads."""
        path = "/issue/%s/changelog" % urllib.parse.quote(str(key), safe="")
        rows, start = [], 0
        while True:
            payload, _reply = self._request(
                "GET", path, call="history",
                query=(("startAt", start), ("maxResults", self.page_size)))
            values = payload.get("values") if isinstance(payload, dict) else None
            if not isinstance(values, list):
                raise ifc.InterfaceRefused(
                    INTERFACE, "history", ifc.ADAPTER_UNKNOWN,
                    "the changelog of %s is not a listing" % key)
            for entry in values:
                if not isinstance(entry, dict):
                    continue
                author = entry.get("author") if isinstance(entry.get("author"),
                                                           dict) else {}
                for item in entry.get("items") or ():
                    if not isinstance(item, dict):
                        continue
                    rows.append({"field": item.get("field"),
                                 "from": item.get("fromString"),
                                 "to": item.get("toString"),
                                 "by": author.get("accountId"),
                                 "at_ms": entry.get("created")})
            total = payload.get("total")
            if isinstance(total, bool) or not isinstance(total, int):
                raise ifc.InterfaceRefused(
                    INTERFACE, "history", ifc.ADAPTER_UNKNOWN,
                    "the changelog of %s carries no total, so it is not known "
                    "whole" % key)
            start += len(values)
            if start >= total:
                return rows
            if not values:
                raise ifc.InterfaceRefused(
                    INTERFACE, "history", ifc.ADAPTER_UNKNOWN,
                    "the changelog of %s ended at %d of %d: not whole"
                    % (key, start, total))

    def settings(self):
        """The project's settings, from the platform's own reads (r23 10, 11).

        * `done_statuses` -- Get all statuses for a project,
          `GET /project/{projectIdOrKey}/statuses` (the OpenAPI path), each
          status's `statusCategory.key == "done"`. The site-wide `/status` is the
          whole site's list and is never used here.
        * `owner_only:<status>` -- who may use a transition **into** that status:
          `GET /workflows/search?expand=values.transitions&projectId=<id>`
          (`searchWorkflows`; permissions *Administer Jira*, or one of *Administer
          projects* / *View (read-only) workflow*). For each done status, every
          transition into it must be restricted to the owner alone -- a
          `ConditionGroupConfiguration` whose rules are all single-user rules naming
          the owner's account -- for `present`; a transition with no conditions or
          any group/role/permission rule gives `absent`; a workflow list, status
          mapping or condition shape this call cannot read gives `unknown`.
        * `transition_automations_off` -- the automation API
          (`https://api.atlassian.com/automation/public/jira/{cloudId}/rest/v1/
          rule/summary`) only when this transport was given the site's cloud id;
          otherwise `unknown`. `smart_commits_off` has no documented endpoint and
          is `unknown`.
        """
        if not self.project:
            raise ifc.InterfaceRefused(
                INTERFACE, "settings", ifc.ARGUMENT_MISSING,
                "the tracker names no project: its statuses and transitions are "
                "read per project, and a site-wide list is another question")
        statuses = self._project_statuses()
        done = [one for one in statuses
                if str((one.get("statusCategory") or {}).get("key") or "") == "done"]
        names = [str(one.get("name") or "") for one in done]
        out = [{"name": "done_statuses",
                "state": "present" if names else "unknown",
                "value": "\n".join(names) if names else ""}]
        restrictions = self._owner_only_into(done)
        for one in done:
            name = str(one.get("name") or "")
            answer = restrictions.get(str(one.get("id") or ""))
            state, value = answer if answer else ("unknown", "")
            out.append({"name": "owner_only:" + name, "state": state,
                        "value": value})
        out.append(self._automations())
        out.append({"name": "smart_commits_off", "state": "unknown", "value": ""})
        return out

    def _project_statuses(self):
        """`GET /project/{projectIdOrKey}/statuses`: the project's own statuses."""
        payload, _reply = self._request(
            "GET", "/project/%s/statuses" % urllib.parse.quote(self.project,
                                                               safe=""),
            call="settings")
        rows = payload if isinstance(payload, list) else None
        if rows is None:
            raise ifc.InterfaceRefused(
                INTERFACE, "settings", ifc.ADAPTER_UNKNOWN,
                "the project's status list is not a listing")
        seen, out = set(), []
        for group in rows:
            for one in (group.get("statuses") or ()) if isinstance(group, dict) else ():
                if not isinstance(one, dict):
                    continue
                key = str(one.get("id") or one.get("name") or "")
                if not key or key in seen:
                    continue
                seen.add(key)
                out.append(one)
        return out

    def _project_id(self):
        payload, _reply = self._request(
            "GET", "/project/%s" % urllib.parse.quote(self.project, safe=""),
            call="settings")
        found = str((payload or {}).get("id") or "") if isinstance(payload, dict) else ""
        if not found:
            raise ifc.InterfaceRefused(
                INTERFACE, "settings", ifc.ADAPTER_UNKNOWN,
                "the project's own id cannot be read, so its workflows are not")
        return found

    def _owner_only_into(self, done):
        """Per done status id: (state, value) from the workflow's conditions.

        r24 (4): the response is `WorkflowSearchResponse` -- the statuses are its
        **top-level** `statuses` (`JiraWorkflowStatus`: id, name, statusReference)
        and each workflow's transitions point at them by `toStatusReference`; the
        workflow list is already filtered by the `projectId` query (a
        `JiraWorkflow` has no `projects` and no `isDefault`). r24 (3): a
        transition's condition is the documented `system:restrict-issue-transition`
        rule, whose parameters are comma lists (`accountIds`, `roleIds`,
        `groupIds`, `permissionKeys`, `groupCustomFields`, `allowUserCustomFields`,
        `denyUserCustomFields`), and its group's `operation` counts: ALL -- one
        owner-only rule is enough; ANY -- every rule must be owner-only. A rule is
        owner-only only when `accountIds` names the **owner's** account alone and
        every other list is empty; the harness account in the list makes it open
        (r24 1).
        """
        wanted = {str(one.get("id") or ""): str(one.get("name") or "")
                  for one in done}
        if not wanted:
            return {}
        out = {key: ("unknown", "") for key in wanted}
        try:
            project_id = self._project_id()
            statuses, workflows = self._workflows(project_id)
        except ifc.InterfaceRefused:
            return out
        by_reference = {}
        for one in statuses:
            if not isinstance(one, dict):
                continue
            reference = str(one.get("statusReference") or "")
            if reference:
                by_reference[reference] = one
        seen = {key: [] for key in wanted}
        for workflow in workflows:
            if not isinstance(workflow, dict):
                continue
            for transition in workflow.get("transitions") or ():
                if not isinstance(transition, dict):
                    continue
                reference = str(transition.get("toStatusReference") or "")
                status = by_reference.get(reference)
                if status is None:
                    for key in wanted:
                        seen[key].append(None)
                    continue
                target = str(status.get("id") or "")
                if target not in seen:
                    continue
                seen[target].append(self._restricted_to_owner(transition))
        for key, values in seen.items():
            if not values or any(one is None for one in values):
                out[key] = ("unknown", "")
            elif all(one is True for one in values):
                out[key] = ("present", "owner only")
            else:
                out[key] = ("absent", "")
        return out

    def _workflows(self, project_id):
        """`GET /workflows/search?expand=values.transitions`, every page.

        r24 (4): an empty `values` before `isLast` is a refusal, never a shorter
        list; the response's top-level `statuses` are returned beside the
        workflows.
        """
        rows, statuses, start = [], [], 0
        while True:
            payload, _reply = self._request(
                "GET", "/workflows/search", call="settings",
                query=(("expand", "values.transitions"),
                       ("projectId", project_id),
                       ("startAt", start), ("maxResults", self.page_size)))
            values = payload.get("values") if isinstance(payload, dict) else None
            if not isinstance(values, list):
                raise ifc.InterfaceRefused(
                    INTERFACE, "settings", ifc.ADAPTER_UNKNOWN,
                    "the workflow list is not a listing")
            for one in payload.get("statuses") or ():
                if isinstance(one, dict):
                    statuses.append(one)
            rows.extend(values)
            start += len(values)
            if payload.get("isLast") is True:
                return statuses, rows
            if not values:
                raise ifc.InterfaceRefused(
                    INTERFACE, "settings", ifc.ADAPTER_UNKNOWN,
                    "the workflow list stopped at %d before its last page"
                    % start)

    def _restricted_to_owner(self, transition):
        """Is this transition one only the owner's account may use?

        True for a condition group whose rules reduce to the owner alone under its
        own operation; False when any way in names another user, a group, a role,
        a permission or the harness account; None when a shape is not understood
        (r24 1 and 3).
        """
        group = transition.get("conditions")
        if group is None:
            return False
        owner = self.owner_account()
        if not owner:
            return None            # no owner accountId: nobody can be proved alone
        return self._group_is_owner_only(group, owner)

    def _group_is_owner_only(self, group, owner, depth=0):
        if depth > 8 or not isinstance(group, dict):
            return None
        operation = str(group.get("operation") or "ALL").upper()
        answers = []
        for rule in group.get("conditions") or ():
            answers.append(self._rule_is_owner_only(rule, owner))
        for nested in group.get("conditionGroups") or ():
            answers.append(self._group_is_owner_only(nested, owner, depth + 1))
        if operation not in ("ALL", "ANY"):
            return None
        if not answers:
            return False
        if operation == "ANY":
            # r25 (4): one open rule is another way in, whatever else is unknown
            if any(one is False for one in answers):
                return False
            return True if all(one is True for one in answers) else None
        # ALL: one owner-only rule is enough; it is only unknown when no rule
        # excludes the others and none is owner-only
        if any(one is True for one in answers):
            return True
        return False if any(one is False for one in answers) else None

    def _rule_is_owner_only(self, rule, owner):
        """One `system:restrict-issue-transition` rule: owner alone, or open.

        The harness account (`myself`) in the list is never the owner (r24 1);
        a rule that names anything else -- a group, a role, a permission, an
        allow-list -- is open. A rule whose shape is not the documented one is
        unknown.
        """
        if not isinstance(rule, dict):
            return None
        key = str(rule.get("ruleKey") or "")
        if key != "system:restrict-issue-transition":
            return None
        parameters = rule.get("parameters")
        if not isinstance(parameters, dict):
            return None
        accounts = [str(one).strip() for one in
                    _as_list(parameters.get("accountIds")) if str(one).strip()]
        others = []
        for name in ("roleIds", "groupIds", "permissionKeys", "groupCustomFields",
                     "allowUserCustomFields", "denyUserCustomFields"):
            others.extend(str(one).strip() for one in _as_list(parameters.get(name))
                          if str(one).strip())
        if others or len(accounts) != 1 or accounts[0] != owner:
            return False
        try:
            harness = str(self.myself().get("accountId") or "")
        except ifc.InterfaceRefused:
            return None       # r25 (4): who we are is not known: no owner-only
        if not harness:
            return None
        if accounts[0] == harness:
            return False
        return True

    #: `https://<site>/rest/api/3`'s sibling: the automation API's own base. The
    #: token is only ever sent here, and a page cursor is only ever read as a
    #: **query string** -- an answer's absolute URL is never contacted (r25 3).
    AUTOMATION_BASE = ("https://api.atlassian.com/automation/public/jira/%s/"
                       "rest/v1/rule/summary")

    def _automations(self):
        """`transition_automations_off` from the automation API, or unknown.

        r25 (3): the documented answer is `data[]` of `RuleSummary` and
        `links.next` carrying **query parameters only** (Rule management API,
        `https://developer.atlassian.com/cloud/automation/rest/api-group-rule-management/`);
        a rule's project is its `ruleScopeARIs` (`ari:cloud:jira:<cloud>:
        project/<id>`), not a `scope.project`. The cursor is appended to our own
        base, never a URL out of an answer; a page limit with more to come, an
        unreadable answer or a rule whose scope cannot be read is `unknown`. An
        enabled rule of this project is `absent`.
        """
        unknown = {"name": "transition_automations_off", "state": "unknown",
                   "value": ""}
        if not self.cloud_id:
            return unknown
        base = self.AUTOMATION_BASE % urllib.parse.quote(self.cloud_id, safe="")
        url, cursor, pages, rules = base, "", 0, []
        while True:
            try:
                payload, _reply = self._request_url("GET", url, call="settings")
            except ifc.InterfaceRefused:
                return unknown
            found = payload.get("data") if isinstance(payload, dict) else None
            if not isinstance(found, list):
                return unknown
            rules.extend(one for one in found if isinstance(one, dict))
            pages += 1
            cursor = self._next_cursor(payload)
            if cursor is None:
                return unknown
            if not cursor:
                break
            if pages >= 50:
                # more pages are promised and the bound is reached: not read
                return unknown
            url = base + "?" + cursor
        mine = self._automation_rules_of_project(rules)
        if mine is None:
            return unknown
        enabled = [one for one in mine
                   if str(one.get("state") or "").upper() == "ENABLED"]
        if enabled:
            return {"name": "transition_automations_off", "state": "absent",
                    "value": "%d enabled" % len(enabled)}
        # r29: the listing was read whole and no rule of it reaches this
        # project -- that is the proof the automations are off for it
        return {"name": "transition_automations_off", "state": "present",
                "value": "no enabled rule"}

    @staticmethod
    def _next_cursor(payload):
        """The query string of `links.next`, "" for no more, None if unreadable.

        Only the query is taken: an absolute URL an answer names is not
        contacted with the token (r25 3). r28: a `next` that is present but names
        no query (an empty string, a bare path) promises a page that cannot be
        read -- unknown, never "no more pages".
        """
        links = payload.get("links") if isinstance(payload, dict) else None
        if links is None:
            return ""
        if not isinstance(links, dict):
            return None
        if "next" not in links or links.get("next") is None:
            return ""
        nxt = links.get("next")
        if not isinstance(nxt, str):
            return None
        # r27 (6): the query, whatever shape the link has -- absolute, a relative
        # path with one, or the bare query. No query part = no cursor = unknown.
        parts = urllib.parse.urlsplit(nxt)
        query = parts.query
        if not query and "=" in nxt and "/" not in nxt and "://" not in nxt:
            query = nxt.lstrip("?")
        return query or None

    def _automation_rules_of_project(self, rules):
        """The rules whose own `ruleScopeARIs` reach this project.

        r27 (6): a rule is left out only when ALL its scopes are project ARIs of
        **other** projects -- any scope of this project, any non-project scope
        (site-wide), or a scope that cannot be read keeps the rule in. An
        unreadable scope list is unknown, never "another project's".
        """
        try:
            project_id = self._project_id()
        except ifc.InterfaceRefused:
            return None
        out = []
        for one in rules:
            aris = one.get("ruleScopeARIs")
            if aris is None:
                out.append(one)           # no scopes stated: it applies here
                continue
            if not isinstance(aris, list):
                return None
            if not aris:
                out.append(one)
                continue
            scopes = [str(entry) for entry in aris]
            projects = [self._scope_project(entry) for entry in scopes]
            if all(pid and pid != project_id for pid in projects):
                continue                  # every scope is another project's
            out.append(one)
        return out

    @staticmethod
    def _scope_project(entry):
        """The project id of a `...:project/<id>` ARI, or "" for any other scope."""
        head, _sep, tail = str(entry).rpartition(":project/")
        if not tail or not head:
            return ""
        return tail.split("/", 1)[0]

    def owner_account(self):
        """The owner's accountId as the config named it, or "" (r24 1).

        Only an accountId can be the owner in a transition condition: a login or
        a display name is not one, and no condition is read as owner-only against
        it -- the caller states an unknown instead.
        """
        return self._owner_account

    def myself(self):
        """Get current user: the account a write is made as (AUT-2)."""
        payload, _reply = self._request("GET", "/myself", call="myself")
        body = payload if isinstance(payload, dict) else {}
        return {"accountId": str(body.get("accountId") or
                                 body.get("account_id") or "")}

def _state_map(states):
    """`tracker.states` as {harness state: platform word} (r24 10).

    A harness state without an entry stands for itself; two harness states on one
    platform word are refused, because the way back (the ticket's word compared
    to the state a note names, in `lookup_by_key`) could not tell them apart.
    """
    if states is None:
        return {}
    if not isinstance(states, dict):
        raise ifc.InterfaceRefused(INTERFACE, "start", ifc.ARGUMENT_MISSING,
                                   "tracker.states is an object of state -> word")
    out = {}
    for harness, word in states.items():
        if harness not in schema.TICKET_STATES:
            raise ifc.InterfaceRefused(
                INTERFACE, "start", ifc.SCHEMA_REFUSED,
                "%r is not a harness state %s" % (harness,
                                                  list(schema.TICKET_STATES)))
        if not isinstance(word, str) or not word.strip():
            raise ifc.InterfaceRefused(
                INTERFACE, "start", ifc.ARGUMENT_MISSING,
                "the word for %r is a non-empty text" % (harness,))
        out[str(harness)] = word.strip()
    seen = {}
    for harness, word in out.items():
        if word.casefold() in seen:
            raise ifc.InterfaceRefused(
                INTERFACE, "start", ifc.SCHEMA_REFUSED,
                "%s and %s both stand on %r: the ticket's own word could not say "
                "which one it is" % (seen[word.casefold()], harness, word))
        seen[word.casefold()] = harness
    return out


def _masked(text):
    """Text the platform said, or nothing when the scanner names anything (r27 5).

    The platform's own error message is quoted in a refusal so an archived project
    can be told from a screen error; anything in it that the outbound scanner names
    (a token on line 1 or line 9 alike) means the whole text is left out, and a
    scan that cannot be made leaves it out too.
    """
    said = str(text or "").strip()
    if not said:
        return ""
    try:
        import scan_engine
        result = scan_engine.scan_text(said)
    except Exception:                      # noqa: BLE001 - no text rather than a leak
        return ""
    if getattr(result, "findings", ()) or ():
        return ""
    # r31: a credential-shaped assignment in the platform's text (any line) is
    # never quoted either -- the scanner's rules do not read an invented
    # upper-case token as one, and a log must not carry it
    if re.search(r"(?i)\w*(token|secret|password|api[_-]?key)\s*=\s*\S{8,}",
                 said):
        return ""
    return said


def _as_list(value):
    """A documented comma list as a list: "a,b" or ["a", "b"] alike."""
    if value is None:
        return []
    if isinstance(value, str):
        return [one.strip() for one in value.split(",") if one.strip()]
    if isinstance(value, (list, tuple)):
        return [str(one) for one in value]
    return []




def adf(text):
    """Plain text as Atlassian Document Format: one paragraph per line.

    REST v3 states a comment's body in ADF (`POST /issue/{key}/comment`); the
    document carries the text as it stands, line by line, so the key line the
    writer appends last is the last paragraph.
    """
    lines = str(text or "").split("\n")
    return {"type": "doc", "version": 1,
            "content": [{"type": "paragraph",
                         "content": ([{"type": "text", "text": line}]
                                     if line else [])}
                        for line in lines]}


def _field_text(value):
    """One field's value as the adapter's text, or "" for an absent field."""
    if value is None:
        return ""
    if isinstance(value, dict) and value.get("type") == "doc":
        # r23 (7): a rich field reads back in ADF; it is text or it is nothing --
        # never "" for a value that is there
        try:
            return tracker_text.flatten(value)
        except tracker_text.UnreadableText:
            return ""
    if isinstance(value, str):
        return value
    if isinstance(value, dict):
        for name in ("displayName", "name", "value", "key", "accountId"):
            if isinstance(value.get(name), str):
                return value[name]
        return ""
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return str(value)
    if isinstance(value, list):
        return "\n".join(_field_text(one) for one in value if _field_text(one))
    return ""


class SceneTransport:
    """A platform stand-in answering from one document (a ticket per key)."""

    def __init__(self, scene):
        if not isinstance(scene, dict):
            raise ValueError("a scene is an object")
        self.scene = scene
        self.writes = []

    def _tickets(self):
        tickets = self.scene.setdefault("tickets", {})
        if not tickets and self.scene.get("key"):
            tickets[self.scene["key"]] = self.scene
        return tickets

    def _ticket(self, key):
        ticket = self._tickets().get(key)
        if ticket is None:
            raise RuntimeError("no such ticket")
        return ticket

    def _fail(self, name):
        if self.scene.get("fail") == name:
            raise RuntimeError("the transport is down: %s" % name)

    def _lost(self, name):
        if self.scene.get("fail") == name + "_after":
            self.scene["fail"] = None
            raise RuntimeError("the reply was lost")

    def seed(self):
        return dict(self.scene.get("seed") or {})

    def view(self, key):
        self._fail("view")
        ticket = self._ticket(key)
        fields = {"summary": ticket.get("summary"),
                  "status": {"name": ticket.get("state")},
                  "description": ticket.get("description") or ""}
        if not ticket.get("no_links"):
            fields["issuelinks"] = [dict(row) for row in ticket.get("links") or ()]
        return {"key": ticket.get("key", key), "fields": fields,
                "rev": ticket.get("revision", 0)}

    def comments(self, key):
        self._fail("comments")
        return [dict(row) for row in self._ticket(key).get("comments") or ()]

    def search(self, jql):
        self._fail("search")
        if self.scene.get("lag_search"):
            return []
        wanted = _jql_phrase(jql)
        rows = []
        for key, ticket in self._tickets().items():
            for row in ticket.get("comments") or ():
                if wanted and wanted in (row.get("body") or ""):
                    rows.append(dict(row, ticketKey=key))
        return rows

    def settings(self):
        self._fail("settings")
        return [dict(row) for row in self.scene.get("settings") or ()]

    def history(self, key):
        self._fail("history")
        return [dict(row) for row in self._ticket(key).get("history") or ()]

    def read_field(self, key, field):
        self._fail("read_field")
        return dict(self._ticket(key).get("fields") or {}).get(field)

    def _append(self, key, body):
        ticket = self._ticket(key)
        rows = ticket.setdefault("comments", [])
        row = {"id": str(1000 + len(self.scene.setdefault("_ids", []))),
               "author": {"accountId": self.scene.get("bot", "agent")},
               "created": "2026-12-20T10:00:00", "body": body}
        self.scene["_ids"].append(row["id"])
        rows.append(row)
        return row

    def comment(self, key, body):
        self._fail("comment")
        self.writes.append(("comment", key, body))
        row = self._append(key, body)
        self._lost("comment")
        return {"id": row["id"]}

    def transition(self, key, state):
        self._fail("transition")
        ticket = self._ticket(key)
        self.writes.append(("transition", key, state))
        if ticket.get("keep_state") is None:
            ticket.setdefault("history", []).append(
                {"field": "status", "from": ticket.get("state"), "to": state,
                 "by": self.scene.get("bot", "agent"),
                 "at_ms": self.scene.get("now_ms", 0)})
            ticket["state"] = state
            ticket["revision"] = int(ticket.get("revision") or 0) + 1
        self._lost("transition")
        return {"key": key, "state": state}

    def set_field(self, key, field, value):
        self._fail("set_field")
        ticket = self._ticket(key)
        self.writes.append(("set_field", key, field))
        if ticket.get("keep_field") is None:
            ticket.setdefault("fields", {})[field] = value
        self._lost("set_field")
        return {"id": "F-%d" % len(self.writes)}



class JiraTrackerAdapter:
    """`TrackerAdapter` over one transport; the reads bind, the writes carry a key."""
    #: The account this port writes as (AUT-2), asked once per process.
    _principal_cache = None
    #: What the family block declared, if anything: it may only confirm.
    declared_principal = ""

    def principal_account(self):
        """The port's own account id, or "" when the platform cannot state it.

        Asked by the platform's own "myself" call through the port's transport,
        cached per process: the answer is a fact about the credential, not about
        a ticket. A refused, unreadable or empty answer is `unknown`, and an
        unknown account takes no owner act. A declared `tracker_principal` may
        only confirm it: a declared id the platform answers differently is
        refused by name, never reconciled.
        """
        if self._principal_cache is not None:
            return self._principal_cache
        declared = str(self.declared_principal or "").strip()
        try:
            body = self._myself()
        except Exception:                      # noqa: BLE001 - unknown, no guess
            body = {}
        answered = ""
        if isinstance(body, dict):
            answered = str(body.get("accountId") or body.get("account_id")
                           or body.get("name") or "")
        if declared and answered and declared != answered:
            raise ifc.InterfaceRefused(
                "JiraTrackerAdapter", "principal_account", ifc.ADAPTER_REFUSED,
                "the declared tracker_principal %r is not the account the "
                "platform answers (%r)" % (declared, answered))
        if not answered:
            # a failed or empty "myself" is `unknown`, not an answer, and is not
            # remembered: the next call asks the platform again, so a transient
            # 503 does not hold every fresh ticket for the process's life. A
            # declared name never stands alone (it may only confirm the answer).
            return ""
        self._principal_cache = answered
        return self._principal_cache

    def _myself(self):
        """The platform's "myself" call, through the port's own transport."""
        transport = getattr(self, "_transport", None)
        verb = getattr(transport, "myself", None)
        if callable(verb):
            return verb()
        call = getattr(transport, "_call", None)
        if callable(call):
            return call("myself")
        return {}

    @property
    def principal(self):
        """What the owner channel compares with `tracker.owner`."""
        try:
            return self.principal_account()
        except ifc.InterfaceRefused:
            return ""

    def __init__(self, transport=None, *, blocks_link_config=None,
                 done_statuses=None, plan_max_chars=32767, seed=None,
                 site=None, account="", credential=None, project="",
                 owner="", owner_account="", cloud_id="", states=None):
        if transport is None:
            # the shipped transport: Jira Cloud REST v3 over the one HTTP seam
            import http_transport
            if not site:
                raise ifc.InterfaceRefused(
                    INTERFACE, "start", ifc.ARGUMENT_MISSING,
                    "the tracker needs its site (https://<name>.atlassian.net); "
                    "the adapter builds no transport without one")
            transport = JiraHttpTransport(http_transport.HTTPTransport(),
                                          site=site, account=account,
                                          credential=credential,
                                          project=project, owner=owner,
                                          cloud_id=cloud_id)
        elif callable(transport) and not hasattr(transport, "view"):
            # the seam itself (E2E-A's double): an injected transport, so the
            # same production guard as an injected object (r23 5)
            if not _selftest_mode():
                raise RuntimeError(
                    "injected_transport_not_permitted_in_production: a transport "
                    "seam is accepted only while ARGUS_SELFTEST carries this "
                    "module's own token (C0)")
            if not site:
                raise ifc.InterfaceRefused(
                    INTERFACE, "start", ifc.ARGUMENT_MISSING,
                    "a transport seam needs the site its URLs stand on")
            transport = JiraHttpTransport(transport, site=site, account=account,
                                          credential=credential,
                                          project=project, owner=owner,
                                          cloud_id=cloud_id)
        elif not _selftest_mode():
            raise RuntimeError(
                "injected_transport_not_permitted_in_production: a transport is "
                "accepted only while ARGUS_SELFTEST carries this module's own "
                "token (C0)")
        self._transport = transport
        if owner_account:
            setter = getattr(transport, "_owner_account", None)
            if setter is not None:
                transport._owner_account = str(owner_account).strip()
        self._states = _state_map(states)
        #: The ticket each key of ours was written on, from this process's own
        #: writes (r26): a search is documented as not read-after-write, and the
        #: ticket's own comment read is -- so a lookup asks the remembered
        #: ticket's comments before it trusts the search. The answer is always a
        #: platform read; the memory only says where to look.
        self._seen = {}
        self._bot = (getattr(transport, "scene", {}) or {}).get("bot", "agent")
        self._blocks = blocks_link(blocks_link_config)
        self._done = _statuses(done_statuses)
        if "DONE" not in self._states and len(self._done) == 1 \
                and str(self._done[0]) != "DONE":
            # r25 (2): the project states its done status in its own word
            # ("Done"); that is the state the harness's DONE names, so the map
            # is complete even where the project block gives no `tracker.states`.
            self._states["DONE"] = self._done[0]
        if isinstance(plan_max_chars, bool) or not isinstance(plan_max_chars, int) \
                or plan_max_chars < 1:
            raise ifc.InterfaceRefused(INTERFACE, "start", ifc.ARGUMENT_MISSING,
                                       "plan_max_chars is a positive count")
        self._plan_limit = plan_max_chars
        self._seed = dict(seed or {})
        if not callable(getattr(transport, "read_field", None)) \
                or not callable(getattr(transport, "set_field", None)):
            raise ifc.InterfaceRefused(
                INTERFACE, "start", ifc.ADAPTER_REFUSED,
                "field_unsupported: this transport cannot read or write a field, and "
                "the adapter says so before any write rather than on the first one")

    def platform_word(self, state):
        """The platform's word for a harness state -- the one comparison door.

        `tracker.states` maps a harness state to the project's own word ("DONE"
        -> "Done"); a state without an entry stands for itself. Every place that
        compares a **read-back** (the platform's word) with a harness state asks
        this (r25 2): the gate forwards it, so a caller holding the gated adapter
        can use it too.
        """
        return self._states.get(str(state), str(state))

    def _platform_word(self, state):
        return self.platform_word(state)

    def lookup_on(self, ticket, intent_key):
        """One ticket's own comments, for this key (not the frozen interface, r24 11).

        The enhanced search is documented as not read-after-write, so a comment
        written a moment ago may not appear in it; the ledger knows the ticket of
        every intent, and this reads that ticket's comments **whole** -- the path
        that ends the double write after a settle window. The answer is the same
        kinds `lookup_by_key` gives: a `Found`, `KEY_LOOKUP_MISSING`, or doubt.
        """
        if not _text(ticket).strip() or not _text(intent_key).strip():
            raise ifc.InterfaceRefused(INTERFACE, "lookup_on",
                                       ifc.ARGUMENT_MISSING,
                                       "a ticket and an intent key are required")
        rows = self._listing_of(str(ticket), "lookup_on")
        return self._found_in(rows, intent_key, "lookup_on")

    def contract_seed(self):
        """The keys this fixture declares: the adapter's own, then the transport's."""
        values = dict(self._seed)
        reader = getattr(self._transport, "seed", None)
        if callable(reader):
            values.update(reader() or {})
        return values

    # -- reads ----------------------------------------------------------------
    def read_ticket(self, key):
        if not _text(key).strip():
            raise ifc.InterfaceRefused(INTERFACE, "read_ticket",
                                       ifc.ARGUMENT_MISSING, "no ticket key")
        try:
            payload = self._transport.view(key)
        except Exception as exc:
            raise _refused("read_ticket", ifc.ADAPTER_UNKNOWN, exc, key) from None
        if not isinstance(payload, dict):
            raise ifc.InterfaceRefused(INTERFACE, "read_ticket",
                                       ifc.ADAPTER_UNKNOWN,
                                       "the view is not an object")
        if payload.get("key") != key:
            # r25 (6b), restored by r32: a read answers the key it was asked
            # for, or it is not that ticket
            raise ifc.InterfaceRefused(
                INTERFACE, "read_ticket", ifc.ADAPTER_UNKNOWN,
                "requested %s, the tracker returned %r" % (key, payload.get("key")))
        fields = payload.get("fields") if isinstance(payload.get("fields"), dict) \
            else {}
        status = fields.get("status")
        state = status.get("name") if isinstance(status, dict) else status
        if not isinstance(state, str) or not state.strip():
            raise ifc.InterfaceRefused(
                INTERFACE, "read_ticket", ifc.ADAPTER_UNKNOWN,
                "the view of %s carries no readable status (%r)" % (key, state))
        description = _description_text(fields.get("description"))
        revision = payload.get("rev", payload.get("revision", 0))
        if isinstance(revision, bool) or not isinstance(revision, int):
            revision = 0
        return ifc.TicketView(
            key=key, state=state, revision=revision, title=fields.get("summary"),
            body=description or None,
            dependencies=tuple(self._dependencies(key, fields)),
            plan_digest=(_digest(description) if description else None))

    def _dependencies(self, key, fields):
        links = fields.get("issuelinks")
        if not isinstance(links, list):
            raise ifc.InterfaceRefused(
                INTERFACE, "read_ticket", ifc.ADAPTER_UNKNOWN,
                "the link list of %s cannot be read, so its dependencies are "
                "unknown" % key)
        side = "inwardIssue" if self._blocks["direction"] == "inward" \
            else "outwardIssue"
        found = []
        for row in links:
            if not isinstance(row, dict):
                raise ifc.InterfaceRefused(INTERFACE, "read_ticket",
                                           ifc.ADAPTER_UNKNOWN,
                                           "a link row on %s is not an object" % key)
            link_type = row.get("type")
            name = link_type.get("name") if isinstance(link_type, dict) else None
            if name != self._blocks["name"]:
                continue
            other = row.get(side)
            if not isinstance(other, dict) or not isinstance(other.get("key"), str):
                raise ifc.InterfaceRefused(
                    INTERFACE, "read_ticket", ifc.ADAPTER_UNKNOWN,
                    "a %s link on %s names no issue on its %s side, so its "
                    "dependencies are unknown"
                    % (self._blocks["name"], key, self._blocks["direction"]))
            if other["key"] not in found:
                found.append(other["key"])
        return found

    def _finished(self, state):
        done = {one.strip().casefold() for one in self._done}
        return state.strip().casefold() in done

    def list_ready(self, query):
        if not isinstance(query, dict) or not query.get("keys"):
            raise ifc.InterfaceRefused(INTERFACE, "list_ready", ifc.ADAPTER_UNKNOWN,
                                       "no selection in the query")
        page = query.get("page", 1)
        size = query.get("page_size")
        if isinstance(page, bool) or not isinstance(page, int) or page < 1:
            raise ifc.InterfaceRefused(INTERFACE, "list_ready",
                                       ifc.ARGUMENT_MISSING, "page is a count from 1")
        if size is not None and (isinstance(size, bool) or not isinstance(size, int)
                                 or size < 1):
            raise ifc.InterfaceRefused(INTERFACE, "list_ready",
                                       ifc.ARGUMENT_MISSING,
                                       "page_size is a positive count")
        open_rows = []
        for key in query["keys"]:
            try:
                view = self.read_ticket(key)
            except ifc.InterfaceRefused as exc:
                raise ifc.InterfaceRefused(
                    INTERFACE, "list_ready", ifc.ADAPTER_UNKNOWN,
                    "%s cannot be read, so the board is not whole (%s)"
                    % (key, exc.code)) from None
            if not self._finished(view.state):
                open_rows.append(view)
        if size is None:
            return open_rows if page == 1 else []
        start = (page - 1) * size
        return open_rows[start:start + size]

    def read_comments(self, key):
        if not _text(key).strip():
            raise ifc.InterfaceRefused(INTERFACE, "read_comments",
                                       ifc.ARGUMENT_MISSING, "no ticket key")
        return [self._comment(row, key) for row in self._listing_of(key)]

    @staticmethod
    def _comment(row, key):
        if not _comment_id(row.get("id")):
            raise ifc.InterfaceRefused(
                INTERFACE, "read_comments", ifc.ADAPTER_UNKNOWN,
                "a comment on %s carries no id, so nothing can name it" % key)
        author = row.get("author") if isinstance(row.get("author"), dict) else {}
        author_id = (author.get("accountId") or author.get("account_id") or "")
        try:
            text = tracker_text.flatten(row.get("body"))
        except tracker_text.UnreadableText as exc:
            raise ifc.InterfaceRefused(
                INTERFACE, "read_comments", ifc.ADAPTER_UNKNOWN,
                "a comment on %s holds a node that cannot be read (%s)"
                % (key, exc.node_type)) from None
        # r25 (6a): a `visibility` the credential could read is not the stall -- an
        # ask the credential cannot read at all is; the comment is kept as it
        # came (the frozen `Comment` has no field for a restriction), and the
        # ask text names the trap. The owner check stands on the author.
        return ifc.Comment(comment_id=_comment_id(row.get("id")),
                           author_id=_text(author_id),
                           at=_text(row.get("created") or row.get("updated")),
                           body=text, key=intent_key_in(text))

    def read_plan(self, key):
        """The plan the home holds, with the home's own version and its real digest.

        The digest is computed from the text that stands there, never the one a
        note states (J1): a plan comment edited after its approval keeps its note,
        and a stated digest would let the changed text run. An edited comment is a
        text nobody approved: its digest is not ours, so nothing runs or publishes
        over it until the owner endorses it or comments a plan.

        A plan in the home is a plan note of ours, or a comment whose text is an
        approved plan (an owner's hand-written plan, J3): the newest of them wins,
        so an owner's plan is seen before one of ours and after it.
        """
        if not _text(key).strip():
            raise ifc.InterfaceRefused(INTERFACE, "read_plan",
                                       ifc.ARGUMENT_MISSING, "no ticket key")
        candidates = self._plan_candidates(key)
        if not candidates:
            return ifc.PlanView(locator="", digest="", version="0")
        newest = candidates[-1]
        return ifc.PlanView(locator="jira:%s/comment/%s" % (key, newest["id"]),
                            digest=newest["digest"],
                            version=str(len(candidates)),
                            body=newest["text"])

    def _plan_candidates(self, key):
        """Every comment of the home that is a plan, oldest first (J3)."""
        out = []
        # the stored text, not `read_comments`' view: that one escapes markdown
        for row in self._listing_of(key, "read_plan"):
            raw = _body_of(row)
            kind = kind_of_body(_note_of(raw, intent_key_in(raw) or ""))
            text, digest = _payload_after_key(raw), None
            if kind == "plan" and not text.strip():
                # a plan sent without its text is named by its note alone;
                # `dispatchable` lets no such plan run
                text, digest = "", _plan_digest(raw)
            elif kind is None and jira_plan.is_approved_plan(raw):
                text = jira_plan.document_text(raw)
            elif kind != "plan":
                continue
            out.append({"id": _comment_id(row.get("id")), "text": text,
                        "digest": digest or plan_text_digest(text)})
        return out

    def read_field(self, key, field):
        if not _text(key).strip() or not _text(field).strip():
            raise ifc.InterfaceRefused(INTERFACE, "read_field",
                                       ifc.ARGUMENT_MISSING,
                                       "a key and a field are required")
        seed = self.contract_seed()
        if seed.get("unwritable_field") == field:
            raise ifc.InterfaceRefused(INTERFACE, "read_field", ifc.ADAPTER_REFUSED,
                                       "the field %r is one this adapter will not "
                                       "read" % (field,))
        try:
            value = self._transport.read_field(key, field)
        except Exception as exc:
            raise _refused("read_field", ifc.ADAPTER_UNKNOWN, exc, key) from None
        if value is None:
            return ifc.FieldView(value="", version="")
        if not isinstance(value, str):
            raise ifc.InterfaceRefused(INTERFACE, "read_field", ifc.ADAPTER_UNKNOWN,
                                       "the field %r on %s is not text"
                                       % (field, key))
        return ifc.FieldView(value=value, version=_digest(value))

    def lookup_by_key(self, intent_key):
        if not _text(intent_key).strip():
            raise ifc.InterfaceRefused(INTERFACE, "lookup_by_key",
                                       ifc.ARGUMENT_MISSING, "no intent key")
        row = self._row_for_key(intent_key)
        return self._found_in([row], intent_key, "lookup_by_key")

    def _mover(self):
        """Our own account (r24 8): myself's accountId, else the scene's bot."""
        try:
            answered = str(self.principal_account() or "")
        except ifc.InterfaceRefused:
            answered = ""
        return answered or str(self._bot or "")

    def moved_by_us(self, key, state, expected_version=None, not_before=None):
        """Was the ticket's NEWEST status change this harness moving it to `state`?

        r27 (3): the platform's change history, read at once (no search index),
        and the move must be the last status change: by the account this
        credential writes as, to the platform's word for `state`, from the word
        for `expected_version` when one is stated, and not older than the attempt
        (`not_before`) by more than five minutes of clock difference. An older
        move of ours, reopened and then moved by somebody else, is not ours. A
        refusal or an unreadable row is "not known", never "ours".
        """
        mover = self._mover()
        if not mover:
            return False
        word = self._platform_word(state)
        rows = [row for row in self._history(key)
                if _text(row.get("field")).lower() == "status"]
        if not rows:
            return False
        last = rows[-1]
        if _text(last.get("to")) != word or _text(last.get("by")) != mover:
            return False
        if expected_version is not None \
                and _text(last.get("from")) != self._platform_word(expected_version):
            return False
        if not_before:
            moved_at = _moment(last.get("at_ms"))
            began = _moment(not_before)
            if began is None:
                return False
            # r32: a move with no stated time is not this attempt's -- Jira
            # always states `created`, so a row without one is a wrong double
            if moved_at is None or moved_at < began - 300:
                return False
        return True

    def moved_since(self, key, state, expected_version=None, not_before=None):
        """Did OUR move to `state` happen since the attempt (not the newest)?

        r28: the case a note's loss leaves behind -- the transition landed, its
        note was never written, and a person moved the ticket back. The move is
        ours, from the state it stood on to the one meant, not older than the
        attempt by more than five minutes; a later change by anybody does not
        erase it. A refusal or an unreadable row is "not known", never "ours".
        """
        mover = self._mover()
        if not mover:
            return False
        word = self._platform_word(state)
        before = (self._platform_word(expected_version)
                  if expected_version is not None else None)
        began = _moment(not_before) if not_before else None
        for row in self._history(key):
            if _text(row.get("field")).lower() != "status":
                continue
            if _text(row.get("to")) != word or _text(row.get("by")) != mover:
                continue
            if before is not None and _text(row.get("from")) != before:
                continue
            if began is not None:
                moved_at = _moment(row.get("at_ms"))
                if moved_at is None or moved_at < began - 300:
                    continue
            return True
        return False

    def _we_moved_it(self, key, state):
        """Did our own account move this ticket to `state` at any time?"""
        mover = self._mover()
        if not mover:
            return False
        word = self._platform_word(state)
        for row in self._history(key):
            if _text(row.get("field")).lower() != "status":
                continue
            if _text(row.get("to")) != word:
                continue
            if _text(row.get("by")) == mover:
                return True
        return False

    def read_settings(self):
        try:
            rows = _listing(self._transport.settings())
        except Exception as exc:
            raise _refused("read_settings", ifc.ADAPTER_UNKNOWN, exc) from None
        if rows is None:
            raise ifc.InterfaceRefused(INTERFACE, "read_settings",
                                       ifc.ADAPTER_UNKNOWN,
                                       "the settings answer is not a listing")
        out = []
        for row in rows:
            if row.get("state") not in ifc.SETTING_STATES:
                continue
            out.append(ifc.SettingView(name=row.get("name") or "",
                                       state=row["state"], value=row.get("value")))
        return out

    def _row_for_key(self, intent_key, call="lookup_by_key"):
        """The one row the search answers for this whole key, or a typed refusal.

        r26: the search is documented as not read-after-write, while a ticket's
        own comment read is. For a key this process wrote, the ticket it was
        written on is remembered, and that ticket's comments are read first --
        still a platform read, only a better place to look. A remembered ticket
        whose comments no longer carry the key falls through to the search (the
        object may have been deleted), and the search stays the only path for a
        key this process did not write.
        """
        remembered = self._seen.get(intent_key)
        if remembered:
            rows = self._listing_of(remembered, call)
            carriers = [dict(row, ticketKey=remembered) for row in rows
                        if intent_key_in(_body_of(row)) == intent_key]
            try:
                return self._one_carrier(carriers, intent_key, call)
            except ifc.InterfaceRefused as exc:
                if exc.code != ifc.KEY_LOOKUP_MISSING:
                    raise
        try:
            rows = _listing(self._transport.search(_jql_for(intent_key)))
        except Exception as exc:
            raise _refused(call, ifc.ADAPTER_UNKNOWN, exc) from None
        if rows is None:
            raise ifc.InterfaceRefused(INTERFACE, call, ifc.ADAPTER_UNKNOWN,
                                       "the search answer is not a listing, so %s "
                                       "is not known to be absent" % intent_key)
        row = self._one_carrier(rows, intent_key, call)
        on = _text(row.get("ticketKey")) or _text(row.get("ticket"))
        if on:
            self._seen[intent_key] = on
        return row

    def _one_carrier(self, rows, intent_key, call):
        """The one row carrying this whole key, or a typed refusal."""
        carries = [row for row in rows
                   if intent_key_in(_body_of(row)) == intent_key]
        if not carries:
            raise ifc.InterfaceRefused(INTERFACE, call, ifc.KEY_LOOKUP_MISSING,
                                       intent_key)
        if len(carries) > 1:
            raise ifc.InterfaceRefused(
                INTERFACE, call, ifc.ADAPTER_UNKNOWN,
                "%d objects carry %s (%s): a duplicate is doubt, not a find"
                % (len(carries), intent_key,
                   ", ".join(sorted(_comment_id(row.get("id")) for row in carries))))
        return carries[0]

    def _found_in(self, rows, intent_key, call):
        """The one row carrying this whole key, as the `Found` its kind gives."""
        row = self._one_carrier(rows, intent_key, call)
        body = _body_of(row)
        note = _note_of(body, intent_key)
        kind = kind_of_body(note)
        if kind is None:
            raise ifc.InterfaceRefused(INTERFACE, call, ifc.ADAPTER_UNKNOWN,
                                       "the object carrying %s names no kind"
                                       % intent_key)
        remote_id = _comment_id(row.get("id"))
        if kind == "transition":
            key, state = _transition_of(note)
            held = self.read_ticket(key)
            if held.state != self._platform_word(state) \
                    and not self._we_moved_it(key, state):
                raise ifc.InterfaceRefused(
                    INTERFACE, call, ifc.ADAPTER_UNKNOWN,
                    "the note for %s is on %s but the status is %r, not %r, and "
                    "the history does not show our change: begun, not done"
                    % (intent_key, key, held.state, self._platform_word(state)))
            return ifc.Found(key=intent_key, remote_id=remote_id, kind=kind,
                             body_hash=_digest(body))
        if kind == "field":
            key, field = _field_of(note)
            written = _field_value(note)
            current = self.read_field(key, field)
            if str(current.value or "") != written:
                raise ifc.InterfaceRefused(
                    INTERFACE, call, ifc.ADAPTER_UNKNOWN,
                    "the note for %s wrote %s=%r and the field is %r: it was "
                    "overwritten after our write, so this is begun, not done"
                    % (intent_key, field, written, current.value or ""))
            return ifc.Found(key=intent_key, remote_id=remote_id, kind=kind,
                             body_hash=_digest(written))
        if kind == "comment":
            # r27 (2): the hash is the PLATFORM's body with this adapter's own
            # marker taken off -- the same function that puts it on -- so a
            # comment cut or changed on the platform is not this write, and a
            # restart (no memory) reads the same answer.
            text = comment_text(body, intent_key)
            return ifc.Found(key=intent_key, remote_id=remote_id, kind=kind,
                             body_hash=_digest(_body_with_key(text, intent_key)))
        return ifc.Found(key=intent_key, remote_id=remote_id, kind=kind,
                         body_hash=_digest(body))

    def _spent_field(self, intent_key, row):
        """(ticket, field, value) of the field note in this row, or None."""
        note = _note_of(_body_of(row), intent_key)
        if kind_of_body(note) != "field":
            return None
        try:
            key, field = _field_of(note)
        except ifc.InterfaceRefused:
            return None
        return key, field, note.splitlines()[0].split("=", 1)[-1]

    def _notes(self, key):
        notes = []
        for comment in self.read_comments(key):
            body = comment.body or ""
            note = _note_of(body, comment.key or "")
            kind = kind_of_body(note)
            if kind is None:
                continue
            notes.append({"id": comment.comment_id, "kind": kind, "note": note,
                          "body": body, "text": _payload_after_key(body)})
        return notes

    # -- writes ---------------------------------------------------------------
    def comment(self, key, body, intent_key):
        self._require_write_args(key, intent_key)
        if not _text(body).strip():
            raise ifc.InterfaceRefused(INTERFACE, "comment",
                                       ifc.ARGUMENT_MISSING, "no comment body")
        # r27 (2): the marker is the adapter's own, put on exactly once -- so the
        # platform's body, with that one marker off (`comment_text`), is the
        # caller's text and the hash can be read back after a restart.
        text = _text(body)
        note = comment_note(key, text)
        try:
            row = self._row_for_key(intent_key, "comment")
        except ifc.InterfaceRefused as exc:
            if exc.code != ifc.KEY_LOOKUP_MISSING:
                raise
            row = None
        if row is not None:
            standing = _body_of(row)
            on = _text(row.get("ticketKey")) or _text(row.get("ticket"))
            if on and on != key:
                raise ifc.InterfaceRefused(
                    INTERFACE, "comment", ifc.INTENT_KEY_REQUIRED,
                    "%s is already on %s, so it is not this ticket's write"
                    % (intent_key, on))
            wanted = _body_with_key(note, intent_key)
            if standing != wanted:
                raise ifc.InterfaceRefused(
                    INTERFACE, "comment", ifc.INTENT_KEY_REQUIRED,
                    "%s already stands on %s with another text: one intent key is "
                    "one comment" % (intent_key, key))
            return ifc.Delivery("read_back", key=intent_key,
                                remote_id=_comment_id(row.get("id")),
                                read_back=_digest(standing))
        return self._post(key, note, intent_key, "comment")

    def transition(self, key, state, source_id, intent_key):
        """Read the state, write it, read it back, then -- only then -- the note.

        Our note is found by its whole key, never by the text it happens to carry,
        so a note of another write is never taken for ours. A read-back that shows
        the change did not land leaves no note and may be written again; a change
        that landed and whose note is missing gets only the note.
        """
        self._require_write_args(key, intent_key)
        if not _text(source_id).strip():
            raise ifc.InterfaceRefused(INTERFACE, "transition",
                                       ifc.ARGUMENT_MISSING, "no owner source")
        if state not in schema.TICKET_STATES:
            # r23 (9): the interface's state vocabulary is closed, and a real
            # Jira's own word ("Done") is not in it. The platform's word is what
            # `read_ticket` answers; a word outside the closed list is refused
            # naming both, because this build has no project-level word mapping
            # (see the report's finding).
            raise ifc.InterfaceRefused(
                INTERFACE, "transition", ifc.ILLEGAL_TRANSITION,
                "%r is not a ticket state %s; nothing is written (a project whose "
                "statuses are other words needs a mapping this build does not "
                "carry)" % (state, list(schema.TICKET_STATES)))
        note = transition_note(key, state, source_id)
        word = self._platform_word(state)
        ticket = self.read_ticket(key)
        # r28: a ticket we closed once and a person reopened is moved again. What
        # that old move proved (it landed and its note was lost) is the writer's
        # question -- it knows the attempt's time -- never a reason to skip a move
        # this call was asked for.
        if ticket.state != word:
            try:
                self._transport.transition(key, word)
            except Exception as exc:
                raise _refused("transition", ifc.ADAPTER_REFUSED, exc, key) from None
            held = self.read_ticket(key)
            if held.state != word:
                return ifc.Delivery(
                    "mismatch", key=intent_key, read_back=held.state,
                    mismatch="the change did not land: the state reads %r, not %r, "
                             "and no note is posted" % (held.state, word))
        elif self._mover() and not self.moved_by_us(key, state):
            # r28: the ticket already reads the word, and the newest move into it
            # is somebody else's. A note saying this harness made it would be a
            # false record, so nothing is posted and the caller hears a mismatch.
            return ifc.Delivery(
                "mismatch", key=intent_key, read_back=ticket.state,
                mismatch="the ticket already reads %r and the last move into it "
                         "was not this harness's: no note is posted"
                         % (ticket.state,))
        remote_id = self._note_with_key(key, intent_key)
        if remote_id is None:
            remote_id = self._post(key, note, intent_key, "transition").remote_id
        held = self.read_ticket(key)
        return ifc.Delivery("read_back", key=intent_key, remote_id=remote_id,
                            read_back=held.state,
                            mismatch=None if held.state == word else
                            "the state was changed after this write: it reads %r"
                            % (held.state,))

    def _note_with_key(self, key, intent_key):
        """The id of the ticket's own comment carrying this whole key, or None."""
        for row in self._listing_of(key):
            if intent_key_in(_body_of(row)) == intent_key:
                return _comment_id(row.get("id"))
        return None

    def _listing_of(self, key, call="read_comments"):
        try:
            rows = _listing(self._transport.comments(key))
        except Exception as exc:
            raise _refused(call, ifc.ADAPTER_UNKNOWN, exc, key) from None
        if rows is None:
            raise ifc.InterfaceRefused(INTERFACE, call,
                                       ifc.ADAPTER_UNKNOWN,
                                       "the comments answer for %s is not a listing"
                                       % key)
        return rows

    def _history(self, key):
        """The ticket's change history, oldest first, or ADAPTER_UNKNOWN."""
        reader = getattr(self._transport, "history", None)
        if not callable(reader):
            raise ifc.InterfaceRefused(
                INTERFACE, "lookup_by_key", ifc.ADAPTER_UNKNOWN,
                "the platform answers no change history for %s, so who changed it "
                "last is not known" % key)
        try:
            rows = reader(key)
        except Exception as exc:
            raise _refused("lookup_by_key", ifc.ADAPTER_UNKNOWN, exc, key) from None
        if not isinstance(rows, list):
            raise ifc.InterfaceRefused(
                INTERFACE, "lookup_by_key", ifc.ADAPTER_UNKNOWN,
                "the change history of %s is not a listing" % key)
        return [dict(row) for row in rows if isinstance(row, dict)]

    #: what `publish_plan` posts for a plan, for the caller that stores it
    plan_body = staticmethod(plan_body)
    #: what `comment` posts for a comment, for the caller that stores it
    comment_body = staticmethod(comment_body)

    def publish_plan(self, key, plan, expected_version, intent_key):
        """Publish the whole plan text, then one line with its key and digest.

        A text longer than the home takes is refused before anything is written,
        never cut, and the read-back compares the digest of what stands there.
        """
        self._require_write_args(key, intent_key)
        if not _text(key).strip():
            raise ifc.InterfaceRefused(INTERFACE, "publish_plan",
                                       ifc.ARGUMENT_MISSING, "no ticket key")
        if not isinstance(plan, ifc.PlanView):
            raise ifc.InterfaceRefused(INTERFACE, "publish_plan",
                                       ifc.ARGUMENT_MISSING, "a PlanView is required")
        text = plan.body or ""
        if len(text) > self._plan_limit:
            raise ifc.InterfaceRefused(
                INTERFACE, "publish_plan", ifc.ARGUMENT_MISSING,
                "the plan is %d characters and the home of %s takes %d: nothing is "
                "written, and a plan is never cut"
                % (len(text), key, self._plan_limit))
        current = self.read_plan(key)
        if expected_version is None or str(expected_version) != current.version:
            raise ifc.InterfaceRefused(INTERFACE, "publish_plan",
                                       ifc.VERSION_CONFLICT,
                                       "the home of %s is at version %s, not %s"
                                       % (key, current.version, expected_version))
        body = _body_with_key(plan_body(key, plan), intent_key)
        try:
            answer = self._transport.comment(key, body)
        except Exception as exc:
            raise _refused("publish_plan", ifc.ADAPTER_REFUSED, exc, key) from None
        written = self.read_plan(key)
        return ifc.Delivery(
            "read_back", key=intent_key,
            remote_id=_comment_id((answer or {}).get("id")
                                  if isinstance(answer, dict) else None),
            read_back=written.digest,
            mismatch=None if written.digest == plan.digest else
            "the plan reads back digest %r, not %r" % (written.digest, plan.digest))

    def set_field(self, key, field, value, expected_version, intent_key):
        """Write one field over the version read, then its note, then read it back.

        The frozen interface (T5) and the contract suite ask for the note after the
        field: this call writes the field, posts the note that carries its key, and
        reads the field back. A key already spent answers the note it made instead of
        writing again, and a key spent on another field write is refused.
        """
        self._require_write_args(key, intent_key)
        for name, item in (("field", field), ("value", value)):
            if not _text(item).strip():
                raise ifc.InterfaceRefused(INTERFACE, "set_field",
                                           ifc.ARGUMENT_MISSING, "no %s given" % name)
        seed = self.contract_seed()
        if seed.get("unwritable_field") == field:
            raise ifc.InterfaceRefused(INTERFACE, "set_field", ifc.ADAPTER_REFUSED,
                                       "the field %r is one this adapter will not "
                                       "write" % (field,))
        before = self.read_field(key, field)
        spent = None
        try:
            self.lookup_by_key(intent_key)
        except ifc.InterfaceRefused as exc:
            if exc.code != ifc.KEY_LOOKUP_MISSING:
                raise
        else:
            row = self._row_for_key(intent_key, "set_field")
            spent = self._spent_field(intent_key, row)
            if spent != (key, field, value):
                raise ifc.InterfaceRefused(
                    INTERFACE, "set_field", ifc.DUPLICATE_EVENT,
                    "%s was spent on the field write %r, not on this one"
                    % (intent_key, spent))
            return ifc.Delivery("read_back", key=intent_key,
                                remote_id=_comment_id(row.get("id")),
                                read_back=spent[2])
        if str(expected_version) != before.version:
            raise ifc.InterfaceRefused(INTERFACE, "set_field", ifc.VERSION_CONFLICT,
                                       "the field %r on %s is at another version"
                                       % (field, key))
        try:
            self._transport.set_field(key, field, value)
        except Exception as exc:
            raise _refused("set_field", ifc.ADAPTER_REFUSED, exc, key) from None
        posted = self._post(key, field_note(key, field, value), intent_key, "field")
        now = self.read_field(key, field)
        if now.value != value:
            raise ifc.InterfaceRefused(INTERFACE, "set_field", ifc.ADAPTER_UNKNOWN,
                                       "the field %r on %s reads back %r"
                                       % (field, key, now.value))
        return ifc.Delivery("read_back", key=intent_key,
                            remote_id=posted.remote_id, read_back=now.value)

    def validate_delivery(self, key, expected):
        if not _text(key).strip() or expected is None:
            raise ifc.InterfaceRefused(INTERFACE, "validate_delivery",
                                       ifc.ARGUMENT_MISSING,
                                       "a key and a delivery are required")
        found = self.lookup_by_key(expected.key) if expected.key else None
        if found is None or (expected.remote_id
                             and found.remote_id != expected.remote_id):
            raise ifc.InterfaceRefused(INTERFACE, "validate_delivery",
                                       ifc.ADAPTER_UNKNOWN,
                                       "the read-back is not this delivery")
        return expected

    def _post(self, key, note, intent_key, kind):
        if kind_of_body(note) is None:
            raise ifc.InterfaceRefused(INTERFACE, kind, ifc.ARGUMENT_MISSING,
                                       "a note names its kind in its first token")
        body = _body_with_key(note, intent_key)
        try:
            answer = self._transport.comment(key, body)
        except Exception as exc:
            raise _refused(kind, ifc.ADAPTER_REFUSED, exc, key) from None
        self._seen[intent_key] = key
        return ifc.Delivery("read_back", key=intent_key,
                            remote_id=_comment_id((answer or {}).get("id")
                                                  if isinstance(answer, dict) else None),
                            read_back=_digest(body))

    @staticmethod
    def _require_write_args(key, intent_key):
        if not _text(key).strip():
            raise ifc.InterfaceRefused(INTERFACE, "write", ifc.ARGUMENT_MISSING,
                                       "no ticket key")
        if not _text(intent_key).strip():
            raise ifc.InterfaceRefused(INTERFACE, "write", ifc.INTENT_KEY_REQUIRED,
                                       "a write carries bvh:<intent id> (LED-4)")


def _description_text(value):
    if value is None:
        return ""
    try:
        return tracker_text.flatten(value)
    except tracker_text.UnreadableText as exc:
        raise ifc.InterfaceRefused(
            INTERFACE, "read_ticket", ifc.ADAPTER_UNKNOWN,
            "the text holds a node that cannot be read (%s)" % exc.node_type) \
            from None


def _body_of(row):
    body = row.get("body")
    if isinstance(body, dict):
        body = jira_plan.body_of({"body": body})
    return body if isinstance(body, str) else ""


def _note_of(body, intent_key):
    lines = (body or "").splitlines()
    if lines and intent_key and lines[-1].strip().split(" ", 1)[0] == intent_key:
        lines = lines[:-1]
    return "\n".join(lines)


def _payload_after_key(body):
    """The plan's own text: what stands after its note line and before its key line.

    One form for the text on both sides (J2): no trailing blank lines and exactly
    one line break at the end. The key line follows the text, so the break before
    it belongs to the text — a round trip gives back the bytes that were sent, and
    a digest approved before this form existed (a text already ending in one line
    break) keeps its meaning.
    """
    # split at "\n" only: splitlines() also cuts at a form feed or U+2028, and
    # the text put together again would be another text
    lines = jira_plan.document_text(body).rstrip("\n").split("\n")
    if lines[-1].strip().split(" ", 1)[0].startswith(INTENT_PREFIX):
        lines = lines[:-1]
    return jira_plan.document_text("\n".join(lines[1:]))


def plan_text_digest(text):
    """The digest of the text that stands there — computed, never stated (J1)."""
    normalised = (text or "").replace("\r\n", "\n").replace("\r", "\n")
    return hashlib.sha256(normalised.encode("utf-8")).hexdigest()


def _plan_digest(body):
    """The digest the plan's note states, or ""."""
    head = (body or "").strip().split("\n", 1)[0].split()
    return head[2] if len(head) > 2 else ""


def _transition_of(note):
    head = note.splitlines()[0]
    try:
        rest = head.split(":", 1)[1].strip()
        key, state = rest.split("->", 1)
    except (IndexError, ValueError):
        raise ifc.InterfaceRefused(INTERFACE, "lookup_by_key", ifc.ADAPTER_UNKNOWN,
                                   "a transition note does not name its ticket and "
                                   "state") from None
    return key.strip(), state.split("(", 1)[0].strip()


def _field_of(note):
    head = note.splitlines()[0]
    try:
        rest = head.split(":", 1)[1].strip()
        key, pair = rest.split(" ", 1)
        field, _value = pair.split("=", 1)
    except (IndexError, ValueError):
        raise ifc.InterfaceRefused(INTERFACE, "lookup_by_key", ifc.ADAPTER_UNKNOWN,
                                   "a field note does not name its ticket and field") \
            from None
    return key.strip(), field.strip()


def _field_value(note):
    """The value our field note recorded, as it was written (`field: K F=V`)."""
    head = note.splitlines()[0]
    try:
        rest = head.split(":", 1)[1].strip()
        _key, pair = rest.split(" ", 1)
        _field, value = pair.split("=", 1)
    except (IndexError, ValueError):
        raise ifc.InterfaceRefused(INTERFACE, "lookup_by_key", ifc.ADAPTER_UNKNOWN,
                                   "a field note does not state the value it "
                                   "wrote") from None
    return value


def _body_with_key(body, key):
    body = body or ""
    return body.rstrip("\n") + ("\n" if body.strip() else "") + key


def run_scene(scene):
    saved = os.environ.get(selftest_gate.ENV)
    os.environ[selftest_gate.ENV] = _SELFTEST_TOKEN
    try:
        transport = SceneTransport(dict(scene.get("tracker") or scene))
        adapter = JiraTrackerAdapter(transport=transport)
        case = scene.get("case") or "view"
        key = scene.get("key") or "PROJ-7"
        if case == "view":
            ticket = adapter.read_ticket(key)
            return {"case": case, "key": ticket.key, "state": ticket.state,
                    "dependencies": list(ticket.dependencies)}
        if case == "transition":
            delivery = adapter.transition(
                key, scene.get("state") or "DONE",
                scene.get("source") or "jira:comment:1001",
                scene.get("intent") or "bvh:adapter-scene")
            return {"case": case, "state": delivery.read_back,
                    "writes": sum(1 for one in transport.writes
                                  if one[0] == "transition")}
        raise ifc.InterfaceRefused(INTERFACE, "scene", ifc.ARGUMENT_MISSING,
                                   "%r is not a scene case" % (case,))
    finally:
        if saved is None:
            os.environ.pop(selftest_gate.ENV, None)
        else:
            os.environ[selftest_gate.ENV] = saved


def main(argv=None):
    import argparse
    import json
    from pathlib import Path
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--scene", required=True,
                        help="a JSON scene the offline check runs")
    args = parser.parse_args(argv)
    try:
        scene = json.loads(Path(args.scene).read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        print(json.dumps({"code": "scene_unreadable",
                          "detail": type(exc).__name__}))
        return 2
    try:
        result = run_scene(scene)
    except ifc.InterfaceRefused as exc:
        print(json.dumps({"code": exc.code, "detail": exc.detail}))
        return 1
    except Exception as exc:
        print(json.dumps({"code": "scene_refused", "detail": type(exc).__name__}))
        return 2
    print(json.dumps(result, sort_keys=True))
    return 0


if __name__ == "__main__":
    sys.exit(main())
