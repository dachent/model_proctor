"""The two CodeHost transports: Bitbucket and GitHub, over an injected transport.

The bar is written once and runs against whichever transport it is given: a
recorded one in this repository's tests, a live one in the owner's sitting. No
module here reaches a network; `Transport` is a callable that answers a request
with a `Reply`, and the test suite's recorded transport refuses any request the
recording does not hold, so a test cannot make a live call (the live legs stay
the owner's, UNKNOWN until then).

Two things the interface says and this file keeps:
  * an unreadable ref is `ADAPTER_UNKNOWN`, never "a branch with no restrictions"
    — that reads as "everything allowed" (CFG-2);
  * a bearer is fetched per call from a callable and never stored, so no log,
    error or receipt this file writes can carry one.

A stated limit, recorded in `docs/steps/S5.md`: GitHub states a commit's tree
hash, so `tree_of` is the platform's own identity; Bitbucket's REST surface does
not, so `tree_of` there is a digest of the recursive path-and-size listing and
two trees with the same paths and sizes collide. The plan uses the tree test on
GitHub (the harness repo's admissions) and marks the Bitbucket case a stated
limit rather than claiming it.
"""
import base64
import hashlib
import json
import os
import sys
from typing import NamedTuple
from urllib.parse import quote

_HERE = os.path.dirname(os.path.abspath(__file__))
_REPO = os.path.dirname(os.path.dirname(os.path.dirname(_HERE)))
_CORE = os.path.join(_REPO, "core")
if _CORE not in sys.path:
    sys.path.insert(0, _CORE)

import interfaces as ifc  # noqa: E402

INTERFACE = "CodeHost"
CHECK_NAME = "governor-bar"
CHECK_STATES = ("success", "failure", "pending", "neutral")
RUN_STATUS = {"success": "success", "failed": "failure", "failure": "failure",
              "stopped": "cancelled", "cancelled": "cancelled",
              "in_progress": "pending", "queued": "pending",
              "completed": "success"}
JOB_STATE = {"success": "success", "failed": "failure", "failure": "failure",
             "skipped": "skipped", "cancelled": "cancelled",
             "neutral": "neutral", "pending": "pending"}


class SameTree(NamedTuple):
    """The one answer the tree question has: equal, different, or not shown."""

    same: object = None          # True, False, or None when it was not shown
    why: str = ""

    @property
    def known(self):
        return self.same is not None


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
    """The transport itself refused: no recording, no route. Never a live call."""


def _branch(ref):
    """One path segment for a branch: `integration/s1` is one ref, not two."""
    return quote(str(ref), safe="")


def _refuse(call, code, detail=None):
    raise ifc.InterfaceRefused(INTERFACE, call, code, detail)


def _text(value, call, name, required=True):
    if value is None and not required:
        return None
    if not isinstance(value, str) or not value.strip():
        _refuse(call, ifc.ARGUMENT_MISSING, name)
    return value.strip()


