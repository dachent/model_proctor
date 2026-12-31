"""The two CodeHost transports: Bitbucket and GitHub, over an injected transport.

The bar is written once and runs against whichever transport it is given: a
recorded one in this repository's tests, a live one in the owner's sitting. No
module here reaches a network; `Transport` is a callable that answers a request
with a `Reply`, and the suite's recorded transport refuses any request the
recording does not hold, so a test cannot make a live call.

What the two platforms state, and what this file therefore reads:

  * **a bearer goes only to its own API.** An absolute URL is sent only when its
    scheme and host are the API's own; any other (a `next` from an answer, a
    redirect) is refused **before** the call, so no recording or answer can make
    this file hand out a token (`H7`).
  * **every page is read to its end** (reviews, comments, pull requests, runs,
    jobs, restrictions, diffstat). A page left unread is `not all shown`, which a
    caller treats as unknown and therefore as no check (`H8`).
  * **only `success` is not red**: a run's conclusion `stale`, `timed_out`,
    `action_required` or `startup_failure` is not a pass, on either platform; a
    Bitbucket pipeline is successful only when its `state.result` is
    `SUCCESSFUL` — `COMPLETED` alone says nothing (`H5`, `B7`).
  * **an account is its stable id**, never a nickname; a shortened commit hash is
    compared by the platform's own rule (a prefix of 12 or more hex digits),
    never as unequal text (`H9`).

Two stated refusals: `tree_of` on Bitbucket (`NOT_IMPLEMENTED` — its REST
surface states no tree; the tree question is the two-dot diffstat, `same_tree`),
and any answer this file cannot read, which is `ADAPTER_UNKNOWN` rather than a
guess.
"""
import base64
import hashlib
import json
import os
import re
import sys
from datetime import datetime, timezone
from typing import NamedTuple
from urllib.parse import quote, urlsplit

_HERE = os.path.dirname(os.path.abspath(__file__))
_REPO = os.path.dirname(os.path.dirname(os.path.dirname(_HERE)))
_PKG = os.path.dirname(_HERE)
_CORE = os.path.join(_REPO, "core")
for _path in (_CORE, _PKG):
    if _path not in sys.path:
        sys.path.insert(0, _path)

import interfaces as ifc
import approval  # noqa: E402
import pr_words  # noqa: E402

INTERFACE = "CodeHost"
#: The controls this module is the live implementation of (CTL-1).
CONTROLS = ()
CHECK_NAME = "governor-bar"
CHECK_STATES = ("success", "failure", "pending", "neutral")
#: What a check that must *block* is posted as (`H3`: neutral counts as passed).
BLOCKING = "failure"
#: Only these conclusions are green; everything else, read or unread, is not.
GREEN = ("success", "green")
#: A page count past this is "not all shown", never a silent truncation.
MAX_PAGES = 50
SHORT_SHA = re.compile(r"^[0-9a-f]{12,39}$")
#: A revision `/src/{commit}/{path}` resolves itself: 7 to 40 hex characters is
#: a commit's own name and one path segment is all it needs (r47). Any other
#: revision is a branch or tag and is resolved to its commit before the read.
COMMIT_NAME = re.compile(r"^[0-9a-f]{7,40}$")
#: One branch spelling, the one both platforms key their branches by: a ref
#: written `refs/heads/main` is the branch `main` (M-8).
HEADS = "refs/heads/"


def _plain(ref):
    """`refs/heads/<name>` -> `<name>`; anything else unchanged."""
    text = str(ref)
    return text[len(HEADS):] if text.startswith(HEADS) else text
#: The bar's findings key: an approval's key and its grammar live in
#: `approval.KEY_SHAPE` (one shape, minted there and parsed here).
#: A findings list's key: the pull request, the head, the list's own occasion
#: and -- since r20 (7d) -- a digest of the list's own content, so a changed
#: list is another object; the occasion is the list's sequence (S-4/S-5), so a
#: list that returns to an earlier text is another object too. Both are
#: optional: keys written before either are still read (the hash that decides
#: is rebuilt from the text the host states, with the key). One grammar:
#: `approval.FINDINGS_SHAPE`, minted there and parsed here.
FINDINGS_KEY = approval.FINDINGS_SHAPE


class Reply(NamedTuple):
    """One transport answer: the status, the body, and the headers as a tuple."""

    status: int
    body: bytes = b""
    headers: tuple = ()

    def header(self, name):
        for key, value in self.headers:
            if key.lower() == name.lower():
                return value
        return None


class RateLimited(RuntimeError):
    """A 429: the caller backs off and counts it; the bar never guesses a pass."""

    def __init__(self, url, retry_after=None):
        self.url = url
        self.retry_after = retry_after
        super().__init__("429 from %s (retry after %s)" % (url, retry_after))


class TransportRefused(RuntimeError):
    """The transport itself refused: no recording, no route, or a foreign host."""


class NotAllShown(ifc.InterfaceRefused):
    """A listing whose later page was not read: unknown, never a pass."""

    def __init__(self, call, detail=""):
        super().__init__(INTERFACE, call, ifc.ADAPTER_UNKNOWN,
                         detail or "the listing was not read to its end")


class NotThere(ifc.InterfaceRefused):
    """A 404: the platform says there is no such thing. Every other answer that
    did not come is unreadable, never an absence."""

    def __init__(self, call, detail=""):
        super().__init__(INTERFACE, call, ifc.ADAPTER_UNKNOWN, detail)
        #: The platform stated the absence (a 404), not a failed read. The code
        #: is the contract's ADAPTER_UNKNOWN; this is the fact a reader needs to
        #: tell "no such file" from "the host could not answer".
        self.not_found = True


class NotImplementedRefusal(ifc.InterfaceRefused):
    """A transport that cannot answer this question says so, by name."""

    def __init__(self, call):
        super().__init__(INTERFACE, call, ifc.NOT_IMPLEMENTED,
                         "this transport states no tree for that question")


class FirstCommit(NamedTuple):
    """The oldest commit holding a path, and the account the host states for it.

    R24 (AUT-2): the first commit on `main` that holds the manifest is read from
    the host, never from a local note. The platforms state no account that
    *pushed* a given commit in this answer; `pusher` is what the answer itself
    states when it states one, and None otherwise -- the pin records that it
    does not rather than guessing an author from the commit.
    """
    sha: str
    pusher: str = None


class SameTree(NamedTuple):
    """The one answer the tree question has: equal, different, or not shown."""

    same: object = None          # True, False, or None when it was not shown
    why: str = ""

    @property
    def known(self):
        return self.same is not None


class Account(NamedTuple):
    """One account by its stable id, with the login the platform shows."""

    id: str
    login: str = ""


class MergedPr(NamedTuple):
    """A merged pull request the host states, with the times a ticket needs.

    `view` is the host's own `pr_state`; `merged_at` is what the listing states
    (a host that states none leaves it empty), so a caller can refuse a merge
    older than the ticket it would close.
    """

    number: int
    view: object
    merged_at: str = ""

    def as_dict(self):
        return {"id": self.id, "login": self.login}


def _answer_message(answer):
    """The platform's own `message` (or `error.message`) from a refused answer."""
    raw = getattr(answer, "body", b"") or b""
    try:
        body = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return "status %s" % getattr(answer, "status", "?")
    if isinstance(body, dict):
        message = body.get("message")
        if not message and isinstance(body.get("error"), dict):
            message = body["error"].get("message")
        if message:
            return str(message)
    return "status %s" % getattr(answer, "status", "?")


def _refuse(call, code, detail=None):
    raise ifc.InterfaceRefused(INTERFACE, call, code, detail)


def _text(value, call, name, required=True):
    if value is None and not required:
        return None
    if not isinstance(value, str) or not value.strip():
        _refuse(call, ifc.ARGUMENT_MISSING, name)
    return value.strip()


def _keyed(body, intent_key):
    """The body with the intent key's own line: the key goes **into** the object.

    A lookup is evidence from the platform, not from this process's memory, so
    the key an `open_pr` was given is written into the pull request's text
    (`remote_writes.body_with_key`'s form: one line, last) and found there later
    by any host, in any process.
    """
    import remote_writes
    return remote_writes.body_with_key(body or "", intent_key)


GOVERNOR_CHECK = "governor-bar"


def _best(current, verdict):
    """Two rules of one kind add up: the strongest verdict wins.

    `"unknown"` beats nothing (a rule whose bypass cannot be read proves
    nothing); `"none"` (no bypass) and `"owner"` are both sufficient; `"others"`
    says somebody else may go around, so a sufficient rule beside it still
    holds and only an `"others"`-only set is absent.
    """
    order = {None: 0, "unknown": 1, "others": 2, "owner": 3, "none": 4}
    if current is None:
        return verdict
    if verdict is None:
        return current
    return verdict if order.get(verdict, 0) > order.get(current, 0) else current


def _bypass_verdict(bypass, owner):
    """What a bypass list states: `none`, `owner`, `others` or `unknown`.

    An **empty list that the platform states** is "no bypass"; a list of org
    admins or the admin role, or the owner's own login, is "the owner"; any other
    actor is "others". The list is never guessed: a missing one is `unknown`.
    """
    if not isinstance(bypass, list):
        return "unknown"
    if not bypass:
        return "none"
    result = "none"
    for one in bypass:
        if not isinstance(one, dict):
            return "unknown"
        kind = str(one.get("actor_type") or "")
        login = str(one.get("login") or one.get("slug") or "")
        if kind == "OrganizationAdmin":
            continue
        if kind == "RepositoryRole" and str(one.get("actor_id")) == "5":
            continue
        if owner and (login == owner or str(one.get("actor_id")) == owner):
            result = "owner"
            continue
        return "others"
    return result if result == "owner" else "owner"


def _classic_owner_only(body, owner):
    """GitHub's classic push restrictions: `none`, `owner` or `others`.

    `None` when the rules state no restrictions at all. A restrictions object
    with users/teams names who may push: the owner alone is `owner`, anybody
    else is `others`.
    """
    restrictions = body.get("restrictions") if isinstance(body, dict) else None
    if not restrictions:
        return None
    users = [str(one) for one in restrictions.get("users") or ()]
    teams = [str(one) for one in restrictions.get("teams") or ()]
    if teams:
        return "others"
    if not users:
        return "none"
    return "owner" if owner and set(users) == {owner} else "others"


def _merged(number, view, merged_at):
    return MergedPr(number=int(number), view=view,
                    merged_at=str(merged_at or ""))


def stamp(value):
    """One host time as a comparable instant, or None when it is not a time.

    GitHub states `...Z`, Bitbucket `...+00:00`, and either may carry
    microseconds: two words for one instant must compare as times, never as
    text (a string compare puts `.123456+00:00` before `Z`).
    """
    text = str(value or "").strip()
    if not text:
        return None
    if text.endswith(("Z", "z")):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def iso_at(value):
    """An instant as the state file keeps it, or "" for something no clock gave."""
    if value is None:
        return ""
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return datetime.fromtimestamp(float(value), timezone.utc).isoformat()
    one = stamp(value)
    return one.isoformat() if one is not None else ""


def _branch(ref):
    """One path segment for a branch: `integration/s1` is one ref, not two."""
    return quote(_plain(ref), safe="")


def _link_next(answer):
    """GitHub's `Link: <...>; rel="next"` header, or None (`H8`)."""
    header = answer.header("Link") if hasattr(answer, "header") else None
    if not header:
        return None
    for part in str(header).split(","):
        if 'rel="next"' in part:
            start = part.find("<")
            end = part.find(">")
            if start >= 0 and end > start:
                return part[start + 1:end]
    return None


def _green(status):
    return str(status or "").lower() in GREEN


def _short_matches(full, short):
    """The platform's own rule for a shortened hash: a prefix, never equal text."""
    if not isinstance(full, str) or not isinstance(short, str):
        return False
    if len(short) >= 40:
        return full == short
    if not SHORT_SHA.match(short.lower()) or not full.lower().startswith(short.lower()):
        return False
    return len(short) >= 12


def _stated_pusher(row):
    """The pushing account an answer states, when it states one.

    The commit listings state an author and a committer, never the account that
    pushed the commit; a recording or a future platform that does state it puts
    it under `pusher` (or `pushed_by`), as a name or an account object. Anything
    else is the absence the pin records -- an author is not a pusher.
    """
    for name in ("pusher", "pushed_by"):
        found = row.get(name)
        if isinstance(found, str) and found.strip():
            return found.strip()
        if isinstance(found, dict):
            for key in ("login", "account_id", "nickname", "uuid"):
                value = found.get(key)
                if isinstance(value, str) and value.strip():
                    return value.strip()
    return None


def _same_head(stated, head):
    """Do the platform's stated sha and the head asked name one commit?

    Equal text, or the platform's shortened form of it (a prefix of 12 or more
    hex digits), in either direction.
    """
    if not stated or not head:
        return False
    return (stated == head or _short_matches(head, stated)
            or _short_matches(stated, head))


def _id_number(value):
    """An object's id as a number: the platform states one (`"9" > "10"` is not an order)."""
    if isinstance(value, bool) or value is None:
        return 0
    if isinstance(value, int):
        return value
    text = str(value)
    return int(text) if text.isdigit() else 0


def _instant(one, call, what, fields):
    """The one time this object states, as an instant, or a refusal by name.

    Two words for one instant compare as times, never as text: a `.500Z` stamp
    and a `Z` stamp in the same second are half a second apart, and text puts
    the later one first (`stamp` exists for exactly this). An object that
    states no time, or one that is not a time, leaves "which is latest" untold
    (finding 10).
    """
    for name in fields:
        value = one.get(name)
        if not value:
            continue
        at = stamp(value)
        if at is not None:
            return at
        _refuse(call, ifc.ADAPTER_UNKNOWN,
                "a %s states %r for %s and it is not a time, so which is "
                "latest cannot be told" % (what, value, name))
    _refuse(call, ifc.ADAPTER_UNKNOWN,
            "several %s objects stand here and one states no time, so which is "
            "latest cannot be told" % what)


def _latest(objects, *, call, what):
    """The one object of a listing, or the latest of several by its stated time.

    One object needs no time. Several: the latest by its stated time decides
    (as a time, then by its id as a number), and one that states none is
    "which is latest cannot be told" (ADAPTER_UNKNOWN), never a pick.
    """
    rows = [one for one in objects or () if isinstance(one, dict)]
    if not rows:
        return None
    if len(rows) == 1:
        return rows[0]
    ranked = []
    for one in rows:
        when = _instant(one, call, what,
                        ("started_at", "completed_at", "created_on",
                         "updated_on"))
        ranked.append(((when, _id_number(one.get("id") or one.get("key"))), one))
    return max(ranked, key=lambda pair: pair[0])[1]


def _both_paths(files):
    """Every path one diff entry names: the new name, and a rename's old one.

    GitHub states a rename as **one** entry (`status: renamed`, `filename` the new
    path, `previous_filename` the old); the plan's T3 rule is about *any* path the
    diff touches, so both are the diff (r23 (1)). The old path goes first: it is
    the one a rename can take away.
    """
    out = []
    for one in files or ():
        if not isinstance(one, dict):
            continue
        old = str(one.get("previous_filename") or "")
        new = str(one.get("filename") or "")
        for path in (old, new):
            if path and path not in out:
                out.append(path)
    return tuple(out)