class RestHost:
    """What both hosts share: one call path, one reading of its answers."""

    FAMILY = ""
    API = ""

    def __init__(self, transport, repo, *, credential=None, principal="",
                 base_url=None):
        if transport is None:
            raise TransportRefused("a host needs a transport")
        self.transport = transport
        self.repo = _text(repo, "init", "repo")
        self.principal = principal or ""
        self._credential = credential
        self.base_url = (base_url or self.API).rstrip("/")

    # -- one call ---------------------------------------------------------
    def _auth(self):
        if self._credential is None:
            return {}
        token = self._credential()
        if not token:
            _refuse("call", ifc.ADAPTER_REFUSED, "no credential for this call")
        return {"Authorization": "Bearer %s" % token}

    def call(self, method, path, body=None, accept="application/json",
             call="call"):
        if path.startswith("http"):
            url = path
        elif path.startswith("/2.0/"):
            url = self.API + path          # Bitbucket's own root, for a paged next
        else:
            url = self.base_url + path
        headers = [("Accept", accept), ("Content-Type", "application/json")]
        headers.extend(self._auth().items())
        payload = None if body is None else json.dumps(body).encode("utf-8")
        answer = self.transport(method, url, tuple(headers), payload)
        if answer is None:
            _refuse(call, ifc.ADAPTER_UNKNOWN, "the transport answered nothing")
        status = int(getattr(answer, "status", 0))
        if status == 429:
            raise RateLimited(url, answer.header("Retry-After") if hasattr(
                answer, "header") else None)
        if status in (401, 403):
            _refuse(call, ifc.ADAPTER_REFUSED,
                    "%s refused the call with %d" % (self.FAMILY, status))
        if status == 404:
            _refuse(call, ifc.ADAPTER_UNKNOWN, "%s has no %s" % (self.FAMILY, url))
        if status == 409:
            _refuse(call, ifc.HEAD_MOVED, "%s states a conflict" % self.FAMILY)
        if status == 422:
            _refuse(call, ifc.REQUEST_INVALID,
                    "%s refused the request as invalid" % self.FAMILY)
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

    # -- the tree question -------------------------------------------------
    def same_tree(self, left, right):
        """Do these two commits carry the same tree? `None` when not shown."""
        raise NotImplementedRefusal("same_tree")

    # -- the shape helpers -------------------------------------------------
    def _run_view(self, run_id, sha, status, jobs=(), started_at=None):
        if started_at is not None:
            started_at = str(started_at)
        return ifc.RunView(run_id=str(run_id), sha=str(sha or ""),
                           status=str(status or ""),
                           jobs=tuple(str(one) for one in (jobs or ())),
                           started_at=started_at)

    def _delivery(self, state, key=None, remote_id=None, read_back=None,
                  mismatch=None):
        return ifc.Delivery(state, key, None if remote_id is None else str(remote_id),
                            read_back, mismatch)


# ---------------------------------------------------------------------------
# GitHub: the harness repo's host. The governor's verdict there is a check on a
# tree, posted by the governor's App; approvals exist too, and are read.
# ---------------------------------------------------------------------------
class NotImplementedRefusal(ifc.InterfaceRefused):
    """A transport that cannot answer this question says so, by name."""

    def __init__(self, call):
        super().__init__(INTERFACE, call, ifc.NOT_IMPLEMENTED,
                         "this transport states no tree for that question")