def _list_digest(text):
    """The content digest a findings key carries for one list (r20 (7d)).

    One function both sides (`approval.findings_digest`): over the list's lines,
    **sorted**, so the same findings in another order are the same object (r23).
    """
    return approval.findings_digest(text)


def _key_digest(key):
    """The digest in a findings key, or None for a key written before it."""
    parts = approval.findings_parts(str(key or ""))
    return (parts[3] or None) if parts is not None else None


def _findings_match(text, key, digest):
    """Is this text the list **this** key names?

    A list's text carries its key line (a comment, or a status short enough for
    one), so the summary is the text before that line; a GitHub check states the
    summary alone, and its own key in the run's title. A text that carries
    **another** findings key is that list, never this one; a text written before
    the key lines existed falls back to the list's digest, and a key written
    before the digest names any of our lists (there is nothing narrower to ask).
    """
    body = str(text or "")
    tail = chr(10) + str(key)
    if _carries(body, key):
        summary = body[:-len(tail)] if body.endswith(tail) else body
        return digest is None or _list_digest(summary) == digest
    if "\n" + approval.KEY_PREFIX + ":findings:" in body:
        return False                       # it states another key: not this list
    if digest is None:
        return True                        # the oldest key: any list of ours
    return _list_digest(body) == digest


def _states_a_findings_key(one):
    """Does this check run's own title name a findings list?"""
    title = str(((one.get("output") or {}).get("title")) or "")
    return "\n" + approval.KEY_PREFIX + ":findings:" in title


def _title_key(one):
    return str(((one.get("output") or {}).get("title")) or "")


def _carries(text, key):
    """Does this text carry the key as a whole token, never as a prefix?

    `...:1` is a prefix of `...:10`, so a substring test would let the tenth
    act's object answer for the first.
    """
    return re.search(re.escape(str(key)) + r"(?![0-9])", str(text or "")) is not None


class RestHost:
    """What both hosts share: one call path, one reading of its answers."""

    FAMILY = ""
    API = ""
    #: The host a bearer may go to; a subclass states its own.
    HOSTS = ()

    def __init__(self, transport, repo, *, credential=None, principal="",
                 base_url=None, owner=""):
        if transport is None:
            raise TransportRefused("a host needs a transport")
        self.transport = transport
        self.repo = _text(repo, "init", "repo")
        self.principal = principal or ""
        #: The owner the project names: the only account that may bypass a rule.
        self.owner = owner or ""
        self._credential = credential
        self.base_url = (base_url or self.API).rstrip("/")
        self._approved_head = {}
        self._accounts = {}
        self._me = ""

    # -- one call ---------------------------------------------------------
    def _auth(self):
        if self._credential is None:
            return {}
        token = self._credential()
        if not token:
            _refuse("call", ifc.ADAPTER_REFUSED, "no credential for this call")
        return {"Authorization": "Bearer %s" % token}

    def _sendable(self, url):
        """A bearer goes only to this API's own scheme and host (`H7`)."""
        parts = urlsplit(url)
        own = urlsplit(self.API)
        return (parts.scheme == own.scheme and parts.netloc == own.netloc
                and parts.username is None)

    def call(self, method, path, body=None, accept="application/json",
             call="call"):
        if path.startswith("http"):
            url = path
        elif path.startswith("/2.0/"):
            url = self.API + path          # Bitbucket's own root, for a paged next
        else:
            url = self.base_url + path
        if not self._sendable(url):
            raise TransportRefused(
                "%r is not this API's own address: no bearer is sent to it"
                % (url,))
        headers = [("Accept", accept), ("Content-Type", "application/json")]
        headers.extend(self._auth().items())
        payload = None if body is None else json.dumps(body).encode("utf-8")
        answer = self.transport(method, url, tuple(headers), payload)
        if answer is None:
            _refuse(call, ifc.ADAPTER_UNKNOWN, "the transport answered nothing")
        status = int(getattr(answer, "status", 0))
        if status == 429:
            raise RateLimited(url, answer.header("Retry-After")
                              if hasattr(answer, "header") else None)
        if status in (401, 403):
            _refuse(call, ifc.ADAPTER_REFUSED,
                    "%s refused the call with %d" % (self.FAMILY, status))
        if status == 404:
            raise NotThere(call, "%s has no %s" % (self.FAMILY, url))
        if status == 409:
            _refuse(call, ifc.HEAD_MOVED, "%s states a conflict" % self.FAMILY)
        if status == 422:
            _refuse(call, ifc.REQUEST_INVALID,
                    "%s refused the request as invalid" % self.FAMILY)
        if status == 405:
            # The platform's own refusal of a call it understood: a merge with
            # an unmet branch rule (GitHub names the required check), a ref it
            # will not move. Its message is the reason, never the bare code.
            _refuse(call, ifc.CHECK_REFUSED, "%s refused the call: %s"
                    % (self.FAMILY, _answer_message(answer)))
        if status < 200 or status >= 300:
            _refuse(call, ifc.ADAPTER_UNKNOWN,
                    "%s answered %d" % (self.FAMILY, status))
        return answer

    def json(self, method, path, body=None, call="call"):
        answer = self.call(method, path, body, call=call)
        raw = getattr(answer, "body", b"") or b""
        if not raw:
            return {}
        try:
            return json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            _refuse(call, ifc.ADAPTER_UNKNOWN,
                    "%s answered something that is not JSON" % self.FAMILY)

    def pages(self, url, call="call", key="values"):
        """Every page to its end; a page left unread is `not all shown` (`H8`).

        GitHub states the next page in the `Link` **header** for a wrapped
        listing (`check_runs`, `workflow_runs`, `jobs`) exactly as it does for a
        bare list, and states the whole listing's `total_count` beside one page
        of it. A header not followed drops every page after the first -- an
        earlier red run, a withdrawal, an existing findings list (finding 1) --
        and a count larger than what was read is the same fault seen from the
        answer, so both are `not all shown`, never a short list taken as whole.
        """
        out = []
        seen = 0
        stated = 0
        while url:
            seen += 1
            if seen > MAX_PAGES:
                raise NotAllShown(call, "the listing did not end in %d pages"
                                  % MAX_PAGES)
            answer = self.call("GET", url, call=call)
            raw = getattr(answer, "body", b"") or b""
            try:
                body = json.loads(raw.decode("utf-8")) if raw else {}
            except (UnicodeDecodeError, ValueError):
                _refuse(call, ifc.ADAPTER_UNKNOWN,
                        "%s answered something that is not JSON" % self.FAMILY)
            if isinstance(body, list):
                out.extend(body)
                url = self._next_page(answer, None, call)
                continue
            if not isinstance(body, dict) or key not in body:
                raise NotAllShown(call, "a page carries no %r" % key)
            out.extend(body.get(key) or [])
            total = body.get("total_count")
            if isinstance(total, int) and not isinstance(total, bool):
                stated = max(stated, total)
            url = self._next_page(answer, body.get("next"), call)
        if stated > len(out):
            raise NotAllShown(call, "the listing states %d and %d were read"
                              % (stated, len(out)))
        return out

    def _next_page(self, answer, named, call):
        """The next page a page names: the header first, then the body.

        Only this API's own address is followed, so a page cannot send the
        bearer anywhere else (`H7`); an unreadable one is `not all shown`.
        """
        url = _link_next(answer) or (str(named) if named else "")
        if not url:
            return ""
        absolute = url if url.startswith("http") else self.API + url
        try:
            if not self._sendable(absolute):
                raise TransportRefused("next names another host: %r" % url)
        except ValueError:
            raise NotAllShown(call, "a page names an unreadable next")
        return absolute

    # -- the tree question -------------------------------------------------
    def same_tree(self, left, right):
        """Do these two commits carry the same tree? `None` when not shown."""
        raise NotImplementedRefusal("same_tree")

    # -- what a caller needs beside the interface --------------------------
    #: The longest **body** this host carries in one text object; the bar fits a
    #: list to it before writing, so nothing is cut silently (r18). 0 = no limit
    #: stated (a stand-in), and then the caller leaves the text as it is.
    @property
    def text_limit(self):
        return 0

    def first_commit_with_path(self, ref, path):
        """The oldest commit reachable from `ref` whose tree touched `path`.

        R24: the pin reads the first commit that holds the manifest from the
        host. The platforms answer a path's history newest first; its last row
        is the commit that introduced the path. No such commit is a stated
        absence (`NotThere`), never a guessed commit.
        """
        _text(ref, "first_commit_with_path", "ref")
        _text(path, "first_commit_with_path", "path")
        raise NotImplementedRefusal("first_commit_with_path")

    def _first_of(self, rows, ref, path):
        """The last row of a newest-first history, as `FirstCommit`."""
        rows = [one for one in rows if isinstance(one, dict)]
        if not rows:
            raise NotThere("first_commit_with_path",
                           "%r holds no commit with %s" % (ref, path))
        row = rows[-1]
        sha = str(row.get("sha") or row.get("hash") or "")
        if re.fullmatch(r"[0-9a-f]{40}", sha) is None:
            _refuse("first_commit_with_path", ifc.ADAPTER_UNKNOWN,
                    "the host states no full commit for %r" % (ref,))
        return FirstCommit(sha, _stated_pusher(row))

    def changed_paths(self, base, head):
        raise NotImplementedRefusal("changed_paths")

    def commit_message(self, sha):
        raise NotImplementedRefusal("commit_message")

    def pr_text(self, number):
        raise NotImplementedRefusal("pr_text")

    def approvals_at(self, number, head):
        """(account, head) per approval, the head `None` when the host omits it."""
        raise NotImplementedRefusal("approvals_at")

    def check_authors(self, sha):
        """Who posted each check or commit status on this commit, by name.

        The value is the platform's own stable id for the poster (`gh-app:<slug>`
        for a GitHub App, `gh:<login>` for a user's commit status, the
        Bitbucket account for a build status), and `""` when the platform states
        no poster — the bar refuses a check carrying the governor's name with no
        stated author rather than trusting it.
        """
        raise NotImplementedRefusal("check_authors")

    # -- the shape helpers -------------------------------------------------
    def _run_view(self, run_id, sha, status, jobs=(), started_at=None):
        if started_at is not None:
            started_at = str(started_at)
        return ifc.RunView(run_id=str(run_id), sha=str(sha or ""),
                           status=str(status or ""),
                           jobs=tuple(str(one) for one in (jobs or ())),
                           started_at=started_at)

    def _approved(self, number, key, call):
        """The head an approval was given at: **the key's own head** first.

        The key names the head the act was given at, so it decides; a process
        that has since approved a newer head must not move this act onto it
        (finding 3 -- a withdrawal for an older head landed on the newer one and
        left the older head approved). Without a key of ours, the head held for
        this PR answers; without that, a look-up by the key. A revoke that
        cannot name a head is refused rather than landed on whatever is there
        now.
        """
        bar = approval.parse_key(key)
        if bar is not None:
            return bar.head
        held = self._approved_head.get(int(number))
        if held:
            return held
        try:
            found = self.lookup_by_key(key)
        except ifc.InterfaceRefused:
            found = None
        remote = getattr(found, "remote_id", None) or ""
        if found is not None and str(remote).startswith("sha:"):
            return str(remote)[4:]
        _refuse(call, ifc.ADAPTER_UNKNOWN,
                "no approved head is held for PR %s and the key %r names none: "
                "a revoke would land on whatever is there now"
                % (number, key))

    def _delivery(self, state, key=None, remote_id=None, read_back=None,
                  mismatch=None):
        return ifc.Delivery(state, key, None if remote_id is None else str(remote_id),
                            read_back, mismatch)