class GitHubHost(RestHost):
    FAMILY = "GitHub"
    API = "https://api.github.com"

    def same_tree(self, left, right):
        """The platform's own tree SHA of each commit, compared."""
        left = _text(left, "same_tree", "left")
        right = _text(right, "same_tree", "right")
        try:
            one = self.tree_of(left)
            other = self.tree_of(right)
        except ifc.InterfaceRefused as exc:
            if exc.code in (ifc.NOT_IMPLEMENTED,):
                raise
            return SameTree(None, "the host did not state a tree (%s)"
                            % exc.code)
        return SameTree(one == other, "" if one == other else "trees differ")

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

    def read_blob(self, rev, path):
        rev = _text(rev, "read_blob", "rev")
        path = _text(path, "read_blob", "path")
        answer = self.call("GET", self._path("/contents/%s?ref=%s"
                                             % (quote(path), quote(rev))),
                           accept="application/vnd.github.raw",
                           call="read_blob")
        return getattr(answer, "body", b"") or b""

    def compare(self, base_ref, head_ref):
        base_ref = _text(base_ref, "compare", "base_ref")
        head_ref = _text(head_ref, "compare", "head_ref")
        body = self.json("GET", self._path("/compare/%s...%s"
                                           % (quote(base_ref), quote(head_ref))),
                         call="compare")
        return ifc.Compare(base_ref, head_ref,
                           up_to_date=body.get("status") in ("identical", "behind"),
                           ahead=int(body.get("ahead_by") or 0),
                           behind=int(body.get("behind_by") or 0))

    def create_branch(self, name, rev, intent_key):
        name = _text(name, "create_branch", "name")
        rev = _text(rev, "create_branch", "rev")
        if not intent_key:
            _refuse("create_branch", ifc.INTENT_KEY_REQUIRED)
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
        now = self.read_head(name)
        if expected_sha and now != expected_sha:
            _refuse("update_branch", ifc.HEAD_MOVED,
                    "%s is at %s, not %s" % (name, now[:12], expected_sha[:12]))
        body = self.json("PATCH", self._path("/git/refs/heads/%s" % quote(name)),
                         {"sha": rev, "force": False}, call="update_branch")
        return ifc.RefWrite(name, (body.get("object") or {}).get("sha") or rev,
                            False, intent_key)

    def open_pr(self, head_ref, base_ref, title, body, intent_key):
        if not intent_key:
            _refuse("open_pr", ifc.INTENT_KEY_REQUIRED)
        answer = self.json("POST", self._path("/pulls"),
                           {"head": _text(head_ref, "open_pr", "head_ref"),
                            "base": _text(base_ref, "open_pr", "base_ref"),
                            "title": title or "", "body": body or ""},
                           call="open_pr")
        return int(answer.get("number") or 0)

    def pr_state(self, number):
        if not isinstance(number, int) or number <= 0:
            _refuse("pr_state", ifc.ARGUMENT_MISSING, "number")
        body = self.json("GET", self._path("/pulls/%d" % number),
                         call="pr_state")
        reviews = self.json("GET", self._path("/pulls/%d/reviews" % number),
                            call="pr_state")
        approved = []
        for one in reviews or ():
            if str(one.get("state")).upper() == "APPROVED":
                author = ((one.get("user") or {}).get("login")) or ""
                if author and author not in approved:
                    approved.append(author)
        mergeable = body.get("mergeable")
        return ifc.PrView(
            repo=self.repo, number=number,
            head_ref=((body.get("head") or {}).get("ref")) or "",
            head_sha=((body.get("head") or {}).get("sha")) or "",
            base_ref=((body.get("base") or {}).get("ref")) or "",
            base_sha=((body.get("base") or {}).get("sha")) or "",
            author_id=((body.get("user") or {}).get("login")) or "",
            state=str(body.get("state") or ""),
            mergeable=None if mergeable is None else bool(mergeable),
            merge_sha=body.get("merge_commit_sha"),
            approvals=tuple(approved),
            checks=tuple(str(one) for one in (body.get("checks") or ())))

    def merge(self, number, expected_head, expected_base, message, intent_key):
        if not intent_key:
            _refuse("merge", ifc.INTENT_KEY_REQUIRED)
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
        if state not in CHECK_STATES:
            _refuse("post_check", ifc.REQUEST_INVALID, "state %r" % (state,))
        answer = self.json("POST", self._path("/check-runs"),
                           {"name": name, "head_sha": _text(sha, "post_check", "sha"),
                            "status": "completed", "conclusion": state,
                            "output": {"title": name,
                                       "summary": (summary or "")[:65000]}},
                           call="post_check")
        return self._delivery("posted", intent_key, answer.get("id"), name)

    def approve(self, number, expected_head, intent_key):
        """GitHub's verdict is the App's check; there is no bot review to give."""
        head = expected_head or self.pr_state(int(number)).head_sha
        return self.post_check(head, CHECK_NAME, "success",
                               "the bar approved %s" % (intent_key or ""),
                               intent_key)

    def revoke_approval(self, number, intent_key):
        head = self.pr_state(int(number)).head_sha
        return self.post_check(head, CHECK_NAME, "neutral",
                               "the bar withdrew its verdict %s"
                               % (intent_key or ""), intent_key)

    def lookup_by_key(self, intent_key):
        key = _text(intent_key, "lookup_by_key", "intent_key")
        body = self.json("GET", "/search/issues?q=repo:%s+%s"
                         % (self.repo, quote('"%s"' % key)),
                         call="lookup_by_key")
        items = body.get("items") or ()
        if not items:
            _refuse("lookup_by_key", ifc.KEY_LOOKUP_MISSING, key)
        first = items[0]
        return ifc.Found(key=key, remote_id=str(first.get("number")),
                         kind="pull" if first.get("pull_request") else "issue")

    def list_prs(self, base_ref):
        base_ref = _text(base_ref, "list_prs", "base_ref")
        body = self.json("GET", self._path("/pulls?state=open&base=%s"
                                           % quote(base_ref)),
                         call="list_prs")
        return [self.pr_state(int(one["number"])) for one in body or ()
                if isinstance(one, dict) and one.get("number")]

    def read_pr_comments(self, number):
        body = self.json("GET", self._path("/issues/%d/comments" % int(number)),
                         call="read_pr_comments")
        return [ifc.Comment(comment_id=str(one.get("id")),
                            author_id=((one.get("user") or {}).get("login")) or "",
                            at=str(one.get("created_at") or ""),
                            body=one.get("body"))
                for one in body or () if isinstance(one, dict)]

    def required_checks(self, ref):
        ref = _text(ref, "required_checks", "ref")
        body = self.json("GET", self._path("/branches/%s/protection" % _branch(ref)),
                         call="required_checks")
        required = ((body.get("required_status_checks") or {}).get("contexts")) or ()
        return tuple(str(one) for one in required)

    SPECIMEN = {
        "no_direct_push": ("enforce_admins",),
        "required_approvals": ("required_pull_request_reviews",),
        "required_checks": ("required_status_checks",),
        "no_force_push": ("allow_force_pushes",),
        "no_deletion": ("allow_deletions",),
    }

    def read_settings(self, ref):
        ref = _text(ref, "read_settings", "ref")
        try:
            body = self.json("GET", self._path("/branches/%s/protection" % _branch(ref)),
                             call="read_settings")
        except ifc.InterfaceRefused as exc:
            if exc.code == ifc.ADAPTER_UNKNOWN:
                return [ifc.SettingView(name, "unknown", None)
                        for name in self.SPECIMEN]
            raise
        out = []
        out.append(ifc.SettingView(
            "no_direct_push",
            "present" if body.get("enforce_admins") else "absent",
            "admins included" if body.get("enforce_admins") else "admins exempt"))
        reviews = body.get("required_pull_request_reviews")
        if not reviews:
            out.append(ifc.SettingView("required_approvals", "absent", "0"))
        else:
            count = reviews.get("required_approving_review_count")
            out.append(ifc.SettingView(
                "required_approvals", "present", "required: %s" % count))
        checks = body.get("required_status_checks")
        if not checks:
            out.append(ifc.SettingView("required_checks", "absent", "none"))
        else:
            contexts = checks.get("contexts") or ()
            out.append(ifc.SettingView(
                "required_checks",
                "present" if checks.get("strict") or contexts else "absent",
                "strict: %s; required: %s" % (bool(checks.get("strict")),
                                              len(contexts))))
        out.append(ifc.SettingView(
            "no_force_push",
            "absent" if body.get("allow_force_pushes", {}).get("enabled")
            else "present", None))
        out.append(ifc.SettingView(
            "no_deletion",
            "absent" if body.get("allow_deletions", {}).get("enabled")
            else "present", None))
        return out

    def runs_for_commit(self, repo, sha):
        sha = _text(sha, "runs_for_commit", "sha")
        body = self.json("GET", self._path("/actions/runs?head_sha=%s" % quote(sha)),
                         call="runs_for_commit")
        out = []
        for one in ((body.get("workflow_runs")) or ()):
            if not isinstance(one, dict):
                continue
            out.append(self._run_view(one.get("id"), one.get("head_sha"),
                                      RUN_STATUS.get(str(one.get("conclusion")
                                                        or one.get("status")), ""),
                                      (), one.get("run_started_at")))
        return out

    def read_run(self, run_id):
        run_id = _text(run_id, "read_run", "run_id")
        body = self.json("GET", self._path("/actions/runs/%s" % quote(run_id)),
                         call="read_run")
        jobs = self.json("GET", self._path("/actions/runs/%s/jobs" % quote(run_id)),
                         call="read_run")
        names = []
        for one in ((jobs.get("jobs")) if isinstance(jobs, dict) else ()) or ():
            if not isinstance(one, dict):
                continue
            state = JOB_STATE.get(str(one.get("conclusion") or one.get("status")),
                                  "")
            names.append("%s:%s" % (one.get("name"), state) if state
                         else str(one.get("name")))
        return self._run_view(body.get("id") or run_id, body.get("head_sha"),
                              RUN_STATUS.get(str(body.get("conclusion")
                                                 or body.get("status")), ""),
                              names, body.get("run_started_at"))

    def validate_delivery(self, repo, number, expected):
        if expected is None:
            _refuse("validate_delivery", ifc.ARGUMENT_MISSING, "expected")
        state = self.pr_state(int(number))
        if getattr(expected, "remote_id", None) and \
                state.head_sha != getattr(expected, "read_back", state.head_sha):
            return ifc.Delivery(state.state, expected.key, expected.remote_id,
                                state.head_sha, "the head is not the one written")
        return ifc.Delivery(state.state, getattr(expected, "key", None),
                            getattr(expected, "remote_id", None), state.head_sha)