# ---------------------------------------------------------------------------
# GitHub: the harness repo's host. Its verdict is a check pinned to the
# governor's App, and its protection may be classic or a ruleset.
# ---------------------------------------------------------------------------
class GitHubHost(RestHost):
    FAMILY = "GitHub"
    API = "https://api.github.com"
    HOSTS = ("api.github.com",)
    #: A check run's summary takes 65535 characters; the bar fits a list to
    #: 65000 and this host refuses a longer one rather than cutting it (r18).
    SUMMARY_MAX = 65535
    #: The compare answer's own cap, and the pull request's files list's (finding
    #: 16, r21): the first is "there may be more", the second is the proof.
    FILES_FILE_CAP = 3000
    #: GitHub's compare answer stops at this many files and states no count.
    COMPARE_FILE_CAP = 300
    TEXT_LIMIT = 65000

    @property
    def text_limit(self):
        return self.TEXT_LIMIT
    #: What a classic protection answer maps to.
    SCALARS = {"no_direct_push": "enforce_admins"}

    # -- the suite's fixture seed ------------------------------------------
    def contract_seed(self):
        """What the recorded platform behind this host answers, as the suite asks.

        The seed belongs to the fixture, not the host: it is carried on the
        transport (a callable or a dict) and passed through unchanged, so a
        conformance run declares exactly what its transport states and nothing
        the host pretends to know.
        """
        seed = getattr(self.transport, "contract_seed", None)
        if callable(seed):
            return dict(seed() or {})
        return dict(seed or {})

    def _path(self, tail):
        return "/repos/%s%s" % (self.repo, tail)

    def read_head(self, ref):
        ref = _text(ref, "read_head", "ref")
        body = self.json("GET", self._path("/git/ref/heads/%s" % _branch(ref)),
                         call="read_head")
        return (body.get("object") or {}).get("sha") or _refuse(
            "read_head", ifc.ADAPTER_UNKNOWN, "the ref names no commit")

    def tree_of(self, rev):
        rev = _text(rev, "tree_of", "rev")
        body = self.json("GET", self._path("/git/commits/%s" % quote(rev)),
                         call="tree_of")
        return (body.get("tree") or {}).get("sha") or _refuse(
            "tree_of", ifc.ADAPTER_UNKNOWN, "the commit names no tree")

    def same_tree(self, left, right):
        """The platform's own tree SHA of each commit, compared."""
        left = _text(left, "same_tree", "left")
        right = _text(right, "same_tree", "right")
        try:
            one = self.tree_of(left)
            other = self.tree_of(right)
        except ifc.InterfaceRefused as exc:
            if exc.code == ifc.NOT_IMPLEMENTED:
                raise
            return SameTree(None, "the host did not state a tree (%s)"
                            % exc.code)
        return SameTree(one == other, "" if one == other else "trees differ")

    def read_blob(self, rev, path):
        rev = _text(rev, "read_blob", "rev")
        path = _text(path, "read_blob", "path")
        answer = self.call("GET", self._path("/contents/%s?ref=%s"
                                             % (quote(path), quote(_plain(rev)))),
                           accept="application/vnd.github.raw",
                           call="read_blob")
        return getattr(answer, "body", b"") or b""

    def first_commit_with_path(self, ref, path):
        """The path's history on `ref`, every page, oldest last (R24)."""
        ref = _text(ref, "first_commit_with_path", "ref")
        path = _text(path, "first_commit_with_path", "path")
        rows = self.pages(self._path("/commits?sha=%s&path=%s&per_page=100"
                                     % (quote(_plain(ref)), quote(path))),
                          call="first_commit_with_path")
        return self._first_of(rows, ref, path)

    def compare(self, base_ref, head_ref):
        base_ref = _text(base_ref, "compare", "base_ref")
        head_ref = _text(head_ref, "compare", "head_ref")
        body = self.json("GET", self._path("/compare/%s...%s"
                                           % (quote(base_ref), quote(head_ref))),
                         call="compare")
        ahead, behind = body.get("ahead_by"), body.get("behind_by")
        for name, value in (("ahead_by", ahead), ("behind_by", behind)):
            if isinstance(value, bool) or not isinstance(value, int):
                _refuse("compare", ifc.ADAPTER_UNKNOWN,
                        "the answer states no %s" % name)
        return ifc.Compare(base_ref, head_ref, up_to_date=behind == 0,
                           ahead=ahead, behind=behind)

    def changed_paths(self, base, head, number=None):
        """The changed files; a compare answer at the cap asks the request itself.

        GitHub's compare answer lists at most 300 files and states no count, so an
        answer of exactly 300 is "there may be more", never the whole diff
        (finding 16). A caller that knows the pull request's number (`decision`'s
        diff, from the hook) hands it in: the request's own files list proves the
        count, paged to GitHub's own 3,000 (r21). Without a number, and past
        3,000, the cap is a refusal by name -- the limit that remains.
        """
        base = _text(base, "changed_paths", "base")
        head = _text(head, "changed_paths", "head")
        body = self.json("GET", self._path("/compare/%s...%s?per_page=300"
                                           % (quote(base), quote(head))),
                         call="changed_paths")
        files = body.get("files")
        if files is None:
            raise NotAllShown("changed_paths",
                              "the compare answer carries no file list")
        if len(files) >= self.COMPARE_FILE_CAP:
            if number is None:
                raise NotAllShown("changed_paths",
                                  "the answer stops at %d files and states no "
                                  "count: it is not the whole diff -- a caller "
                                  "that knows the request's number reads its file "
                                  "list instead" % self.COMPARE_FILE_CAP)
            return self.pr_files(int(number), head=head, base=base)
        return _both_paths(files)

    def pr_files(self, number, head=None, base=None):
        """Every file the pull request changes, paged to GitHub's 3,000 cap.

        The request's list is the head it stands on **now**: the head and base
        asked for are read again after it, and a request that has moved is
        refused by name (r23 (2)) -- another commit's diff under this one's name
        is the fault that named it.
        """
        if isinstance(number, bool) or not isinstance(number, int) or number <= 0:
            _refuse("changed_paths", ifc.ARGUMENT_MISSING, "number")
        listed = self.pages(self._path("/pulls/%d/files?per_page=100"
                                       % int(number)),
                            call="changed_paths")
        state = self.pr_state(int(number))
        if head and not _same_head(state.head_sha, head):
            _refuse("changed_paths", ifc.HEAD_MOVED,
                    "the request stands on %s now, not on %s: its file list is "
                    "another commit's diff" % (state.head_sha[:12], head[:12]))
        if base and state.base_sha and not _same_head(state.base_sha, base):
            _refuse("changed_paths", ifc.BASE_MOVED,
                    "the request's base is %s now, not %s: its file list is "
                    "another diff" % (state.base_sha[:12], base[:12]))
        if len(listed) >= self.FILES_FILE_CAP:
            raise NotAllShown(
                "changed_paths",
                "the request's file list stops at %d files: which files are "
                "beyond it cannot be read here" % self.FILES_FILE_CAP)
        return _both_paths(listed)

    def commit_message(self, sha):
        sha = _text(sha, "commit_message", "sha")
        body = self.json("GET", self._path("/git/commits/%s" % quote(sha)),
                         call="commit_message")
        return str((body.get("commit") or {}).get("message") or "")

    def pr_text(self, number):
        body = self.json("GET", self._path("/pulls/%d" % int(number)),
                         call="pr_text")
        return (str(body.get("title") or ""), str(body.get("body") or ""))

    def create_branch(self, name, rev, intent_key):
        name = _text(name, "create_branch", "name")
        rev = _text(rev, "create_branch", "rev")
        if not intent_key:
            _refuse("create_branch", ifc.INTENT_KEY_REQUIRED)
        try:
            self.read_head(name)
        except NotThere:
            pass
        else:
            _refuse("create_branch", ifc.BRANCH_EXISTS,
                    "%r is already a branch" % (name,))
        body = self.json("POST", self._path("/git/refs"),
                         {"ref": "refs/heads/%s" % name, "sha": rev},
                         call="create_branch")
        return ifc.RefWrite(name, (body.get("object") or {}).get("sha") or rev,
                            True, intent_key)

    def update_branch(self, name, rev, expected_sha, intent_key):
        name = _text(name, "update_branch", "name")
        rev = _text(rev, "update_branch", "rev")
        if not intent_key:
            _refuse("update_branch", ifc.INTENT_KEY_REQUIRED)
        try:
            now = self.read_head(name)
        except NotThere:
            _refuse("update_branch", ifc.BRANCH_MISSING,
                    "%r is not a branch" % (name,))
        if expected_sha and now != expected_sha:
            _refuse("update_branch", ifc.HEAD_MOVED,
                    "%s is at %s, not %s" % (name, now[:12], expected_sha[:12]))
        body = self.json("PATCH", self._path("/git/refs/heads/%s" % _branch(name)),
                         {"sha": rev, "force": False}, call="update_branch")
        return ifc.RefWrite(name, (body.get("object") or {}).get("sha") or rev,
                            False, intent_key)

    def open_pr(self, head_ref, base_ref, title, body, intent_key):
        if not intent_key:
            _refuse("open_pr", ifc.INTENT_KEY_REQUIRED)
        body = _keyed(body, intent_key)
        answer = self.json("POST", self._path("/pulls"),
                           {"head": _text(head_ref, "open_pr", "head_ref"),
                            "base": _text(base_ref, "open_pr", "base_ref"),
                            "title": title or "", "body": body or ""},
                           call="open_pr")
        return int(answer.get("number") or 0)

    @staticmethod
    def _account(user):
        user = user if isinstance(user, dict) else {}
        number = user.get("id")
        login = str(user.get("login") or "")
        if number is None:
            return Account(login, login) if login else Account("", "")
        return Account("gh:%s" % number, login)

    def approvals_at(self, number, head):
        """The latest review per account, on this head, **and our own check**.

        GitHub's approval is the App's check, not a review (`approve` posts
        `governor-bar` at the head). So the read-back reads the surface that was
        written: the latest run of that name at this head, posted by our App and
        green, is the governor's own approval — as its own account id
        (`gh-app:<slug>`), so people's reviews stay people's and the governor's
        vote is never counted twice or as a person.
        """
        reviews = self.pages(self._path("/pulls/%d/reviews?per_page=100"
                                        % int(number)), call="approvals_at")
        latest = {}
        for one in reviews:
            if not isinstance(one, dict):
                continue
            account = self._account(one.get("user"))
            if not account.id:
                continue
            at = str(one.get("submitted_at") or "")
            key = (account.id, stamp(at) or datetime.min.replace(tzinfo=timezone.utc))
            latest.setdefault(account.id, (key, one, account))
            if key > latest[account.id][0]:
                latest[account.id] = (key, one, account)
        out = []
        for account_id, (_key, one, account) in latest.items():
            if str(one.get("state") or "").upper() != "APPROVED":
                continue
            commit = str(one.get("commit_id") or "")
            if commit and not _same_head(head, commit):
                continue                     # an approval of another head
            out.append((account, head if commit else None))
        ours = self._our_check_at(head)
        if ours is not None:
            out.append(ours)
        return tuple(out)

    def _our_check_at(self, head):
        """The governor's own approval at this head, or None.

        The latest `governor-bar` run at the head decides: a green one of **our**
        App is the approval, a `failure` (a revoke) ends it, another App's run is
        not ours. A read that fails, and a run whose moment the platform does not
        state (so "the latest" cannot be told), raise `ADAPTER_UNKNOWN`: unread is
        not "no approval", and the writer must not post again on a guess.
        """
        mine = str(self.principal or "").strip()
        if not mine or not head:
            return None
        try:
            runs = self.pages(self._path("/commits/%s/check-runs?check_name=%s"
                                         "&per_page=100"
                                         % (quote(head), quote(CHECK_NAME))),
                             call="approvals_at", key="check_runs")
        except ifc.InterfaceRefused:
            raise
        except Exception as exc:                   # noqa: BLE001 - unread
            _refuse("approvals_at", ifc.ADAPTER_UNKNOWN,
                    "the checks at %s were not read (%s)"
                    % (head[:12], type(exc).__name__))
        latest = None
        for one in runs:
            if not isinstance(one, dict) or str(one.get("name") or "") != CHECK_NAME:
                continue
            slug = str(((one.get("app") or {}).get("slug")) or "")
            if slug != mine:
                continue
            at = stamp(one.get("started_at") or one.get("completed_at") or "")
            if at is None:
                _refuse("approvals_at", ifc.ADAPTER_UNKNOWN,
                        "a %s run at %s states no time I can read, so which is "
                        "latest cannot be told" % (CHECK_NAME, head[:12]))
            rank = (at, _id_number(one.get("id")))
            if latest is None or rank > latest[0]:
                latest = (rank, one)
        if latest is None:
            return None
        if str(latest[1].get("conclusion") or "") not in GREEN:
            return None
        return (Account("gh-app:%s" % mine, mine), head)

    def check_authors(self, sha):
        """GitHub's check runs by app slug, and its commit statuses by creator.

        The value is the platform's own stable id for the poster (`gh-app:<slug>`
        for a GitHub App, `gh:<login>` for a user's commit status, the
        Bitbucket account for a build status), and `""` when the platform states
        no poster — the bar refuses a check carrying the governor's name with no
        stated author rather than trusting it.

        The platform lists a commit's statuses **newest first**, so the first
        status of a name is the latest one and a later (older) one never
        overwrites it. A check run of an App is never covered by a status of the
        same name: the required check is the App's run, and another account's
        status of that name must not be able to speak for it (finding 14).
        """
        sha = _text(sha, "check_authors", "sha")
        out = {}
        runs = self.pages(self._path("/commits/%s/check-runs?per_page=100"
                                     % quote(sha)), call="check_authors",
                          key="check_runs")
        for one in runs:
            if not isinstance(one, dict) or not one.get("name"):
                continue
            app = one.get("app") or {}
            slug = str(app.get("slug") or "")
            out[str(one["name"])] = "gh-app:%s" % slug if slug else ""
        statuses = self.pages(self._path("/commits/%s/statuses?per_page=100"
                                         % quote(sha)), call="check_authors")
        for one in statuses:
            if not isinstance(one, dict):
                continue
            name = str(one.get("context") or one.get("name") or "")
            if not name or name in out:
                continue           # an App's run stands, or a newer status does
            account = self._account(one.get("creator"))
            out[name] = account.id or ""
        return out

    def pr_state(self, number):
        if not isinstance(number, int) or number <= 0:
            _refuse("pr_state", ifc.ARGUMENT_MISSING, "number")
        body = self.json("GET", self._path("/pulls/%d" % number),
                         call="pr_state")
        head = ((body.get("head") or {}).get("sha")) or ""
        approved = [one.id for one, _head in self.approvals_at(number, head)]
        mergeable = body.get("mergeable")
        # GitHub fills `merge_commit_sha` for an **open** pull request too (the
        # test merge): only the platform's own state says merged, and only then
        # is there a merge commit this host states.
        merged = (body.get("merged") is True or bool(body.get("merged_at"))
                  or str(body.get("state") or "").lower() == "merged")
        return ifc.PrView(
            repo=self.repo, number=number,
            head_ref=((body.get("head") or {}).get("ref")) or "",
            head_sha=head,
            base_ref=((body.get("base") or {}).get("ref")) or "",
            base_sha=((body.get("base") or {}).get("sha")) or "",
            author_id=self._account(body.get("user")).id,
            state="merged" if merged else str(body.get("state") or ""),
            mergeable=None if mergeable is None else bool(mergeable),
            merge_sha=body.get("merge_commit_sha") if merged else None,
            approvals=tuple(approved),
            checks=())

    def merge(self, number, expected_head, expected_base, message, intent_key):
        """Every argument is checked before the platform is asked anything."""
        if not intent_key:
            _refuse("merge", ifc.INTENT_KEY_REQUIRED)
        _text(expected_head, "merge", "expected_head")
        _text(expected_base, "merge", "expected_base")
        if isinstance(number, bool) or not isinstance(number, int) or number <= 0:
            _refuse("merge", ifc.ARGUMENT_MISSING, "number")
        body = self.json("GET", self._path("/pulls/%d" % int(number)),
                         call="merge")
        base_sha = ((body.get("base") or {}).get("sha")) or ""
        head_sha = ((body.get("head") or {}).get("sha")) or ""
        if expected_base and base_sha != expected_base:
            _refuse("merge", ifc.BASE_MOVED,
                    "the base is %s, not %s" % (base_sha[:12], expected_base[:12]))
        if expected_head and head_sha != expected_head:
            _refuse("merge", ifc.HEAD_MOVED,
                    "the head is %s, not %s" % (head_sha[:12], expected_head[:12]))
        answer = self.json("PUT", self._path("/pulls/%d/merge" % int(number)),
                           {"sha": expected_head, "commit_message": message or ""},
                           call="merge")
        if not answer.get("merged"):
            _refuse("merge", ifc.CHECK_REFUSED,
                    "the host did not merge: %s" % (answer.get("message") or ""))
        return str(answer.get("sha") or expected_head)

    def post_check(self, sha, name, state, summary, intent_key):
        if not intent_key:
            _refuse("post_check", ifc.INTENT_KEY_REQUIRED)
        _text(sha, "post_check", "sha")
        if state not in CHECK_STATES:
            _refuse("post_check", ifc.CHECK_REFUSED, "state %r" % (state,))
        text = str(summary or "")
        if len(text) > self.SUMMARY_MAX:
            # Nothing is cut silently (r18): the caller fits its text with
            # `approval.fit` before it is hashed, and a longer one is refused
            # here by name rather than shortened behind its back.
            _refuse("post_check", ifc.REQUEST_INVALID,
                    "the summary is %d characters and a check run takes %d: it "
                    "is fitted before it is sent, never cut here"
                    % (len(text), self.SUMMARY_MAX))
        # A findings list's summary is the list itself; its key travels in the
        # run's own title, so the platform states which list this object is (the
        # newest of ours is decided by that, and two objects for one key remain
        # doubt). An approval's key is already in its summary, and its title is
        # the check's name, as before.
        title = (name if (name or CHECK_NAME) != approval.FINDINGS_CHECK
                 else _keyed(name, intent_key))
        answer = self.json("POST", self._path("/check-runs"),
                           {"name": name, "head_sha": _text(sha, "post_check", "sha"),
                            "status": "completed", "conclusion": state,
                            "output": {"title": title, "summary": text}},
                           call="post_check")
        return self._delivery("posted", intent_key, answer.get("id"), name)

    def approve(self, number, expected_head, intent_key):
        """The verdict is the App's check, at the head it was evaluated on."""
        if not intent_key:
            _refuse("approve", ifc.INTENT_KEY_REQUIRED)
        if isinstance(number, bool) or not isinstance(number, int) or number <= 0:
            _refuse("approve", ifc.ARGUMENT_MISSING, "number")
        head = _text(expected_head, "approve", "expected_head")
        state = self.pr_state(int(number))
        if not _same_head(state.head_sha, head):
            _refuse("approve", ifc.HEAD_MOVED,
                    "the head is %s, not %s" % (state.head_sha[:12], head[:12]))
        delivery = self.post_check(head, CHECK_NAME, "success",
                                   "the bar approved %s" % intent_key,
                                   intent_key)
        self._approved_head[int(number)] = head
        return delivery

    def revoke_approval(self, number, intent_key):
        """A blocking conclusion, on the sha that was approved (`H3`)."""
        if not intent_key:
            _refuse("revoke_approval", ifc.INTENT_KEY_REQUIRED)
        if isinstance(number, bool) or not isinstance(number, int) or number <= 0:
            _refuse("revoke_approval", ifc.ARGUMENT_MISSING, "number")
        head = self._approved(number, intent_key, "revoke_approval")
        return self.post_check(head, CHECK_NAME, BLOCKING,
                               "the bar withdrew its verdict %s"
                               % (intent_key or ""), intent_key)

    def lookup_by_key(self, intent_key):
        key = _text(intent_key, "lookup_by_key", "intent_key")
        pushed = self._branch_found(key)
        if pushed is not None:
            return pushed
        findings = approval.findings_parts(key)
        if findings is not None:
            return self._findings_found(key, findings[0], findings[1])
        bar = approval.parse_key(key)
        if bar is not None:
            return self._approval_found(key, bar)
        body = self.json("GET", "/search/issues?q=repo:%s+%s"
                         % (self.repo, quote('"%s"' % key)),
                         call="lookup_by_key")
        items = body.get("items") or ()
        carrying = [one for one in items
                    if key in "%s\n%s" % (one.get("title") or "",
                                          one.get("body") or "")]
        if len(carrying) > 1:
            _refuse("lookup_by_key", ifc.DUPLICATE_EVENT,
                    "%d pull requests carry %s: an adoption needs exactly one"
                    % (len(carrying), key))
        if carrying:
            one = carrying[0]
            return ifc.Found(key=key, remote_id=str(one.get("number")),
                             kind=("pr" if one.get("pull_request") else "issue"))
        _refuse("lookup_by_key", ifc.KEY_LOOKUP_MISSING,
                "%r: no hit carries the key" % key)

    def _branch_found(self, key):
        """The branch a `bvh:push:` key names, its head as the identity."""
        import remote_writes
        if not key.startswith(remote_writes.PUSH_KEY):
            return None
        branch = key[len(remote_writes.PUSH_KEY):]
        try:
            head = self.read_head(branch)
        except NotThere:
            _refuse("lookup_by_key", ifc.KEY_LOOKUP_MISSING,
                    "%r: no branch carries the key" % key)
        return ifc.Found(
            key=key, remote_id=branch, kind="branch",
            body_hash=hashlib.sha256(head.encode("utf-8")).hexdigest())

    def principal_account(self):
        """The account our writes go as: the caller the platform names."""
        body = self.json("GET", "/user", call="principal_account")
        account = self._account(body)
        if not account.id:
            _refuse("principal_account", ifc.ADAPTER_UNKNOWN,
                    "the platform states no account for the caller")
        return account.id

    def identity(self, call="lookup_by_key"):
        """The account this host writes as (AK-1b): the stated principal, else the
        platform's own `/user` answer -- the same shape `BitbucketHost` answers,
        so a pull request's channel can be judged on either host."""
        if self.principal:
            return self.principal
        return self.principal_account()

    def comment_edited(self, number, comment_id):
        """Did the platform's own stamps show this comment edited (AK-3)?

        GitHub states `created_at` and `updated_at` on the comment itself; they
        differ exactly when the owner edited its text after writing it. A
        comment the listing does not hold is refused by name, and a read that
        fails is a named refusal -- never "not edited".
        """
        if isinstance(number, bool) or not isinstance(number, int) \
                or number <= 0:
            _refuse("comment_edited", ifc.ARGUMENT_MISSING, "number")
        listed = self.pages(self._path("/issues/%d/comments?per_page=100"
                                       % int(number)), call="comment_edited")
        for one in listed:
            if not isinstance(one, dict) \
                    or str(one.get("id")) != str(comment_id):
                continue
            made = str(one.get("created_at") or "")
            changed = str(one.get("updated_at") or "")
            return bool(made and changed and changed != made)
        _refuse("comment_edited", ifc.KEY_LOOKUP_MISSING,
                "%r: no comment of this pull request carries that id"
                % (comment_id,))

    def _approval_found(self, key, bar):
        """Our verdict at this head, as the platform itself states it (r16).

        GitHub's approval is the App's check, not a review: `approve` posts
        `governor-bar` as `success` at the head and a withdrawal posts the same
        name as `failure`. Who approved must be **proven**: the host states the
        App it writes as (`principal`), and only a run whose `app.slug` is that
        name is ours. No principal is `ADAPTER_UNKNOWN` (a green check of any
        App is not evidence), and a run that states no slug is not ours at all.

        The run must stand on this head (`head_sha`) and carry this key in its
        summary; its conclusion states the fact -- a green run is the approval,
        the blocking one is the withdrawal -- and the content hash is the hash of
        `approval.fact(number, head, state)` rebuilt from **this** read. Nothing
        is copied from the intent, and a conclusion that is neither green nor
        blocking is not a verdict to read.
        """
        import remote_writes
        mine = str(self.principal or "").strip()
        if not mine:
            _refuse("lookup_by_key", ifc.ADAPTER_UNKNOWN,
                    "%r: the host states no App identity, so who approved "
                    "cannot be told" % key)
        runs = self.pages(self._path("/commits/%s/check-runs?check_name=%s"
                                     "&per_page=100"
                                     % (quote(bar.head), quote(CHECK_NAME))),
                          call="lookup_by_key", key="check_runs")
        latest = None
        for one in runs:
            if not isinstance(one, dict) or str(one.get("name") or "") != CHECK_NAME:
                continue
            if not _same_head(str(one.get("head_sha") or ""), bar.head):
                continue                    # a run that stands on another commit
            summary = ((one.get("output") or {}).get("summary")) or ""
            if not _carries(summary, key):
                continue
            slug = str(((one.get("app") or {}).get("slug")) or "")
            if slug != mine:
                continue
            when = str(one.get("started_at") or one.get("completed_at") or "")
            at = stamp(when)
            if at is None:
                _refuse("lookup_by_key", ifc.ADAPTER_UNKNOWN,
                        "a %s run at %s states no time I can read, so which is "
                        "latest cannot be told" % (CHECK_NAME, bar.head[:12]))
            rank = (at, _id_number(one.get("id")))
            if latest is None or rank > latest[0]:
                latest = (rank, one)
        if latest is None:
            _refuse("lookup_by_key", ifc.KEY_LOOKUP_MISSING,
                    "%r: no verdict of ours under that key stands at that head"
                    % key)
        conclusion = str(latest[1].get("conclusion") or "").strip()
        status = str(latest[1].get("status") or "").strip().lower()
        if not conclusion or status in ("queued", "in_progress", "waiting",
                                        "pending", "requested"):
            # A run of ours that has not concluded is an object whose answer is
            # **not ready**: "not yet", never "no such object" -- read as absent,
            # the settle would end NOT_FOUND ("may be written again") for a check
            # that is already there (r17).
            _refuse("lookup_by_key", ifc.ADAPTER_UNKNOWN,
                    "%r: the run of ours at this head has not concluded yet "
                    "(%s): not yet a verdict" % (key, status or "no conclusion"))
        if conclusion in GREEN:
            stated = approval.APPROVED
        elif conclusion == BLOCKING:
            stated = approval.WITHDRAWN
        else:
            _refuse("lookup_by_key", ifc.KEY_LOOKUP_MISSING,
                    "%r: the verdict at this head is %r, neither an approval "
                    "nor its withdrawal" % (key, conclusion))
        if stated != bar.state:
            _refuse("lookup_by_key", ifc.KEY_LOOKUP_MISSING,
                    "%r: the platform states %s at this head, not %s"
                    % (key, stated, bar.state))
        return ifc.Found(
            key=key, remote_id=str(latest[1].get("id")), kind="approval",
            body_hash=remote_writes.body_hash(
                approval.fact(bar.number, bar.head, stated)))

    def _findings_found(self, key, number, head):
        """The findings check the bar posted at this head, its key line hashed.

        `post_findings` writes the list as the `governor-bar-findings` check's
        summary on this host (`approval.FINDINGS_CHECK`), and its intent's content
        is that text with its key line (`remote_writes.body_with_key`): the object
        answers the same hash, rebuilt from the summary this read states (r17).

        Only the **newest** list of ours at the head counts (S-5): the bar posts
        one list after another, and an older run is superseded by the one that
        came after it -- a list that returns to an earlier text is a new run and
        stands, and the old run that shares its text is not the answer. Several
        runs that state no time are "which is latest cannot be told", never a
        pick.
        """
        import remote_writes
        mine = str(self.principal or "").strip()
        if not mine:
            _refuse("lookup_by_key", ifc.ADAPTER_UNKNOWN,
                    "%r: the host states no App identity, so whose list this is "
                    "cannot be told" % key)
        runs = self.pages(self._path("/commits/%s/check-runs?check_name=%s"
                                     "&per_page=100"
                                     % (quote(head),
                                        quote(approval.FINDINGS_CHECK))),
                          call="lookup_by_key", key="check_runs")
        found = []
        for one in runs:
            if not isinstance(one, dict) \
                    or str(one.get("name") or "") != approval.FINDINGS_CHECK:
                continue
            if not _same_head(str(one.get("head_sha") or ""), head):
                continue
            if str(((one.get("app") or {}).get("slug")) or "") != mine:
                continue
            found.append(one)
        digest = _key_digest(key)
        matches = [one for one in found if _carries(_title_key(one), key)]
        matches.extend(
            one for one in found
            if not _states_a_findings_key(one)
            and _findings_match(((one.get("output") or {}).get("summary")) or "",
                                key, digest))
        if len(matches) > 1:
            # r20 (9): two objects for one key is doubt, named -- never the
            # newest of them as if the write had landed once
            _refuse("lookup_by_key", ifc.ADAPTER_UNKNOWN,
                    "%r: %d findings lists carry this key: duplicate, so delete "
                    "all but one on the host, then reconcile"
                    % (key, len(matches)))
        latest = _latest(found, call="lookup_by_key",
                         what=approval.FINDINGS_CHECK)
        if latest is None:
            _refuse("lookup_by_key", ifc.KEY_LOOKUP_MISSING,
                    "%r: no findings list of ours stands at that head" % key)
        if not any(one is latest for one in matches):
            # S-5: only the newest list of ours counts -- this key's list was
            # superseded by the one after it, "not found", never its answer
            _refuse("lookup_by_key", ifc.KEY_LOOKUP_MISSING,
                    "%r: the newest findings list of ours at that head is "
                    "another list" % key)
        summary = ((latest.get("output") or {}).get("summary")) or ""
        return ifc.Found(key=key, remote_id=str(latest.get("id")), kind="check",
                         body_hash=remote_writes.body_hash(
                             _keyed(summary, key)))

    def list_prs(self, base_ref):
        base_ref = _text(base_ref, "list_prs", "base_ref")
        listed = self.pages(self._path("/pulls?state=open&base=%s&per_page=100"
                                       % _branch(base_ref)), call="list_prs")
        return [self.pr_state(int(one["number"])) for one in listed
                if isinstance(one, dict) and one.get("number")]

    def list_merged_prs(self, base_ref, head_ref):
        """Every merged pull request **from this head branch into this base**.

        `list_prs` answers the open ones only, so a PR merged before a tick saw
        it is invisible there. GitHub's own filter is
        `state=closed&head=<owner>:<branch>&base=<base>`; every page is read, and
        each candidate is read back through `pr_state` so its merge commit and
        its times are the host's, not the list's.
        """
        base_ref = _text(base_ref, "list_merged_prs", "base_ref")
        head_ref = _text(head_ref, "list_merged_prs", "head_ref")
        owner = self.repo.split("/")[0] if "/" in self.repo else ""
        query = ("head=%s&base=%s" % (quote("%s:%s" % (owner, head_ref)),
                                       _branch(base_ref))
                 if owner else
                 "head=%s&base=%s" % (quote(head_ref), _branch(base_ref)))
        listed = self.pages(self._path("/pulls?state=closed&%s&per_page=100"
                                       % query), call="list_merged_prs")
        out = []
        for one in listed:
            number = one.get("number") if isinstance(one, dict) else None
            if isinstance(number, bool) or not isinstance(number, int):
                continue
            view = self.pr_state(number)
            if (pr_words.is_merged(view.state) and view.head_ref == head_ref
                    and view.base_ref == base_ref):
                out.append(_merged(number, view, one.get("merged_at")))
        return tuple(out)

    def merged_into(self, base_ref, since=None):
        """Every PR merged into this base since `since` — no head named (MRG-3).

        `list_merged_prs` needs the head branch, and a merge outside the train is
        exactly the PR whose head nobody predicted. GitHub's own filter here is
        `state=closed&base=<base>`, sorted by **updated**: the walk ends at the
        first row whose `updated_at` is older than `since`, because past that
        point nothing can be newer than the bound. A row whose *merge* is older
        than `since` is skipped, not the end of the walk: an old pull request
        with a fresh comment stands on top of that order, and ending there would
        miss every merge behind it. A closed row with no `merged_at` is not a
        merge and costs no `pr_state` read.
        """
        base_ref = _text(base_ref, "merged_into", "base_ref")
        bound = stamp(since)
        listed = self.pages(self._path(
            "/pulls?state=closed&base=%s&sort=updated&direction=desc&per_page=100"
            % _branch(base_ref)), call="merged_into")
        out = []
        for one in listed:
            number = one.get("number") if isinstance(one, dict) else None
            if isinstance(number, bool) or not isinstance(number, int):
                continue
            stamped = str(one.get("merged_at") or "")
            touched = stamp(one.get("updated_at") or stamped)
            if bound is not None and touched is not None and touched < bound:
                break
            if not stamped:
                continue
            merged_at = stamp(stamped)
            if bound is not None and merged_at is not None and merged_at < bound:
                continue
            view = self.pr_state(number)
            if pr_words.is_merged(view.state) and view.base_ref == base_ref:
                out.append(_merged(number, view, stamped))
        return tuple(out)

    def commit_of(self, rev):
        """The **full** commit a short sha names, as the host states it."""
        rev = _text(rev, "commit_of", "rev")
        body = self.json("GET", self._path("/git/commits/%s" % quote(rev)),
                         call="commit_of")
        sha = str(body.get("sha") or "")
        if not re.fullmatch(r"[0-9a-f]{40}", sha):
            _refuse("commit_of", ifc.ADAPTER_UNKNOWN,
                    "the host states no full commit for %r" % (rev,))
        return sha

    def read_pr_comments(self, number):
        if isinstance(number, bool) or not isinstance(number, int) or number <= 0:
            _refuse("read_pr_comments", ifc.ARGUMENT_MISSING, "number")
        listed = self.pages(self._path("/issues/%d/comments?per_page=100"
                                       % int(number)), call="read_pr_comments")
        return [ifc.Comment(comment_id=str(one.get("id")),
                            author_id=self._account(one.get("user")).id,
                            at=str(one.get("created_at") or ""),
                            body=one.get("body"))
                for one in listed if isinstance(one, dict)]

    def required_checks(self, ref):
        ref = _text(ref, "required_checks", "ref")
        out = []
        try:
            body = self.json("GET", self._path("/branches/%s/protection"
                                               % _branch(ref)),
                             call="required_checks")
        except NotThere:
            body = {}
        checks = (body.get("required_status_checks") or {}).get("contexts") or ()
        out.extend(str(one) for one in checks)
        for rule in self._rules(ref) or ():
            if str(rule.get("type")) == "required_status_checks":
                for one in ((rule.get("parameters") or {})
                            .get("required_status_checks") or ()):
                    context = one.get("context") if isinstance(one, dict) else one
                    if context and str(context) not in out:
                        out.append(str(context))
        return list(out)

    def _rules(self, ref):
        """The rules that apply to this ref: a list, `None` for none, or a refusal.

        A 404 is "this repository has no rule for the branch"; anything else that
        does not answer (an error, a foreign redirect, a page left unread) is
        `ADAPTER_UNKNOWN`, which the caller reports as unreadable rather than as
        an absence.
        """
        try:
            body = self.json("GET", self._path("/rules/branches/%s?per_page=100"
                                               % _branch(ref)), call="read_settings")
        except NotThere:
            return None                      # "no rule at all", not "unreadable"
        except ifc.InterfaceRefused:
            raise
        except Exception as exc:               # noqa: BLE001 - unreadable
            _refuse("read_settings", ifc.ADAPTER_UNKNOWN,
                    "the rules answer did not come (%s)" % type(exc).__name__)
        if isinstance(body, dict) and "values" in body:
            body = body.get("values")
        if not isinstance(body, list):
            _refuse("read_settings", ifc.ADAPTER_UNKNOWN,
                    "the rules answer is not a list")
        return body

    def read_settings(self, ref):
        """Classic protection and the repository's rulesets, as one answer.

        A **pattern** (`release/*`) is read as the rules state it, so it is not
        asked to be a branch; a plain ref that does not exist is
        `ADAPTER_UNKNOWN` (`no protection at all` and `no such branch` are two
        answers), and a ref that will not answer at all is not called absent.
        """
        ref = _text(ref, "read_settings", "ref")
        if "*" not in ref:
            try:
                self.read_head(ref)
            except NotThere:
                _refuse("read_settings", ifc.ADAPTER_UNKNOWN,
                        "%r is not a branch: no settings are read" % (ref,))
            except Exception:                      # noqa: BLE001 - unreadable
                pass                   # a ref that will not answer is not absent
        body, unreadable = {}, False
        try:
            body = self.json("GET", self._path("/branches/%s/protection"
                                               % _branch(ref)),
                             call="read_settings")
        except NotThere:
            body = {}
        except Exception:                          # noqa: BLE001 - unreadable
            body, unreadable = {}, True
        classic = "unknown" if unreadable else "absent"
        rules = None
        try:
            rules = self._rules(ref)
        except ifc.InterfaceRefused:
            unreadable = True
        if rules is None and not body and not unreadable:
            # neither classic protection nor a rule: a stated absence
            return [ifc.SettingView(name, "absent", None) for name in
                    ("pr_only", "no_direct_push", "owner_only_merge",
                     "required_approvals", "required_checks",
                     "governor_approval", "no_force_push", "no_deletion")]
        if rules is None:
            unreadable = True
        out = []
        reviews = body.get("required_pull_request_reviews")
        if not reviews:
            out.append(ifc.SettingView("required_approvals", classic, "0"))
        else:
            out.append(ifc.SettingView(
                "required_approvals", "present",
                "required: %s" % reviews.get("required_approving_review_count")))
        checks = body.get("required_status_checks")
        if not checks:
            out.append(ifc.SettingView("required_checks", classic, "none"))
        else:
            contexts = checks.get("contexts") or ()
            out.append(ifc.SettingView(
                "required_checks",
                "present" if checks.get("strict") or contexts else "absent",
                "strict: %s; required: %s" % (bool(checks.get("strict")),
                                              len(contexts))))
        # `enforce_admins` alone is not "no direct push" (`H4`), and a branch
        # rule states `type`, `parameters`, `ruleset_id` and `source` — **no**
        # `bypass_actors`: those live on the ruleset, read by its id, and only a
        # caller allowed to see them is told. Rules add up: one sufficient rule
        # is enough, and a weaker second one does not spoil it.
        push_best, merge_best = None, None      # None: no such rule at all
        delete = force = False
        contexts, approvals = [], None
        for rule in rules or ():
            if not isinstance(rule, dict):
                continue
            kind = str(rule.get("type") or "")
            params = rule.get("parameters") or {}
            if kind == "pull_request":
                push_best = _best(push_best, self._bypass_of(rule))
                count = params.get("required_approving_review_count")
                if isinstance(count, int) and count > 0:
                    approvals = max(approvals or 0, count)
            elif kind == "update":
                merge_best = _best(merge_best, self._bypass_of(rule))
            elif kind == "required_status_checks":
                for one in params.get("required_status_checks") or ():
                    context = one.get("context") if isinstance(one, dict) else one
                    if context:
                        contexts.append(str(context))
            elif kind == "deletion":
                delete = True
            elif kind == "non_fast_forward":
                force = True
        classic_push = _classic_owner_only(body, self.owner)
        if classic_push is not None:
            merge_best = _best(merge_best, classic_push)
        contexts = list(((body.get("required_status_checks") or {})
                         .get("contexts")) or ()) + contexts
        if approvals:
            out = [one for one in out if one.name != "required_approvals"]
            out.append(ifc.SettingView("required_approvals", "present",
                                       "required: %d" % approvals))
        if contexts:
            out = [one for one in out if one.name != "required_checks"]
            out.append(ifc.SettingView("required_checks", "present",
                                       "required: %d" % len(contexts)))
        pr_only = push_best is not None
        no_direct = push_best in ("none", "owner")
        owner_only = merge_best in ("none", "owner")
        out.append(ifc.SettingView(
            "pr_only", "present" if pr_only else
            ("unknown" if unreadable else "absent"),
            "a pull_request rule" if pr_only else None))
        out.append(ifc.SettingView(
            "no_direct_push",
            "present" if no_direct else
            ("unknown" if (pr_only and push_best == "unknown" and not unreadable)
             else ("unknown" if unreadable else "absent")),
            "a pull_request rule with no bypass but the owner"
            if push_best == "owner" else
            ("a pull_request rule with no bypass at all"
             if push_best == "none" else None)))
        out.append(ifc.SettingView(
            "owner_only_merge",
            "present" if owner_only else
            ("unknown" if (merge_best == "unknown" or (merge_best is None
                                                       and unreadable))
             else "absent"),
            "owner: an update rule's only bypass" if owner_only else None))
        governor = [one for one in contexts if str(one) == GOVERNOR_CHECK]
        out.append(ifc.SettingView(
            "governor_approval",
            "present" if governor else ("unknown" if unreadable else "absent"),
            "required: %s" % GOVERNOR_CHECK if governor else None))
        out.append(ifc.SettingView("no_force_push",
                                   "present" if force else
                                   ("unknown" if unreadable else "absent"), None))
        out.append(ifc.SettingView("no_deletion",
                                   "present" if delete else
                                   ("unknown" if unreadable else "absent"), None))
        return out

    def _bypass_of(self, rule):
        """The bypass list a branch rule's ruleset states: `unknown` if unreadable.

        A branch-rules answer carries the `ruleset_id` and no bypass list; the
        ruleset read (by id) states it, and only to a caller allowed to see it.
        A ruleset that cannot be read is `"unknown"` — never "no bypass".
        """
        ruleset = rule.get("ruleset_id")
        if ruleset in (None, ""):
            return "unknown"
        try:
            body = self.json("GET", self._path("/rulesets/%s"
                                               % quote(str(ruleset))),
                             call="read_settings")
        except Exception:                          # noqa: BLE001 - unreadable
            return "unknown"
        if "bypass_actors" not in body:
            return "unknown"
        return _bypass_verdict(body.get("bypass_actors"), self.owner)

    def runs_for_commit(self, repo, sha):
        sha = _text(sha, "runs_for_commit", "sha")
        listed = self.pages(self._path("/actions/runs?head_sha=%s&per_page=100"
                                       % quote(sha)), call="runs_for_commit",
                            key="workflow_runs")
        out = []
        for one in listed:
            if not isinstance(one, dict):
                continue
            out.append(self._run_view(one.get("id"), one.get("head_sha"),
                                      str(one.get("conclusion") or "<<none>>"),
                                      (), one.get("run_started_at")))
        return out

    def read_run(self, run_id):
        run_id = _text(run_id, "read_run", "run_id")
        body = self.json("GET", self._path("/actions/runs/%s" % quote(run_id)),
                         call="read_run")
        jobs = self.pages(self._path("/actions/runs/%s/jobs?per_page=100"
                                     % quote(run_id)), call="read_run",
                          key="jobs")
        names = []
        for one in jobs:
            if not isinstance(one, dict):
                continue
            state = str(one.get("conclusion") or one.get("status") or "")
            names.append("%s:%s" % (one.get("name"), state) if state
                         else str(one.get("name")))
        return self._run_view(body.get("id") or run_id, body.get("head_sha"),
                              str(body.get("conclusion") or "<<none>>"), names,
                              body.get("run_started_at"))

    def validate_delivery(self, repo, number, expected):
        if expected is None:
            _refuse("validate_delivery", ifc.ARGUMENT_MISSING, "expected")
        state = self.pr_state(int(number))
        if getattr(expected, "read_back", None) and \
                state.head_sha != expected.read_back:
            return ifc.Delivery(state.state, expected.key, expected.remote_id,
                                state.head_sha, "the head is not the one written")
        return ifc.Delivery(state.state, getattr(expected, "key", None),
                            getattr(expected, "remote_id", None), state.head_sha)