# ---------------------------------------------------------------------------
# Bitbucket: the target repos' host. Approvals are real reviews there, so the
# governor approves as its own account, and a merge is pinned to head and base.
# ---------------------------------------------------------------------------
class BitbucketHost(RestHost):
    FAMILY = "Bitbucket"
    API = "https://api.bitbucket.org"
    ROOT = "https://api.bitbucket.org/2.0/repositories"

    def __init__(self, transport, repo, **kwargs):
        kwargs.setdefault("base_url", "%s/%s" % (self.ROOT, repo))
        super().__init__(transport, repo, **kwargs)
        self.api = "%s/%s" % (self.ROOT, repo)

    def read_head(self, ref):
        ref = _text(ref, "read_head", "ref")
        body = self.json("GET", "%s/refs/branches/%s" % (self.api, _branch(ref)),
                         call="read_head")
        return ((body.get("target") or {}).get("hash")) or _refuse(
            "read_head", ifc.ADAPTER_UNKNOWN, "the ref names no commit")

    def _listing(self, rev):  # noqa: D401 - kept for a caller that asked
        """The recursive listing, left for a caller that needs paths; no tree."""
        out, url = [], "%s/src/%s/?pagelen=100&max_depth=100" % (self.api,
                                                                quote(rev))
        while url:
            body = self.json("GET", url, call="tree_of")
            for one in body.get("values") or ():
                if isinstance(one, dict) and one.get("type") != "commit_file":
                    continue
                out.append("%s\0%s" % (one.get("path") or "",
                                       one.get("size") if one.get("size") is not None
                                       else ""))
            url = body.get("next")
        return out

    def tree_of(self, rev):
        rev = _text(rev, "tree_of", "rev")
        raise NotImplementedRefusal("tree_of")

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
        pages = 0
        while url:
            pages += 1
            if pages > 50:
                return SameTree(None, "the diffstat did not end in 50 pages")
            try:
                body = self.json("GET", url, call="same_tree")
            except RateLimited as exc:
                return SameTree(None, "429 after %s: not shown" % exc.retry_after)
            except ifc.InterfaceRefused as exc:
                return SameTree(None, "the host answered %s: not shown"
                                % exc.code)
            except Exception as exc:               # noqa: BLE001 - not shown
                return SameTree(None, "the answer did not come (%s): not shown"
                                % type(exc).__name__)
            values = body.get("values") if isinstance(body, dict) else None
            if values is None:
                return SameTree(None, "the answer carries no values: not shown")
            if values:
                return SameTree(False, "the diffstat names a change")
            url = body.get("next")
        return SameTree(True, "")

    def read_blob(self, rev, path):
        rev = _text(rev, "read_blob", "rev")
        path = _text(path, "read_blob", "path")
        answer = self.call("GET", "%s/src/%s/%s" % (self.api, quote(rev),
                                                    quote(path)),
                           accept="*/*", call="read_blob")
        return getattr(answer, "body", b"") or b""

    def compare(self, base_ref, head_ref):
        base_ref = _text(base_ref, "compare", "base_ref")
        head_ref = _text(head_ref, "compare", "head_ref")
        ahead = self.json("GET", "%s/commits?include=%s&exclude=%s&pagelen=1"
                          % (self.api, quote(head_ref), quote(base_ref)),
                          call="compare")
        behind = self.json("GET", "%s/commits?include=%s&exclude=%s&pagelen=1"
                           % (self.api, quote(base_ref), quote(head_ref)),
                           call="compare")
        ahead_n = int(ahead.get("size") or len(ahead.get("values") or ()))
        behind_n = int(behind.get("size") or len(behind.get("values") or ()))
        return ifc.Compare(base_ref, head_ref, up_to_date=behind_n == 0,
                           ahead=ahead_n, behind=behind_n)

    def create_branch(self, name, rev, intent_key):
        if not intent_key:
            _refuse("create_branch", ifc.INTENT_KEY_REQUIRED)
        body = self.json("POST", "%s/refs/branches" % self.api,
                         {"name": _text(name, "create_branch", "name"),
                          "target": {"hash": _text(rev, "create_branch", "rev")}},
                         call="create_branch")
        return ifc.RefWrite(name, ((body.get("target") or {}).get("hash")) or rev,
                            True, intent_key)

    def update_branch(self, name, rev, expected_sha, intent_key):
        if not intent_key:
            _refuse("update_branch", ifc.INTENT_KEY_REQUIRED)
        now = self.read_head(name)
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
                            "description": body or "",
                            "source": {"branch": {"name": _text(head_ref, "open_pr", "head_ref")}},
                            "destination": {"branch": {"name": _text(base_ref, "open_pr", "base_ref")}},
                            "close_source_branch": False},
                           call="open_pr")
        return int(answer.get("id") or 0)

    def pr_state(self, number):
        if not isinstance(number, int) or number <= 0:
            _refuse("pr_state", ifc.ARGUMENT_MISSING, "number")
        body = self.json("GET", "%s/pullrequests/%d" % (self.api, number),
                         call="pr_state")
        approvals, checks = [], []
        for one in body.get("participants") or ():
            if not isinstance(one, dict):
                continue
            login = ((one.get("user") or {}).get("nickname")
                     or (one.get("user") or {}).get("uuid") or "")
            if one.get("approved") and login:
                approvals.append(str(login))
            if one.get("state") in ("changes_requested",):
                checks.append("changes_requested:%s" % login)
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
            head_sha=(((body.get("source") or {}).get("commit") or {}).get("hash")) or "",
            base_ref=((body.get("destination") or {}).get("branch") or {}).get("name") or "",
            base_sha=(((body.get("destination") or {}).get("commit") or {}).get("hash")) or "",
            author_id=((body.get("author") or {}).get("nickname")) or "",
            state=str(body.get("state") or ""),
            mergeable=None if mergeable is None else bool(mergeable),
            merge_sha=(((body.get("merge_commit") or {}).get("hash"))),
            approvals=tuple(approvals), checks=tuple(checks))

    def merge(self, number, expected_head, expected_base, message, intent_key):
        if not intent_key:
            _refuse("merge", ifc.INTENT_KEY_REQUIRED)
        state = self.pr_state(int(number))
        if expected_base and state.base_sha != expected_base:
            _refuse("merge", ifc.BASE_MOVED,
                    "the base is %s, not %s" % (state.base_sha[:12],
                                                expected_base[:12]))
        if expected_head and state.head_sha != expected_head:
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
        if state not in CHECK_STATES:
            _refuse("post_check", ifc.REQUEST_INVALID, "state %r" % (state,))
        kept = {"success": "SUCCESSFUL", "failure": "FAILED",
                "pending": "INPROGRESS", "neutral": "STOPPED"}[state]
        self.json("POST", "%s/commit/%s/statuses" % (self.api, quote(sha)),
                  {"key": name or CHECK_NAME, "state": kept,
                   "name": name or CHECK_NAME, "description": (summary or "")[:255]},
                  call="post_check")
        return self._delivery("posted", intent_key, sha, name)

    def approve(self, number, expected_head, intent_key):
        if not intent_key:
            _refuse("approve", ifc.INTENT_KEY_REQUIRED)
        state = self.pr_state(int(number))
        if expected_head and state.head_sha != expected_head:
            _refuse("approve", ifc.HEAD_MOVED,
                    "the head is %s, not %s" % (state.head_sha[:12],
                                                expected_head[:12]))
        self.json("POST", "%s/pullrequests/%d/approve" % (self.api, int(number)),
                  {}, call="approve")
        again = self.pr_state(int(number))
        if expected_head and again.head_sha != expected_head:
            try:
                self.revoke_approval(int(number), intent_key)
            except ifc.InterfaceRefused:
                pass
            _refuse("approve", ifc.HEAD_MOVED,
                    "the head moved to %s after the approval" % again.head_sha[:12])
        return self._delivery("approved", intent_key, state.head_sha, again.head_sha)

    def revoke_approval(self, number, intent_key):
        self.json("DELETE", "%s/pullrequests/%d/approve" % (self.api, int(number)),
                  None, call="revoke_approval")
        return self._delivery("revoked", intent_key, number)

    def lookup_by_key(self, intent_key):
        key = _text(intent_key, "lookup_by_key", "intent_key")
        body = self.json("GET", "%s/pullrequests?q=%s&pagelen=10"
                         % (self.api, quote('description ~ "%s"' % key)),
                         call="lookup_by_key")
        values = body.get("values") or ()
        if not values:
            _refuse("lookup_by_key", ifc.KEY_LOOKUP_MISSING, key)
        return ifc.Found(key=key, remote_id=str(values[0].get("id")), kind="pull")

    def list_prs(self, base_ref):
        base_ref = _text(base_ref, "list_prs", "base_ref")
        body = self.json("GET", "%s/pullrequests?state=OPEN&pagelen=50" % self.api,
                         call="list_prs")
        out = []
        for one in body.get("values") or ():
            if not isinstance(one, dict):
                continue
            target = ((one.get("destination") or {}).get("branch") or {}).get("name")
            if target == base_ref and one.get("id"):
                out.append(self.pr_state(int(one["id"])))
        return out

    def read_pr_comments(self, number):
        body = self.json("GET", "%s/pullrequests/%d/comments" % (self.api,
                                                                 int(number)),
                         call="read_pr_comments")
        return [ifc.Comment(comment_id=str(one.get("id")),
                            author_id=((one.get("user") or {}).get("nickname")) or "",
                            at=str(one.get("created_on") or ""),
                            body=one.get("content", {}).get("raw")
                            if isinstance(one.get("content"), dict) else None)
                for one in body.get("values") or () if isinstance(one, dict)]

    def required_checks(self, ref):
        _text(ref, "required_checks", "ref")
        body = self.json("GET", "%s/branch-restrictions?pagelen=50" % self.api,
                         call="required_checks")
        out = []
        for one in body.get("values") or ():
            if not isinstance(one, dict):
                continue
            kind = str(one.get("kind") or "")
            if "status" in kind or "build" in kind:
                out.append(kind)
        return tuple(out)

    def read_settings(self, ref):
        ref = _text(ref, "read_settings", "ref")
        try:
            body = self.json("GET", "%s/branch-restrictions?pagelen=50" % self.api,
                             call="read_settings")
        except ifc.InterfaceRefused as exc:
            if exc.code == ifc.ADAPTER_UNKNOWN:
                return [ifc.SettingView(name, "unknown", None) for name in
                        ("no_direct_push", "required_approvals", "required_checks",
                         "no_force_push", "no_deletion", "governor_approval")]
            raise
        kinds = {}
        for one in body.get("values") or ():
            if not isinstance(one, dict):
                continue
            kind = str(one.get("kind") or "")
            branches = one.get("branches") or []
            names = []
            for entry in branches:
                if isinstance(entry, dict):
                    names.extend(str(v) for v in (entry.get("name") or "").split(",") if v)
            if not names or ref in names or ref.rstrip("*") in names:
                kinds[kind] = one
        out = []
        def stated(name, present_when, value):
            hit = [kind for kind in kinds if present_when(kind)]
            if hit:
                out.append(ifc.SettingView(name, "present", value(hit[0])))
            else:
                out.append(ifc.SettingView(name, "absent", value(None)))
        stated("no_direct_push", lambda k: "push" in k,
               lambda k: k or "none" if k else "none")
        owners_only = [one for one in kinds.values()
                       if "merge" in str(one.get("kind") or "")]
        if owners_only:
            users = owners_only[0].get("users") or []
            out.append(ifc.SettingView(
                "required_approvals", "present",
                "owner only: %d" % len(users) if users else "merge restricted"))
        else:
            out.append(ifc.SettingView("required_approvals", "absent", "0"))
        stated("required_checks", lambda k: "status" in k or "build" in k,
               lambda k: k or "none")
        stated("no_force_push", lambda k: "force" in k, lambda k: k or "none")
        stated("no_deletion", lambda k: "delete" in k, lambda k: k or "none")
        out.append(ifc.SettingView("governor_approval", "unknown", None))
        return out

    def runs_for_commit(self, repo, sha):
        sha = _text(sha, "runs_for_commit", "sha")
        body = self.json("GET", "%s/pipelines?target.commit.hash=%s&pagelen=20"
                         % (self.api, quote(sha)), call="runs_for_commit")
        out = []
        for one in body.get("values") or ():
            if not isinstance(one, dict):
                continue
            state = str(one.get("state") or "")
            status = {"COMPLETED": RUN_STATUS["completed"],
                      "IN_PROGRESS": "pending", "PENDING": "pending",
                      "STOPPED": "cancelled"}.get(state, "")
            out.append(self._run_view(one.get("uuid") or one.get("build_number"),
                                      sha, status, (),
                                      one.get("created_on")))
        return out

    def read_run(self, run_id):
        run_id = _text(run_id, "read_run", "run_id")
        body = self.json("GET", "%s/pipelines/%s" % (self.api, quote(run_id)),
                         call="read_run")
        steps = self.json("GET", "%s/pipelines/%s/steps?pagelen=50"
                          % (self.api, quote(run_id)), call="read_run")
        names = []
        for one in steps.get("values") or ():
            if not isinstance(one, dict):
                continue
            result = one.get("state") or {}
            result = result.get("result") if isinstance(result, dict) else None
            state = str((result or {}).get("name")
                        if isinstance(result, dict) else result or "").upper()
            mapped = {"SUCCESSFUL": "success", "FAILED": "failure",
                      "STOPPED": "cancelled"}.get(state, "")
            label = ((one.get("step") or {}).get("name")) or ""
            names.append("%s:%s" % (label, mapped) if mapped else label)
        status = {"COMPLETED": "success", "IN_PROGRESS": "pending",
                  "PENDING": "pending", "STOPPED": "cancelled"}.get(
                      str(body.get("state") or ""), "")
        sha = ((((body.get("target") or {}).get("commit") or {}).get("hash")))
        return self._run_view(body.get("uuid") or run_id, sha, status, names,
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