# ---------------------------------------------------------------------------
# Bitbucket: the target repos' host. Approvals are real reviews there, the
# approval rule asks for a number, and a pipeline is successful only by result.
# ---------------------------------------------------------------------------
class BitbucketHost(RestHost):
    FAMILY = "Bitbucket"
    API = "https://api.bitbucket.org"
    HOSTS = ("api.bitbucket.org",)
    ROOT = "https://api.bitbucket.org/2.0/repositories"
    #: The writes this host must **answer** before a look-up may confirm them
    #: (r22): a withdrawal is an absence, and an absence read without the DELETE's
    #: answer is not evidence. GitHub declares nothing and is untouched.
    def answer_required(self, intent):
        """Is this intent the withdrawal? Only an absence needs an answer."""
        bar = approval.parse_key(getattr(intent, "key", ""))
        return bar is not None and bar.state == approval.WITHDRAWN

    #: A status takes 255 characters; a commit comment takes 65535. The bar fits
    #: a list to 65000 before it is hashed, and a longer one is refused here
    #: rather than cut (r18).
    STATUS_TEXT_MAX = 255
    COMMENT_TEXT_MAX = 65535
    TEXT_LIMIT = 65000
    #: The status's own words when the list went whole into a comment (r18).
    #: The list and the status pointing at it are **one object in two parts**
    #: (7c/7e), so the read recognises its own pointer by exactly these words.
    LIST_IN_COMMENT = "the list is in the comment on this commit"

    @property
    def text_limit(self):
        return self.TEXT_LIMIT

    #: The closed table of restriction kinds this host reads (`H6`).
    KINDS = {
        "push": "no_direct_push",
        "delete": "no_deletion",
        "force": "no_force_push",
        "require_approvals_to_merge": "required_approvals",
        "require_merges_to_merge": "required_merges",
        "require_passing_builds_to_merge": "required_checks",
        "restrict_merges": "owner_only_merge",
        "require_default_reviewer_approvals_to_merge": "required_approvals",
        "require_tasks_to_be_completed": "required_tasks",
        "enforce_merge_checks": "enforce_merge_checks",
    }
    PIPELINE_RESULT = {"SUCCESSFUL": "success", "FAILED": "failure",
                       "STOPPED": "cancelled", "ERROR": "failure"}
    PIPELINE_STATE = {"PENDING": "pending", "IN_PROGRESS": "pending",
                      "RUNNING": "pending", "COMPLETED": "<<none>>",
                      "STOPPED": "cancelled"}

    def __init__(self, transport, repo, **kwargs):
        kwargs.setdefault("base_url", "%s/%s" % (self.ROOT, repo))
        super().__init__(transport, repo, **kwargs)
        self.api = "%s/%s" % (self.ROOT, repo)
        #: The commit each shortened stated hash names, read once (`finding 6`).
        self._hashes = {}

    def read_head(self, ref):
        ref = _text(ref, "read_head", "ref")
        body = self.json("GET", "%s/refs/branches/%s" % (self.api, _branch(ref)),
                         call="read_head")
        return ((body.get("target") or {}).get("hash")) or _refuse(
            "read_head", ifc.ADAPTER_UNKNOWN, "the ref names no commit")

    def tree_of(self, rev):
        """Bitbucket's REST surface states no tree: a refusal, not a guess."""
        _text(rev, "tree_of", "rev")
        raise NotImplementedRefusal("tree_of")

    def contract_seed(self):
        """What the recorded platform behind this host answers (see GitHub's)."""
        seed = getattr(self.transport, "contract_seed", None)
        if callable(seed):
            return dict(seed() or {})
        return dict(seed or {})

    def same_tree(self, left, right):
        """`/diffstat/{a}..{b}` is empty exactly when the two trees are equal.

        Every page is read to its end: a page left unread, an error, or a
        truncated answer is `None` ("not shown"), and a caller that needs the
        answer gives no check rather than a guess.
        """
        left = _text(left, "same_tree", "left")
        right = _text(right, "same_tree", "right")
        url = "%s/diffstat/%s..%s?topic=false&pagelen=100" % (
            self.api, quote(left), quote(right))
        try:
            entries = self.pages(url, call="same_tree")
        except NotAllShown as exc:
            return SameTree(None, str(exc))
        except RateLimited as exc:
            return SameTree(None, "429 after %s: not shown" % exc.retry_after)
        except ifc.InterfaceRefused as exc:
            return SameTree(None, "the host answered %s: not shown" % exc.code)
        except Exception as exc:                   # noqa: BLE001 - not shown
            return SameTree(None, "the answer did not come (%s): not shown"
                            % type(exc).__name__)
        if entries:
            return SameTree(False, "the diffstat names a change")
        return SameTree(True, "")

    def changed_paths(self, base, head):
        base = _text(base, "changed_paths", "base")
        head = _text(head, "changed_paths", "head")
        url = "%s/diffstat/%s..%s?topic=false&pagelen=100" % (
            self.api, quote(base), quote(head))
        out = []
        for one in self.pages(url, call="changed_paths"):
            if not isinstance(one, dict):
                continue
            for side in ("new", "old"):
                path = (one.get(side) or {}).get("path")
                if path and path not in out:
                    out.append(str(path))
        return tuple(out)

    def _ref_commit(self, ref):
        """The commit a branch or tag names, read once (r47).

        Bitbucket documents `/src/{commit}/{path}`: the first path segment is a
        commit, so a ref that carries a slash cannot travel there —
        `/src/integration/s2/README.md` names the commit `integration` and the
        path `s2/README.md`. Every read at a ref the bar holds (`main`,
        `integration/...`) is therefore resolved through the ref's own endpoint
        first, and the blob is read at the commit it named: one state for the
        read, and a branch that moves cannot change what the read sees.
        """
        body = self.json("GET", "%s/refs/branches/%s" % (self.api, _branch(ref)),
                         call="read_blob")
        commit = (body.get("target") or {}).get("hash")
        if not isinstance(commit, str) or not commit.strip():
            _refuse("read_blob", ifc.ADAPTER_UNKNOWN,
                    "the ref %r names no commit" % (ref,))
        return commit.strip()

    def read_blob(self, rev, path):
        rev = _text(rev, "read_blob", "rev")
        path = _text(path, "read_blob", "path")
        # a commit's own name is one segment and needs no resolution; anything
        # else is a branch or tag, and `/src/` takes no ref with a slash (r47)
        commit = rev if COMMIT_NAME.match(rev) else self._ref_commit(rev)
        answer = self.call("GET", "%s/src/%s/%s" % (self.api, quote(commit),
                                                    quote(path)),
                           accept="*/*", call="read_blob")
        return getattr(answer, "body", b"") or b""

    def first_commit_with_path(self, ref, path):
        """The path's history on `ref`, every page, oldest last (R24).

        A ref carrying a slash is resolved to its commit first, as `read_blob`
        does: the endpoint takes one segment for the revision (r47).
        """
        ref = _text(ref, "first_commit_with_path", "ref")
        path = _text(path, "first_commit_with_path", "path")
        commit = ref if COMMIT_NAME.match(ref) else self._ref_commit(ref)
        rows = self.pages("%s/commits/%s?path=%s&pagelen=100"
                          % (self.api, quote(commit), quote(path)),
                          call="first_commit_with_path")
        return self._first_holding(rows, ref, path)

    def _first_holding(self, rows, ref, path):
        """The oldest row whose own tree holds `path` (M-8).

        Bitbucket's `/commits/{rev}?path=` follows a rename: its last row can be
        the commit *before* the path got its name, whose tree does not carry it.
        The commit the pin needs is the oldest row whose tree holds the path
        now. A 404 moves to the next row; any other failure is doubt and
        travels (never a guessed commit).
        """
        rows = [one for one in rows if isinstance(one, dict)]
        for row in reversed(rows):
            sha = str(row.get("hash") or row.get("sha") or "")
            if re.fullmatch(r"[0-9a-f]{40}", sha) is None:
                _refuse("first_commit_with_path", ifc.ADAPTER_UNKNOWN,
                        "the host states no full commit for %r" % (ref,))
            try:
                self.read_blob(sha, path)
            except Exception as exc:           # noqa: BLE001 - a 404 moves on
                if getattr(exc, "not_found", False) or \
                        getattr(exc, "status", None) == 404:
                    continue
                raise
            return FirstCommit(sha, _stated_pusher(row))
        raise NotThere("first_commit_with_path",
                       "%r holds no commit with %s" % (ref, path))

    def compare(self, base_ref, head_ref):
        base_ref = _text(base_ref, "compare", "base_ref")
        head_ref = _text(head_ref, "compare", "head_ref")
        ahead = self.json("GET", "%s/commits?include=%s&exclude=%s&pagelen=1"
                          % (self.api, quote(head_ref), quote(base_ref)),
                          call="compare")
        behind = self.json("GET", "%s/commits?include=%s&exclude=%s&pagelen=1"
                           % (self.api, quote(base_ref), quote(head_ref)),
                           call="compare")
        ahead_n = ahead.get("size")
        behind_n = behind.get("size")
        for name, value in (("size", ahead_n), ("size", behind_n)):
            if isinstance(value, bool) or not isinstance(value, int):
                _refuse("compare", ifc.ADAPTER_UNKNOWN,
                        "the answer states no count")
        return ifc.Compare(base_ref, head_ref, up_to_date=behind_n == 0,
                           ahead=ahead_n, behind=behind_n)

    def commit_message(self, sha):
        sha = _text(sha, "commit_message", "sha")
        body = self.json("GET", "%s/commit/%s" % (self.api, quote(sha)),
                         call="commit_message")
        return str(body.get("message") or "")

    def pr_text(self, number):
        body = self.json("GET", "%s/pullrequests/%d" % (self.api, int(number)),
                         call="pr_text")
        return (str(body.get("title") or ""),
                str((body.get("description") or "")))

    def list_merged_prs(self, base_ref, head_ref):
        """Every merged pull request from this head branch into this base (Bitbucket).

        Bitbucket's own filter is a `q` on the source branch, the destination
        branch and `state="MERGED"`; every page is read, and each candidate is
        read back through `pr_state`. Bitbucket states no merge time, so the
        listing's `updated_on` (which is at or after the merge) is what travels:
        it can only prove a merge is **older** than a ticket, never younger.
        """
        base_ref = _text(base_ref, "list_merged_prs", "base_ref")
        head_ref = _text(head_ref, "list_merged_prs", "head_ref")
        query = ('source.branch.name="%s" AND destination.branch.name="%s" '
                 'AND state="MERGED"' % (head_ref, base_ref))
        listed = self.pages("%s/pullrequests?q=%s&pagelen=50"
                            % (self.api, quote(query)), call="list_merged_prs")
        out = []
        for one in listed:
            number = one.get("id") if isinstance(one, dict) else None
            if isinstance(number, bool) or not isinstance(number, int):
                continue
            view = self.pr_state(number)
            if (pr_words.is_merged(view.state) and view.head_ref == head_ref
                    and view.base_ref == base_ref):
                out.append(_merged(number, view,
                                   self._merge_time(view)))
        return tuple(out)

    def merged_into(self, base_ref, since=None):
        """Every PR merged into this base since `since` (Bitbucket's own query).

        The listing is sorted by `updated_on`, which is the last comment's time,
        so the walk ends there — but a row's **merge** time is the landed
        commit's (`_merge_time`): a pull request merged before the bound and
        commented on after it is skipped, not read as new, and not the end of
        the walk.
        """
        base_ref = _text(base_ref, "merged_into", "base_ref")
        bound = stamp(since)
        query = ('destination.branch.name="%s" AND state="MERGED"' % base_ref)
        listed = self.pages("%s/pullrequests?q=%s&pagelen=50&sort=-updated_on"
                            % (self.api, quote(query)), call="merged_into")
        out = []
        for one in listed:
            number = one.get("id") if isinstance(one, dict) else None
            if isinstance(number, bool) or not isinstance(number, int):
                continue
            touched = stamp(one.get("updated_on"))
            if bound is not None and touched is not None and touched < bound:
                break
            view = self.pr_state(number)
            if (not pr_words.is_merged(view.state)
                    or view.base_ref != base_ref):
                continue
            merged_at = self._merge_time(view)
            at = stamp(merged_at)
            if bound is not None and at is not None and at < bound:
                continue
            out.append(_merged(number, view, merged_at))
        return tuple(out)

    def _merge_time(self, view):
        """The landed commit's own date, which is the merge's exact time.

        Bitbucket states no merge time on the pull request; its `updated_on` is
        the last comment's and makes an old PR look young. The commit resource
        states `date`, and the merge commit is the one that landed — or, for a
        fast-forward that states no merge commit, the pull request's own head,
        which is the commit the base took. A squash names neither, and the
        answer is no time at all rather than another PR's `updated_on`.
        """
        rev = (str(getattr(view, "merge_sha", "") or "")
               or str(getattr(view, "head_sha", "") or ""))
        if not rev:
            return ""
        body = self.json("GET", "%s/commit/%s" % (self.api, quote(rev)),
                         call="_merge_time")
        return str(body.get("date") or "")

    def commit_of(self, rev):
        """The **full** commit a short hash names, as Bitbucket states it."""
        rev = _text(rev, "commit_of", "rev")
        body = self.json("GET", "%s/commit/%s" % (self.api, quote(rev)),
                         call="commit_of")
        sha = str(body.get("hash") or "")
        if not re.fullmatch(r"[0-9a-f]{40}", sha):
            _refuse("commit_of", ifc.ADAPTER_UNKNOWN,
                    "the host states no full commit for %r" % (rev,))
        return sha

    def create_branch(self, name, rev, intent_key):
        if not intent_key:
            _refuse("create_branch", ifc.INTENT_KEY_REQUIRED)
        name = _text(name, "create_branch", "name")
        try:
            self.read_head(name)
        except ifc.InterfaceRefused:
            pass
        else:
            _refuse("create_branch", ifc.BRANCH_EXISTS,
                    "%r is already a branch" % (name,))
        body = self.json("POST", "%s/refs/branches" % self.api,
                         {"name": name,
                          "target": {"hash": _text(rev, "create_branch", "rev")}},
                         call="create_branch")
        return ifc.RefWrite(name, ((body.get("target") or {}).get("hash")) or rev,
                            True, intent_key)

    def update_branch(self, name, rev, expected_sha, intent_key):
        if not intent_key:
            _refuse("update_branch", ifc.INTENT_KEY_REQUIRED)
        try:
            now = self.read_head(name)
        except ifc.InterfaceRefused as exc:
            if exc.code == ifc.ADAPTER_UNKNOWN:
                _refuse("update_branch", ifc.BRANCH_MISSING,
                        "%r is not a branch" % (name,))
            raise
        if expected_sha and now != expected_sha:
            _refuse("update_branch", ifc.HEAD_MOVED,
                    "%s is at %s, not %s" % (name, now[:12], expected_sha[:12]))
        body = self.json("POST", "%s/refs/branches/%s" % (self.api, _branch(name)),
                         {"target": {"hash": _text(rev, "update_branch", "rev")}},
                         call="update_branch")
        return ifc.RefWrite(name, ((body.get("target") or {}).get("hash")) or rev,
                            False, intent_key)

    def open_pr(self, head_ref, base_ref, title, body, intent_key):
        if not intent_key:
            _refuse("open_pr", ifc.INTENT_KEY_REQUIRED)
        answer = self.json("POST", "%s/pullrequests" % self.api,
                           {"title": title or "",
                            "description": _keyed(body, intent_key),
                            "source": {"branch": {"name": _text(head_ref, "open_pr", "head_ref")}},
                            "destination": {"branch": {"name": _text(base_ref, "open_pr", "base_ref")}},
                            "close_source_branch": False},
                           call="open_pr")
        return int(answer.get("id") or 0)

    @staticmethod
    def _account(user):
        user = user if isinstance(user, dict) else {}
        stable = user.get("account_id") or user.get("uuid") \
            or user.get("nickname")
        login = str(user.get("nickname") or user.get("display_name") or "")
        return Account(str(stable or ""), login)

    def approvals_at(self, number, head):
        """A Bitbucket approval is of the PR's current state: the host resets it."""
        body = self.json("GET", "%s/pullrequests/%d" % (self.api, int(number)),
                         call="approvals_at")
        out = []
        for one in body.get("participants") or ():
            if not isinstance(one, dict) or not one.get("approved"):
                continue
            account = self._account(one.get("user"))
            if account.id:
                out.append((account, head))
        return tuple(out)

    def check_authors(self, sha):
        """Bitbucket's commit build statuses, by key, with the poster it states.

        Newest first, as the platform lists them: the first status of a name is
        the one in force, and an older repeat never overwrites it (finding 14).
        """
        sha = _text(sha, "check_authors", "sha")
        out = {}
        statuses = self.pages("%s/commit/%s/statuses?pagelen=100"
                              % (self.api, quote(sha)), call="check_authors")
        for one in statuses:
            if not isinstance(one, dict):
                continue
            name = str(one.get("key") or one.get("name") or "")
            if not name or name in out:
                continue
            account = self._account(one.get("creator") or one.get("created_by")
                                    or one.get("user"))
            out[name] = account.id or ""
        return out

    def _full_hash(self, stated, call):
        """The commit a stated hash names, in full: Bitbucket states twelve.

        A pull request answer carries a shortened commit hash (12 characters),
        and a key minted from it is not the grammar of an intent and cannot be
        found again (finding 6). The platform's own commit resource states the
        full hash, so it is asked once per short text and remembered. A text it
        cannot resolve is `ADAPTER_UNKNOWN` -- never the short text passed on as
        if it were the commit.
        """
        text = str(stated or "")
        if not text or len(text) >= 40:
            return text
        if text in self._hashes:
            return self._hashes[text]
        try:
            body = self.json("GET", "%s/commit/%s" % (self.api, quote(text)),
                             call=call)
        except NotThere:
            _refuse(call, ifc.ADAPTER_UNKNOWN,
                    "%s states %r and holds no commit of that name"
                    % (self.FAMILY, text))
        full = str(body.get("hash") or "")
        if len(full) < 40:
            _refuse(call, ifc.ADAPTER_UNKNOWN,
                    "%s states %r and answers %r for it, which is not a commit"
                    % (self.FAMILY, text, full))
        self._hashes[text] = full
        return full

    def pr_state(self, number):
        if not isinstance(number, int) or number <= 0:
            _refuse("pr_state", ifc.ARGUMENT_MISSING, "number")
        body = self.json("GET", "%s/pullrequests/%d" % (self.api, number),
                         call="pr_state")
        head = self._full_hash((((body.get("source") or {}).get("commit") or {})
                                .get("hash")) or "", "pr_state")
        approvals = tuple(one.id for one, _head in self.approvals_at(number, head))
        mergeable = None
        try:
            check = self.json("GET", "%s/pullrequests/%d/merge" % (self.api, number),
                              call="pr_state")
            mergeable = check.get("mergeable")
        except ifc.InterfaceRefused:
            mergeable = None
        return ifc.PrView(
            repo=self.repo, number=number,
            head_ref=((body.get("source") or {}).get("branch") or {}).get("name") or "",
            head_sha=head,
            base_ref=((body.get("destination") or {}).get("branch") or {}).get("name") or "",
            base_sha=self._full_hash(
                (((body.get("destination") or {}).get("commit") or {})
                 .get("hash")) or "", "pr_state"),
            author_id=self._account(body.get("author")).id,
            state=str(body.get("state") or ""),
            mergeable=None if mergeable is None else bool(mergeable),
            merge_sha=self._full_hash(
                (((body.get("merge_commit") or {}).get("hash")) or ""),
                "pr_state") or None,
            approvals=tuple(approvals),
            checks=tuple("changes_requested:%s" % self._account(
                one.get("user")).id for one in body.get("participants") or ()
                if isinstance(one, dict) and one.get("state") == "changes_requested"))

    def merge(self, number, expected_head, expected_base, message, intent_key):
        if not intent_key:
            _refuse("merge", ifc.INTENT_KEY_REQUIRED)
        _text(expected_head, "merge", "expected_head")
        _text(expected_base, "merge", "expected_base")
        if isinstance(number, bool) or not isinstance(number, int) or number <= 0:
            _refuse("merge", ifc.ARGUMENT_MISSING, "number")
        state = self.pr_state(int(number))
        if expected_base and not _same_head(state.base_sha, expected_base):
            _refuse("merge", ifc.BASE_MOVED,
                    "the base is %s, not %s" % (state.base_sha[:12],
                                                expected_base[:12]))
        if expected_head and not _same_head(state.head_sha, expected_head):
            _refuse("merge", ifc.HEAD_MOVED,
                    "the head is %s, not %s" % (state.head_sha[:12],
                                                expected_head[:12]))
        answer = self.json("POST", "%s/pullrequests/%d/merge" % (self.api, int(number)),
                           {"merge_strategy": "merge_commit",
                            "message": message or "",
                            "close_source_branch": False},
                           call="merge")
        return (((answer.get("merge_commit") or {}).get("hash")) or expected_head)

    def post_check(self, sha, name, state, summary, intent_key):
        """One act as a build status, and a long text as a comment on the commit.

        The two parts of a long list -- the comment that carries it and the
        status that points at it -- are written **once each**: a rewrite after a
        kill finds the part that landed and does not double it (7c/7e), and the
        part still missing is written. The text of each part is under the limit
        the platform states, and a text that is longer is refused, never cut.
        """
        if not intent_key:
            _refuse("post_check", ifc.INTENT_KEY_REQUIRED)
        sha = _text(sha, "post_check", "sha")
        if state not in CHECK_STATES:
            _refuse("post_check", ifc.CHECK_REFUSED, "state %r" % (state,))
        kept = {"success": "SUCCESSFUL", "failure": "FAILED",
                "pending": "INPROGRESS", "neutral": "STOPPED"}[state]
        text = str(summary or "")
        whole = _keyed(text, intent_key)
        if len(whole) > self.STATUS_TEXT_MAX:
            # A status takes 255 characters; the rest would be cut without a
            # word. The list goes **whole**, with its key line, into a comment on
            # this commit -- the interface gives the sha -- and the status points
            # at it, carrying the key so the pointer is this list's own (the
            # newest pointer is the newest list's, S-4). The comment is written
            # first, so a kill between the two is settled by the look-up on the
            # comment and no second one is written.
            if len(whole) > self.COMMENT_TEXT_MAX:
                _refuse("post_check", ifc.REQUEST_INVALID,
                        "the text is %d characters and a commit comment takes "
                        "%d: it is fitted before it is sent, never cut here"
                        % (len(whole), self.COMMENT_TEXT_MAX))
            if self._list_comment(sha, intent_key) is None:
                self.json("POST", "%s/commit/%s/comments"
                          % (self.api, quote(sha)),
                          {"content": {"raw": whole}}, call="post_check")
            text = ("%s (%d characters) %s"
                    % (self.LIST_IN_COMMENT, len(whole), intent_key))
        elif (name or CHECK_NAME) == approval.FINDINGS_CHECK:
            # a list short enough for one status carries its own key line, so a
            # list that returns to an earlier text is another object and the
            # newest status is always the newest list (S-4/S-5)
            text = whole
        if not self._status_stands(sha, name or CHECK_NAME, text):
            self.json("POST", "%s/commit/%s/statuses" % (self.api, quote(sha)),
                      {"key": name or CHECK_NAME, "state": kept,
                       "name": name or CHECK_NAME, "description": text},
                      call="post_check")
        return self._delivery("posted", intent_key, sha, name)

    def _list_comment(self, sha, intent_key, call="post_check"):
        """This intent's own comment at this head, if it stands (7c/7e)."""
        for one in self.pages("%s/commit/%s/comments?pagelen=100"
                              % (self.api, quote(sha)), call=call):
            if not isinstance(one, dict):
                continue
            content = one.get("content")
            raw = content.get("raw") if isinstance(content, dict) else None
            if raw and _carries(str(raw), intent_key):
                return one
        return None

    def _status_stands(self, sha, name, description):
        """Does a status of this name, with exactly this text, already stand?"""
        for one in self.pages("%s/commit/%s/statuses?pagelen=100"
                              % (self.api, quote(sha)), call="post_check"):
            if not isinstance(one, dict):
                continue
            if str(one.get("key") or one.get("name") or "") != name:
                continue
            if str(one.get("description") or "") == description:
                return True
        return False

    def approve(self, number, expected_head, intent_key):
        if not intent_key:
            _refuse("approve", ifc.INTENT_KEY_REQUIRED)
        if isinstance(number, bool) or not isinstance(number, int) or number <= 0:
            _refuse("approve", ifc.ARGUMENT_MISSING, "number")
        head = _text(expected_head, "approve", "expected_head")
        state = self.pr_state(int(number))
        if not _same_head(state.head_sha, head):
            _refuse("approve", ifc.HEAD_MOVED,
                    "the head is %s, not %s" % (state.head_sha[:12], head[:12]))
        reply = self.call("POST", "%s/pullrequests/%d/approve"
                          % (self.api, int(number)), {}, call="approve")
        again = self.pr_state(int(number))
        if not _same_head(again.head_sha, head):
            self.revoke_approval(int(number), intent_key)
            _refuse("approve", ifc.HEAD_MOVED,
                    "the head moved to %s after the approval" % again.head_sha[:12])
        self._approved_head[int(number)] = state.head_sha
        # the platform's own answer, kept in the row's `read_back` (r22)
        return self._delivery(
            "approved", intent_key, state.head_sha,
            "the platform answered the POST with %d: the approval stands at %s"
            % (int(getattr(reply, "status", 0) or 0), state.head_sha[:12]))

    def revoke_approval(self, number, intent_key):
        """The withdrawal: one DELETE on the request, and the re-read that confirms it.

        A Bitbucket approval belongs to the **request**, whatever its head, so a
        DELETE ends what this account approved there. That is what a withdrawal
        wants: whoever asks for it has already decided that no approval of ours is
        to stand -- the ledger's holder (`approval._withdraw`) makes that decision
        and does **not** call this method when a later approval of ours stands at
        the head the request now carries; `approve`'s own rollback, which gave the
        approval a moment ago, always does. The host weighs no heads and reads no
        ledger: it posts the withdrawal's own status at the head the act was given
        at (before the DELETE, so a kill between the two leaves the intent
        findable), sends the DELETE, and confirms **only by the platform's answer
        and a re-read** (r22, S3-N7): "revoked" when the DELETE was answered (a
        404 is an answer: there was no approval to end) and the re-read shows this
        account no longer approving; a DELETE that failed, one whose answer never
        came back, or a re-read that still shows our approval, is a refusal -- the
        write stays open and the next sweep sends it again (a repeated DELETE is
        safe).
        """
        if not intent_key:
            _refuse("revoke_approval", ifc.INTENT_KEY_REQUIRED)
        if isinstance(number, bool) or not isinstance(number, int) or number <= 0:
            _refuse("revoke_approval", ifc.ARGUMENT_MISSING, "number")
        head = self._approved(number, intent_key, "revoke_approval")
        mine = self.identity("revoke_approval")
        self.post_check(head, CHECK_NAME, BLOCKING,
                        "the bar withdrew its verdict %s" % (intent_key or ""),
                        intent_key)
        try:
            reply = self.call("DELETE", "%s/pullrequests/%d/approve"
                              % (self.api, int(number)), None,
                              call="revoke_approval")
        except NotThere:
            # the platform's own answer for "there was no approval to end"
            reply = None
        status = 0 if reply is None else int(getattr(reply, "status", 0) or 0)
        if reply is not None and (status < 200 or status >= 300):
            _refuse("revoke_approval", ifc.CHECK_REFUSED,
                    "the platform answered the DELETE with %d: the approval may "
                    "still stand, so nothing is confirmed" % status)
        state = self.pr_state(int(number))
        approving = [str(one) for one in (getattr(state, "approvals", ()) or ())]
        if str(mine) in approving:
            _refuse("revoke_approval", ifc.CHECK_REFUSED,
                    "the DELETE was answered but %r still approves at %s: "
                    "nothing is confirmed" % (mine, state.head_sha[:12]))
        return self._delivery(
            "revoked", intent_key, number,
            ("the platform stated there was no approval to delete at %s"
             % (head[:12],)) if reply is None else
            ("the platform answered the DELETE with %d; the re-read shows %r no "
             "longer approving at %s" % (status, mine, state.head_sha[:12])))

    def lookup_by_key(self, intent_key):
        key = _text(intent_key, "lookup_by_key", "intent_key")
        pushed = self._branch_found(key)
        if pushed is not None:
            return pushed
        findings = approval.findings_parts(key)
        if findings is not None:
            return self._findings_found(key, findings[0], findings[1])
        bar = approval.parse_key(key)
        if bar is not None:
            return self._approval_found(key, bar)
        body = self.json("GET", "%s/pullrequests?q=%s&pagelen=10"
                         % (self.api, quote('description ~ "%s"' % key)),
                         call="lookup_by_key")
        carrying = [one for one in body.get("values") or ()
                    if key in "%s\n%s" % (one.get("title") or "",
                                          one.get("description") or "")]
        if len(carrying) > 1:
            _refuse("lookup_by_key", ifc.DUPLICATE_EVENT,
                    "%d pull requests carry %s: an adoption needs exactly one"
                    % (len(carrying), key))
        if carrying:
            one = carrying[0]
            return ifc.Found(key=key, remote_id=str(one.get("id")),
                             kind=("merge" if str(one.get("state") or "").upper()
                                   == "MERGED" else "pr"))
        _refuse("lookup_by_key", ifc.KEY_LOOKUP_MISSING,
                "%r: no hit carries the key" % key)

    def _branch_found(self, key):
        """The branch a `bvh:push:` key names, its head as the identity."""
        import remote_writes
        if not key.startswith(remote_writes.PUSH_KEY):
            return None
        branch = key[len(remote_writes.PUSH_KEY):]
        try:
            head = self.read_head(branch)
        except NotThere:
            _refuse("lookup_by_key", ifc.KEY_LOOKUP_MISSING,
                    "%r: no branch carries the key" % key)
        return ifc.Found(
            key=key, remote_id=branch, kind="branch",
            body_hash=hashlib.sha256(head.encode("utf-8")).hexdigest())

    def principal_account(self):
        """The account our writes go as: the caller the platform names."""
        return self.identity()

    def identity(self, call="lookup_by_key"):
        """The account this host writes as: the stated one, else the platform's own."""
        if self.principal:
            return self.principal
        if self._me:
            return self._me
        # the account endpoint is the API's own root, not the repository's
        body = self.json("GET", self.API + "/2.0/user", call=call)
        account = self._account(body)
        if not account.id:
            _refuse(call, ifc.ADAPTER_UNKNOWN,
                    "the platform states no identity for this host, so who "
                    "approved cannot be told")
        self._me = account.id
        return self._me

    def comment_edited(self, number, comment_id):
        """Did the platform's own stamps show this comment edited (AK-3)?

        Bitbucket states `created_on` and `updated_on` on the comment itself;
        they differ exactly when the owner edited its text after writing it. A
        comment the listing does not hold is refused by name, and a read that
        fails is a named refusal -- never "not edited".
        """
        if isinstance(number, bool) or not isinstance(number, int) \
                or number <= 0:
            _refuse("comment_edited", ifc.ARGUMENT_MISSING, "number")
        listed = self.pages("%s/pullrequests/%d/comments?pagelen=100"
                            % (self.api, int(number)), call="comment_edited")
        for one in listed:
            if not isinstance(one, dict) \
                    or str(one.get("id")) != str(comment_id):
                continue
            made = str(one.get("created_on") or "")
            changed = str(one.get("updated_on") or "")
            return bool(made and changed and changed != made)
        _refuse("comment_edited", ifc.KEY_LOOKUP_MISSING,
                "%r: no comment of this pull request carries that id"
                % (comment_id,))

    def _own_status(self, key, head, mine, call="lookup_by_key"):
        """This act's own status at this head, as the platform states it, or "".

        A withdrawal on Bitbucket is our blocking status carrying this act's key
        in its description; an approval is the same status green. The listing is
        newest first, so the first one of ours that carries the key is the act
        in force.
        """
        for one in self.pages("%s/commit/%s/statuses?pagelen=100"
                              % (self.api, quote(head)), call=call):
            if not isinstance(one, dict):
                continue
            if str(one.get("key") or one.get("name") or "") != CHECK_NAME:
                continue
            creator = self._account(one.get("creator") or one.get("created_by")
                                    or one.get("user"))
            if not creator.id:
                _refuse(call, ifc.ADAPTER_UNKNOWN,
                        "%r: a status at this head states no creator, so whose "
                        "it is cannot be told" % key)
            if creator.id != mine:
                continue
            if not _carries(one.get("description"), key):
                continue
            # the platform's word for a build status, in this file's own words
            word = str(one.get("state") or "").upper()
            return {"FAILED": "failure", "SUCCESSFUL": "success",
                    "INPROGRESS": "pending", "STOPPED": "neutral"}.get(
                        word, word.lower())
        return ""

    def _approval_found(self, key, bar):
        """Our own approval at this head, or its **proven** withdrawal (r16, 5).

        Bitbucket states an approval only as a participant of the request and our
        withdrawal only as this act's blocking status, so neither alone proves
        anything: a participant's absence also describes a DELETE that never
        landed. A withdrawal is confirmed when our own blocking status with this
        key stands at the head the key names **and** our approval is not there. A
        head the request has left is not in force any more -- Bitbucket keeps one
        approval whatever the head -- so a withdrawal there is settled by its
        status alone, and never by deleting. The content hash is
        `approval.fact(number, head, state)` rebuilt from this read.
        """
        import remote_writes
        mine = self.identity("lookup_by_key")
        body = self.json("GET", "%s/pullrequests/%d" % (self.api, bar.number),
                         call="lookup_by_key")
        participants = body.get("participants")
        if not isinstance(participants, list):
            _refuse("lookup_by_key", ifc.ADAPTER_UNKNOWN,
                    "%r: this read states no participants, so the absence of "
                    "our approval proves nothing" % key)
        stated = self._full_hash(
            ((((body.get("source") or {}).get("commit") or {})
              .get("hash")) or ""), "lookup_by_key")
        ours = any(isinstance(one, dict) and one.get("approved")
                   and self._account(one.get("user")).id == mine
                   for one in participants)
        status = self._own_status(key, bar.head, mine)
        here = _same_head(stated, bar.head)
        if bar.state == approval.WITHDRAWN:
            if here and ours:
                _refuse("lookup_by_key", ifc.KEY_LOOKUP_MISSING,
                        "%r: our approval still stands at this head" % key)
            if status != BLOCKING:
                _refuse("lookup_by_key", ifc.KEY_LOOKUP_MISSING,
                        "%r: no withdrawal of ours stands at %s (the request "
                        "stands on %s)"
                        % (key, bar.head[:12], stated[:12] or "no stated commit"))
            seen = approval.WITHDRAWN
        else:
            if not here:
                _refuse("lookup_by_key", ifc.KEY_LOOKUP_MISSING,
                        "%r: the pull request stands on %s, not on %s"
                        % (key, stated[:12] or "no stated commit",
                           bar.head[:12]))
            if not ours:
                _refuse("lookup_by_key", ifc.KEY_LOOKUP_MISSING,
                        "%r: the platform states withdrawn at this head, not "
                        "approved" % key)
            seen = approval.APPROVED
        # The approval is an object of its own on the pull request (our
        # participant entry); a withdrawal is our status at that head. So a
        # withdrawal names no pull-request object, and the writer's read-back
        # says what was read (r17).
        return ifc.Found(
            key=key,
            remote_id="pr:%d@%s" % (bar.number, bar.head) if ours else "",
            kind="approval",
            body_hash=remote_writes.body_hash(
                approval.fact(bar.number, bar.head, seen)))

    def _findings_found(self, key, number, head):
        """The findings list the bar posted at this head, its key line hashed.

        Two shapes, one order (r18): a list longer than a status takes (255
        characters, key line included) stands **whole** in a comment on this
        commit, and the status beside it points at that comment (carrying this
        key, so the pointer is this list's own); otherwise the list is the
        status's own `description`, with its key line. Both shapes are written
        once each (7c/7e), and either one missing is "not found" -- the write is
        done again, and `post_check` writes only the part that is missing.

        Only the **newest** list of ours counts (S-4/S-5): the bar posts one
        list after another, and the newest status decides -- an older list, or an
        older pointer that lost its key, is superseded. Whoever wrote either must
        be stated: a comment or status that states no creator is not known to be
        ours, never taken on trust.
        """
        import remote_writes
        mine = self.identity("lookup_by_key")
        digest = _key_digest(key)
        comments = []
        for one in self.pages("%s/commit/%s/comments?pagelen=100"
                              % (self.api, quote(head)), call="lookup_by_key"):
            if not isinstance(one, dict):
                continue
            content = one.get("content")
            raw = content.get("raw") if isinstance(content, dict) else None
            if not raw or not _carries(str(raw), key):
                continue
            creator = self._account(one.get("user") or one.get("created_by"))
            if not creator.id:
                _refuse("lookup_by_key", ifc.ADAPTER_UNKNOWN,
                        "%r: a comment on this commit carries the key and states "
                        "no creator, so whose it is cannot be told" % key)
            if creator.id != mine:
                continue
            if _findings_match(raw, key, digest):
                comments.append(one)
        statuses = []
        for one in self.pages("%s/commit/%s/statuses?pagelen=100"
                              % (self.api, quote(head)), call="lookup_by_key"):
            if not isinstance(one, dict):
                continue
            if str(one.get("key") or one.get("name") or "") \
                    != approval.FINDINGS_CHECK:
                continue
            creator = self._account(one.get("creator") or one.get("created_by")
                                    or one.get("user"))
            if not creator.id:
                _refuse("lookup_by_key", ifc.ADAPTER_UNKNOWN,
                        "%r: a findings status on this commit states no creator, "
                        "so whose it is cannot be told" % key)
            if creator.id != mine:
                continue
            statuses.append(one)
        matching = [one for one in statuses
                    if not str(one.get("description") or "").startswith(
                        self.LIST_IN_COMMENT)
                    and _findings_match(one.get("description"), key, digest)]
        if len(matching) + len(comments) > 1:
            # r20 (9): two objects for one key is doubt, named -- never the
            # newest of them as if the write had landed once
            _refuse("lookup_by_key", ifc.ADAPTER_UNKNOWN,
                    "%r: %d findings statuses carry this key: duplicate, so "
                    "delete all but one on the host, then reconcile"
                    % (key, len(matching) + len(comments)))
        newest = _latest(statuses, call="lookup_by_key",
                         what=approval.FINDINGS_CHECK)
        if newest is None:
            _refuse("lookup_by_key", ifc.KEY_LOOKUP_MISSING,
                    "%r: no findings status of ours stands at that head" % key)
        description = str(newest.get("description") or "")
        if description.startswith(self.LIST_IN_COMMENT):
            if not _carries(description, key):
                _refuse("lookup_by_key", ifc.KEY_LOOKUP_MISSING,
                        "%r: the newest findings list of ours at that head is "
                        "another list" % key)
            comment = _latest(comments, call="lookup_by_key",
                              what=approval.FINDINGS_CHECK)
            if comment is None:
                _refuse("lookup_by_key", ifc.KEY_LOOKUP_MISSING,
                        "%r: the status points at a comment that is not there"
                        % key)
            raw = str((comment.get("content") or {}).get("raw") or "")
            return ifc.Found(key=key, remote_id=str(comment.get("id") or ""),
                             kind="check",
                             body_hash=remote_writes.body_hash(raw))
        if not any(one is newest for one in matching):
            # S-4/S-5: only the newest status of ours counts -- this key's list
            # was superseded by the one after it, "not found", never its answer
            _refuse("lookup_by_key", ifc.KEY_LOOKUP_MISSING,
                    "%r: the newest findings list of ours at that head is "
                    "another list" % key)
        return ifc.Found(key=key,
                         remote_id=str(newest.get("uuid") or newest.get("key")
                                       or approval.FINDINGS_CHECK),
                         kind="check",
                         body_hash=remote_writes.body_hash(description))

    def list_prs(self, base_ref):
        base_ref = _text(base_ref, "list_prs", "base_ref")
        out = []
        for one in self.pages("%s/pullrequests?state=OPEN&pagelen=50" % self.api,
                              call="list_prs"):
            if not isinstance(one, dict):
                continue
            target = ((one.get("destination") or {}).get("branch") or {}).get("name")
            if target == base_ref and one.get("id"):
                out.append(self.pr_state(int(one["id"])))
        return out

    def read_pr_comments(self, number):
        if isinstance(number, bool) or not isinstance(number, int) or number <= 0:
            _refuse("read_pr_comments", ifc.ARGUMENT_MISSING, "number")
        listed = self.pages("%s/pullrequests/%d/comments?pagelen=100"
                            % (self.api, int(number)), call="read_pr_comments")
        return [ifc.Comment(comment_id=str(one.get("id")),
                            author_id=self._account(one.get("user")).id,
                            at=str(one.get("created_on") or ""),
                            body=one.get("content", {}).get("raw")
                            if isinstance(one.get("content"), dict) else None)
                for one in listed if isinstance(one, dict)]

    def _restrictions(self, ref):
        """The rules that match this ref, with the fields the settings need."""
        out = []
        for one in self.pages("%s/branch-restrictions?pagelen=50" % self.api,
                              call="read_settings"):
            if not isinstance(one, dict):
                continue
            kind = str(one.get("kind") or "")
            name = self.KINDS.get(kind)
            if name is None:
                continue
            pattern = str(one.get("pattern") or "")
            match_kind = str(one.get("branch_match_kind") or "glob")
            if not self._matches(ref, pattern, match_kind):
                continue
            out.append({"name": name, "kind": kind, "value": one.get("value"),
                        "users": one.get("users"), "groups": one.get("groups")})
        return out

    def _settings_from(self, ref, rows, unreadable):
        """The seven names of CFG-2, from the restrictions the platform states.

        `push` names who may push: nobody (or the owner alone) is
        `no_direct_push`, and `pr_only` follows from it — a branch nobody pushes
        to takes changes only through a pull request. `restrict_merges` names who
        may merge: exactly the owner is `owner_only_merge`, another single user
        is not. A count restriction is a rule with a number behind it. The
        governor's approval is the platform's own default reviewers compared with
        the governor's account, or `unknown` when either cannot be read.
        """
        by_kind = {}
        for one in rows:
            by_kind.setdefault(one["kind"], []).append(one)

        def state(kind):
            if unreadable:
                return "unknown"
            return "present" if by_kind.get(kind) else "absent"

        def value(kind):
            for one in by_kind.get(kind) or ():
                if isinstance(one["value"], int) and one["value"] > 0:
                    return "required: %d" % one["value"]
            return None

        def names(rows_here, field):
            """The accounts a restriction names: its stable id first (finding 17).

            A restriction states an account by `account_id` (or `uuid`) beside
            the `nickname` it shows. The id is the account; matching the
            nickname reads a display name, and an owner configured as its
            stable id would never match.
            """
            out = []
            for row in rows_here:
                for one in (row.get(field) or ()):
                    out.append(str(one.get("account_id") or one.get("uuid")
                                   or one.get("nickname") or one)
                               if isinstance(one, dict) else str(one))
            return out

        push = by_kind.get("push") or []
        pushers = names(push, "users") + names(push, "groups")
        owner = str(self.owner or "")
        push_clear = bool(push) and (not pushers or
                                     (owner and set(pushers) == {owner}))
        no_direct = "present" if push_clear else (
            "unknown" if unreadable else "absent")
        merge = by_kind.get("restrict_merges") or []
        mergers = names(merge, "users")
        merge_groups = names(merge, "groups")
        merge_owner = (bool(merge) and len(mergers) == 1 and not merge_groups
                       and owner and mergers[0] == owner)
        governor, governor_state = self._governor_approval(by_kind)
        return [
            ifc.SettingView("no_direct_push", no_direct,
                            ("users listed: %d" % len(pushers))
                            if push and not push_clear else
                            ("users: %d" % len(pushers)) if push else None),
            ifc.SettingView("required_approvals",
                            state("require_approvals_to_merge"),
                            value("require_approvals_to_merge")),
            ifc.SettingView("pr_only", no_direct if no_direct != "unknown"
                            else "unknown",
                            "taken from no_direct_push" if push_clear else None),
            ifc.SettingView("owner_only_merge",
                            "present" if merge_owner else
                            ("unknown" if (unreadable or (merge and not owner))
                             else "absent"),
                            "owner: %s" % owner if merge_owner else None),
            ifc.SettingView("required_checks", state("require_passing_builds_to_merge"),
                            value("require_passing_builds_to_merge")),
            ifc.SettingView("governor_approval", governor_state, governor),
            ifc.SettingView("no_force_push", state("force"), None),
            ifc.SettingView("no_deletion", state("delete"), None),
        ]

    def _governor_approval(self, by_kind):
        """`("reviewer: <account>", "present")` or the honest absence/unknown.

        The restriction for this ref must first require default reviewers (a
        reviewer list is repo-wide, so a branch with no such restriction has no
        reviewer rule); then `GET /default-reviewers` is the one documented place
        an account's approval is required. No principal, or a list that cannot be
        read, is `unknown` — never a guess that the governor is there.
        """
        if not by_kind.get("require_default_reviewer_approvals_to_merge"):
            return None, "absent"
        if not self.principal:
            return None, "unknown"
        try:
            listed = self.pages("%s/default-reviewers?pagelen=100" % self.api,
                                call="read_settings")
        except Exception:                          # noqa: BLE001 - unreadable
            return None, "unknown"
        accounts = []
        for one in listed:
            if not isinstance(one, dict):
                continue
            accounts.append(str(one.get("account_id") or one.get("uuid")
                                or one.get("nickname") or ""))
        if self.principal in accounts:
            return "reviewer: %s" % self.principal, "present"
        return None, "absent"

    @staticmethod
    def _matches(ref, pattern, match_kind):
        if not pattern:
            return True                  # a rule for every branch
        if match_kind == "glob":
            import fnmatch
            return fnmatch.fnmatchcase(ref, pattern)
        if match_kind == "regex":
            import re as _re
            try:
                return bool(_re.match(pattern, ref))
            except _re.error:
                return False
        return ref == pattern

    def required_checks(self, ref):
        ref = _text(ref, "required_checks", "ref")
        return [one["name"] for one in self._restrictions(ref)
                if one["name"] == "required_checks"]

    def read_settings(self, ref):
        """Bitbucket's restrictions for a ref, and for a pattern (`release/*`)."""
        ref = _text(ref, "read_settings", "ref")
        if "*" not in ref:
            try:
                self.read_head(ref)
            except NotThere:
                _refuse("read_settings", ifc.ADAPTER_UNKNOWN,
                        "%r is not a branch: no settings are read" % (ref,))
            except Exception:                      # noqa: BLE001 - unreadable
                pass                   # a ref that will not answer is not absent
        try:
            rows = self._restrictions(ref)
        except ifc.InterfaceRefused as exc:
            if exc.code == ifc.ADAPTER_UNKNOWN:
                rows = []
                return self._settings_from(ref, rows, True)
            raise
        return self._settings_from(ref, rows, False)

    def runs_for_commit(self, repo, sha):
        sha = _text(sha, "runs_for_commit", "sha")
        listed = self.pages("%s/pipelines?target.commit.hash=%s&pagelen=20"
                            % (self.api, quote(sha)), call="runs_for_commit")
        out = []
        for one in listed:
            if not isinstance(one, dict):
                continue
            out.append(self._run_view(one.get("uuid") or one.get("build_number"),
                                      sha, self._pipeline_status(one),
                                      (), one.get("created_on")))
        return out

    def _pipeline_status(self, one):
        """Only `state.result` SUCCESSFUL is success; COMPLETED alone is not (`H5`)."""
        state = one.get("state")
        result = one.get("result")
        name = state if isinstance(state, str) else (
            (state or {}).get("name") if isinstance(state, dict) else "")
        inner = (state or {}).get("result") if isinstance(state, dict) else None
        if isinstance(inner, dict):
            result = inner.get("name")
        elif inner is not None:
            result = inner
        if result:
            return self.PIPELINE_RESULT.get(str(result).upper(),
                                            str(result).lower())
        return self.PIPELINE_STATE.get(str(name).upper(), "<<none>>")

    def read_run(self, run_id):
        run_id = _text(run_id, "read_run", "run_id")
        body = self.json("GET", "%s/pipelines/%s" % (self.api, quote(run_id)),
                         call="read_run")
        steps = self.pages("%s/pipelines/%s/steps?pagelen=50"
                           % (self.api, quote(run_id)), call="read_run")
        names = []
        for one in steps:
            if not isinstance(one, dict):
                continue
            state = one.get("state") or {}
            result = state.get("result") if isinstance(state, dict) else None
            if isinstance(result, dict):
                result = result.get("name")
            mapped = self.PIPELINE_RESULT.get(str(result or "").upper(),
                                              str(result or "").lower())
            label = ((one.get("step") or {}).get("name")) or ""
            names.append("%s:%s" % (label, mapped) if mapped else label)
        sha = ((((body.get("target") or {}).get("commit") or {}).get("hash")))
        return self._run_view(body.get("uuid") or run_id, sha,
                              self._pipeline_status(body), names,
                              body.get("created_on"))

    def validate_delivery(self, repo, number, expected):
        if expected is None:
            _refuse("validate_delivery", ifc.ARGUMENT_MISSING, "expected")
        state = self.pr_state(int(number))
        return ifc.Delivery(state.state, getattr(expected, "key", None),
                            getattr(expected, "remote_id", None), state.head_sha)


HOSTS = {"bitbucket": BitbucketHost, "github": GitHubHost}


def build(family, transport, repo, **kwargs):
    """One host by family name; an unknown family refuses by name."""
    if not isinstance(family, str) or family not in HOSTS:
        raise TransportRefused("%r is not a code host; known: %s"
                               % (family, list(HOSTS)))
    return HOSTS[family](transport, repo, **kwargs)
