#!/usr/bin/env python3
"""One platform, two dialects: a recorded code host for the frozen CodeHost suite.

The shapes come from the providers' published API documents (GitHub REST for
repos/refs/commits/pulls/checks/runs/contents/compare; Bitbucket Cloud 2.0 for
refs/commits/src/pullrequests/statuses/branch-restrictions/pipelines). Every
endpoint the two hosts in `bar/hosts.py` call is answered from **one** state;
any other path raises `Unrecorded`, so a test that needs a new endpoint fails
loudly here instead of reading a 404 as "the platform says no".

Invented data only: one base branch, one commit on top of it, one blob, two runs
of the head. `contract_seed()` declares exactly what the state holds, and both
dialects pass it through, so the suite's seeds are the platform's own words.

The file is reusable: `platform()` gives the state, `github(state)` and
`bitbucket(state)` give the transports, and a consumer that wants another
adapter wraps the same state.
"""
import json
import base64
import os
import re
import time
from urllib.parse import parse_qs, parse_qsl, unquote, urlencode, urlparse

BASE_BRANCH = "integration/s1"
REPO = "example/repo"
BASE_SHA = "a" * 40
HEAD_SHA = "b" * 40
RUN_ONE = "run-1"
RUN_TWO = "run-2"
APP = "svc-bvh-gov"
#: GitHub's numeric app id, as a check run and a bound required check state it.
APP_ID = 4711
#: Another app that can post a check of the same name, and its own id.
OTHER_APP = "other-ci"
OTHER_APP_ID = 4712
PATTERN = "release/*"
#: The platforms' own text limits, enforced so a silent cut cannot come back
#: (r18): a Bitbucket status's description, a Bitbucket commit comment's raw
#: text, and a GitHub check run's summary.
BITBUCKET_STATUS_TEXT = 255
BITBUCKET_COMMENT_TEXT = 65535
GITHUB_SUMMARY_TEXT = 65535
#: When the double's clock says a PR was created and merged (after a ticket
#: opened on the fixtures' NOW), so a merge is never older than its ticket.
CREATED_AT = "2026-12-25T00:00:00Z"
MERGED_AT = "2026-12-28T00:00:00Z"


class Unrecorded(AssertionError):
    """A path neither dialect records: a test's failure, never a platform 404."""


class Answer:
    def __init__(self, status, body=b"", headers=()):
        self.status = int(status)
        if isinstance(body, (dict, list)):
            body = json.dumps(body).encode("utf-8")
        elif isinstance(body, str):
            body = body.encode("utf-8")
        self.body = body or b""
        self._headers = dict(headers or ())

    def header(self, name):
        for key, value in self._headers.items():
            if key.lower() == name.lower():
                return value
        return None


SETTING_NAMES = ("pr_only", "no_direct_push", "owner_only_merge",
                 "required_checks", "governor_approval",
                 "no_force_push", "no_deletion")
GOVERNOR_CHECK = "governor-bar"
#: GitHub's own default page size for these listings, and the cap it states.
PAGE_DEFAULT = 30
PAGE_MAX = 100


def page_of(rows, parsed):
    """One page of a listing, and the `Link` header that names the next.

    GitHub wraps a listing in an object (`check_runs`, `workflow_runs`, `jobs`)
    and states the next page in the **header**, never in the body; a listing
    long enough for two pages is how our own reader lost one (finding 1). The
    `total_count` a wrapped answer states is the whole listing's, so a reader
    that stops early can see it read less than the platform holds.
    """
    query = parse_qs(parsed.query)
    try:
        per = int((query.get("per_page") or [PAGE_DEFAULT])[0])
        page = int((query.get("page") or ["1"])[0])
    except ValueError:
        per, page = PAGE_DEFAULT, 1
    per = max(1, min(per, PAGE_MAX))
    page = max(1, page)
    start = (page - 1) * per
    here = list(rows[start:start + per])
    headers = ()
    if start + per < len(rows):
        rest = dict(parse_qsl(parsed.query, keep_blank_values=True))
        rest["per_page"] = str(per)
        rest["page"] = str(page + 1)
        target = "%s://%s%s" % (parsed.scheme, parsed.netloc, parsed.path)
        headers = (("Link", '<%s?%s>; rel="next"' % (target, urlencode(rest))),)
    return here, headers


class Platform:
    """The state one test's platform holds, with the seed that describes it."""

    def __init__(self, present=None):
        self.repo = REPO
        #: The approval count a rule states (GitHub's review count, Bitbucket's
        #: `require_approvals_to_merge`): ONE unless a test needs more.
        self.approvals_required = 1
        self.branches = {BASE_BRANCH: BASE_SHA, "main": BASE_SHA}
        self.commits = {
            BASE_SHA: {"tree": "tree-base", "message": "base", "parents": []},
            HEAD_SHA: {"tree": "tree-head", "message": "one change",
                       "parents": [BASE_SHA]},
        }
        self.trees = {
            "tree-base": {"README.md": "blob-base"},
            "tree-head": {"README.md": "blob-head", "src.py": "blob-src"},
        }
        self.blobs = {"blob-base": b"the base\n", "blob-head": b"the change\n",
                      "blob-src": b"print('ok')\n"}
        self.prs = {}
        self.reviews = {}
        self.comments = {}
        self.commit_comments = {}
        self.checks = {}
        self.statuses = {}
        # A rightly configured repository: every CFG-2 name present on main and
        # on the base branch; the pattern states nothing. Tests drop one name at
        # a time (`present={BASE_BRANCH: {...} - {"no_deletion"}}`).
        self.present = dict(present or {BASE_BRANCH: set(SETTING_NAMES),
                                        "main": set(SETTING_NAMES),
                                        PATTERN: set()})
        self.runs = {
            RUN_ONE: {"sha": HEAD_SHA, "status": "completed",
                      "conclusion": "success", "started_at": "2026-12-24T10:00:00Z",
                      "jobs": [{"name": "suites", "conclusion": "success"}]},
            RUN_TWO: {"sha": HEAD_SHA, "status": "completed",
                      "conclusion": "failure", "started_at": "2026-12-24T11:00:00Z",
                      "jobs": [{"name": "suites", "conclusion": "failure"}]},
        }
        self.next_pr = 1
        self.next_check = 900
        self.next_comment = 90
        self.next_ruleset = 100
        self.rulesets = {}
        #: The instants this platform's **own** writes state, in order, when a
        #: test needs a shape GitHub really sends and the fixture's plain `Z`
        #: omits: fractional seconds (`.500Z`) and an offset (`-05:00`). Each
        #: write takes the next one; an empty list keeps the fixture's stamps.
        self.stamps = []
        #: Bitbucket states a **shortened** commit hash on a pull request (12
        #: characters). A test that needs the real shape sets this; the full
        #: hash is still on `GET /commit/{short}`, as the platform states it.
        self.short_hashes = False
        #: The answer `DELETE /pullrequests/{id}/approve` gives. A test that
        #: needs a withdrawal the platform **refused** sets 500: the approval
        #: stays live, as it does when the service is down.
        self.delete_status = 204
        #: What `/compare` lists, when a test needs a diff wider than one page
        #: of the platform's answer (its cap is 300 files, and it states no
        #: count -- there is no `files_count` field in the real shape).
        self.compare_files = None
        #: The poster a GitHub commit status states, when a test seeds one under
        #: a name a check run already carries.
        self.status_creator = {"id": 999, "login": "ci-bot"}
        #: The app a required check is bound to on this repository, as a ruleset
        #: states it (`app_id`). None: the rule names the context alone, and any
        #: app's green check of that name satisfies it. The harness repository
        #: binds it, so a test that seeds that rule sets this.
        self.required_app = None
        #: The app the caller posts as: a token belongs to one app on GitHub.
        self.posting_app = APP
        self.app_ids = {APP: APP_ID, OTHER_APP: OTHER_APP_ID}
        #: Whether the caller may see a ruleset's bypass list (GitHub states it
        #: only to a caller allowed to see it; a test can hide it).
        self.bypass_visible = True
        #: Bitbucket's default reviewers, as the platform names them.
        self.owner = "owner"
        #: The display name beside the owner's stable id, as a restriction states
        #: both: the id is the account, the nickname is only what a person sees.
        self.owner_nickname = "owner-nick"
        self.default_reviewers = [{"account_id": APP, "nickname": "gov"}]
        self.calls = []

    # -- what the platform states, in each dialect's own shapes -------------
    def rules_for(self, ref):
        """GitHub's branch rules for one ref, in the documented shape.

        A branch rule carries `type`, `parameters`, `ruleset_id` and `source` —
        **no** `bypass_actors`; those are the ruleset's, read by id (`rulesets`).
        """
        here = self.present.get(ref, set())
        rules = []
        if "pr_only" in here:
            self.next_ruleset += 1
            rid = self.next_ruleset
            self.rulesets[rid] = {"id": rid, "name": "pr-%d" % rid,
                                  "bypass_actors": [] if "no_direct_push" in here
                                  else [{"actor_type": "Team", "actor_id": 9}]}
            rules.append({"type": "pull_request", "ruleset_id": rid,
                          "source": "repo",
                          "parameters": {"required_approving_review_count":
                                         self.approvals_required}})
        if "owner_only_merge" in here:
            self.next_ruleset += 1
            rid = self.next_ruleset
            self.rulesets[rid] = {"id": rid, "name": "merge-%d" % rid,
                                  "bypass_actors": [
                                      {"actor_type": "OrganizationAdmin",
                                       "actor_id": 1}]}
            rules.append({"type": "update", "ruleset_id": rid, "source": "repo",
                          "parameters": {"update_allows_fetch_and_merge": True}})
        if "required_checks" in here or "governor_approval" in here:
            contexts = []
            if "required_checks" in here:
                contexts.append({"context": "suites"})
            if "governor_approval" in here:
                context = {"context": GOVERNOR_CHECK}
                if self.required_app is not None:
                    # the harness repository binds this context to the App that
                    # writes it: another app's green check of the same name is
                    # not the required check
                    context["app_id"] = self.required_app
                contexts.append(context)
            rules.append({"type": "required_status_checks", "source": "repo",
                          "parameters": {"required_status_checks": contexts}})
        if "no_deletion" in here:
            rules.append({"type": "deletion", "source": "repo"})
        if "no_force_push" in here:
            rules.append({"type": "non_fast_forward", "source": "repo"})
        return rules

    def restrictions_for(self, ref):
        """Bitbucket's branch restrictions, from the same names."""
        here = self.present.get(ref, set())
        rows = []

        def add(kind, **extra):
            row = {"kind": kind, "pattern": ref,
                   "branch_match_kind": "glob" if "*" in ref else "exact"}
            row.update(extra)
            rows.append(row)

        if "no_direct_push" in here:
            add("push", users=[], groups=[])
        elif "pr_only" in here:
            add("push", users=[{"nickname": "agent"}, {"nickname": "owner"}])
        if "owner_only_merge" in here:
            # the platform names an account by its stable id **beside** the
            # nickname it shows; a reader that matches the nickname is reading
            # the display name, not the account (finding 17)
            add("restrict_merges", users=[{"account_id": self.owner,
                                           "nickname": self.owner_nickname}])
        if "required_checks" in here:
            add("require_passing_builds_to_merge", value=1)
        if "required_approvals" in here:
            add("require_approvals_to_merge", value=self.approvals_required)
        if "governor_approval" in here:
            # the restriction that requires default reviewers; who they are is
            # the repository's list (`default_reviewers`), read separately
            add("require_default_reviewer_approvals_to_merge", value=1)
        if "no_deletion" in here:
            add("delete")
        if "no_force_push" in here:
            add("force")
        return rows

    def reviewers_for(self):
        """Bitbucket's default reviewers: the governor's own account, if named."""
        return self.default_reviewers

    # -- the fixture's own words -------------------------------------------
    def contract_seed(self):
        def declared(ref):
            here = self.present.get(ref, set())
            return {name: ("present" if name in here else "absent")
                    for name in SETTING_NAMES}
        return {"base_ref": BASE_BRANCH, "repo": REPO,
                "head_sha": HEAD_SHA, "base_sha": BASE_SHA,
                "blob_path": "README.md", "run_id": RUN_ONE,
                "run_ids": [RUN_ONE, RUN_TWO], "run_commit": HEAD_SHA,
                "host_settings": {BASE_BRANCH: declared(BASE_BRANCH),
                                  "main": declared("main")},
                "host_patterns": {PATTERN: declared(PATTERN)},
                "count_settings": ("required_approvals",),
                "settle_seconds": 0}

    # -- the state's own moves ---------------------------------------------
    def stamp_of(self, fallback):
        """The instant this write states: a recorded one, else the fixture's."""
        return self.stamps.pop(0) if self.stamps else fallback

    def required_checks_unsatisfied(self, number):
        """The required contexts the head does not satisfy, as GitHub merges.

        Only a context **bound to an app** (`app_id` on the rule) is judged here:
        then a completed green check run **of that app** is the only thing that
        satisfies it, which is the harness repository's rule and the one this
        double answers for. An unbound context is left to the state's own answer
        (`mergeable`): the frozen contract suite merges a pull request of a
        repository whose rules name contexts with no app, and re-deriving that
        answer would make this double refuse a merge the fixture itself states.
        """
        pr = self.prs[int(number)]
        contexts = []
        for rule in self.rules_for(pr["base_ref"]):
            if rule.get("type") != "required_status_checks":
                continue
            contexts.extend((rule.get("parameters") or {}).get(
                "required_status_checks") or ())
        head = pr["head"]
        runs = [one for one in self.checks.get(head, [])
                if one.get("status") == "completed"
                and str(one.get("conclusion")) in ("success", "neutral",
                                                   "skipped")]
        missing = []
        for context in contexts:
            name = str(context.get("context") or "")
            bound = context.get("app_id")
            if bound is None:
                continue
            if not any(one.get("name") == name
                       and (one.get("app") or {}).get("id") == bound
                       for one in runs):
                missing.append(name)
        return missing

    def mergeable_of(self, number):
        """What GitHub's `mergeable` says: the flag and the branch's rule."""
        pr = self.prs[int(number)]
        return bool(pr["mergeable"]
                    and not self.required_checks_unsatisfied(number))

    def merges_cleanly(self, number):
        pr = self.prs[int(number)]
        return (pr["state"] == "open" and self.mergeable_of(number)
                and pr["head"] in self.commits and pr["base"] in self.commits)

    def merge_now(self, number, merged_at=MERGED_AT):
        pr = self.prs[int(number)]
        self.prs[int(number)] = dict(pr, state="merged", merge_sha=pr["head"],
                                     merged_at=merged_at,
                                     updated_at=merged_at)
        # the merge commit is the head (a fast-forward): its **own** date is the
        # merge's exact time, which Bitbucket states on the commit resource
        if pr["head"] in self.commits:
            self.commits[pr["head"]]["date"] = merged_at
        self.branches[pr["base_ref"]] = pr["head"]
        return pr["head"]

    def touch(self, number, when):
        """The request moved again without a new merge: a fresh comment (MRG-3).

        The listing's `updated` order puts it on top, while its merge time is
        still the old one — the shape that made a walk ending on the merge time
        miss every newer merge behind it.
        """
        one = self.prs[int(number)]
        self.prs[int(number)] = dict(one, updated_at=when)
        return one

    def add_pr(self, head_ref, base_ref, title, body):
        number = self.next_pr
        self.next_pr += 1
        self.prs[number] = {"number": number, "head_ref": head_ref,
                            "base_ref": base_ref, "head": self.branches[head_ref],
                            "base": self.branches[base_ref], "title": title,
                            "body": body, "state": "open", "mergeable": True,
                            "merge_sha": None, "merged_at": None,
                            "created_on": CREATED_AT, "author": {"id": 11,
                                                                  "login": "agent-bot"}}
        self.reviews[number] = []
        self.comments[number] = []
        return number


# ---------------------------------------------------------------------------
# GitHub's dialect: the documented paths and shapes of the REST API.
# ---------------------------------------------------------------------------
class GitHub:
    API = "https://api.github.com"

    def __init__(self, state):
        self.state = state
        self.contract_seed = state.contract_seed

    def __call__(self, method, url, headers, payload):
        self.state.calls.append((method, url))
        body = json.loads(payload) if payload else {}
        path = unquote(urlparse(url).path)
        query = urlparse(url).query
        s = self.state
        root = "/repos/%s" % s.repo

        if method == "GET" and path == "/user":
            # the caller's own account: the one this token writes as (a pull
            # request's author in this fixture is the same account)
            return Answer(200, {"id": 11, "login": "agent-bot"})
        if method == "GET" and path == "/search/issues":
            wanted = re.search(r"%22([^&]+?)%22", query)
            key = unquote(wanted.group(1)) if wanted else ""
            items = [{"number": one["number"], "title": one["title"],
                      "body": one["body"], "pull_request": {"url": "x"}}
                     for one in s.prs.values()
                     if key and key in ("%s\n%s" % (one["title"], one["body"]))]
            return Answer(200, {"items": items})
        if not path.startswith(root):
            raise Unrecorded("%s %s" % (method, url))
        tail = path[len(root):]

        if method == "GET" and tail.startswith("/git/ref/heads/"):
            name = tail[len("/git/ref/heads/"):]
            if name not in s.branches:
                return Answer(404, {"message": "Not Found"})
            return Answer(200, {"object": {"sha": s.branches[name]}})
        if method == "GET" and tail.startswith("/git/commits/"):
            sha = resolve(s, tail[len("/git/commits/"):])
            one = s.commits.get(sha)
            if one is None:
                return Answer(404, {"message": "Not Found"})
            return Answer(200, {"sha": sha, "tree": {"sha": one["tree"]},
                                "commit": {"message": one["message"]}})
        if method == "POST" and tail == "/git/refs":
            name = str(body.get("ref") or "").replace("refs/heads/", "")
            if name in s.branches:
                return Answer(422, {"message": "Reference already exists"})
            sha = str(body.get("sha") or "")
            if sha not in s.commits:
                return Answer(422, {"message": "Object does not exist"})
            s.branches[name] = sha
            return Answer(201, {"ref": "refs/heads/%s" % name,
                                "object": {"sha": sha}})
        if method == "PATCH" and tail.startswith("/git/refs/heads/"):
            name = tail[len("/git/refs/heads/"):]
            if name not in s.branches:
                return Answer(404, {"message": "Not Found"})
            sha = str(body.get("sha") or "")
            if sha not in s.commits:
                return Answer(422, {"message": "Object does not exist"})
            s.branches[name] = sha
            return Answer(200, {"object": {"sha": sha}})
        if method == "GET" and tail == "/commits":
            asked = parse_qs(query)
            path = (asked.get("path") or [""])[0]
            rev = (asked.get("sha") or [BASE_BRANCH])[0]
            if path:
                sha = s.branches.get(rev) or resolve(s, rev)
                rows = [{"sha": one,
                         "commit": {"message": s.commits[one]["message"]},
                         "parents": [{"sha": parent} for parent in
                                     s.commits[one].get("parents") or ()]}
                        for one in _touching(s, sha, path)]
                here, headers = page_of(rows, urlparse(url))
                return Answer(200, here, headers)
        if method == "GET" and tail == "/pulls":
            base = re.search(r"base=([^&]+)", query)
            base = unquote(base.group(1)) if base else None
            head = re.search(r"head=([^&]+)", query)
            head = unquote(head.group(1)) if head else None
            if head and ":" in head:
                head = head.split(":", 1)[1]
            state = re.search(r"state=([^&]+)", query)
            state = unquote(state.group(1)) if state else "open"
            rows = []
            for one in s.prs.values():
                if one["base_ref"] != base:
                    continue
                if head and one["head_ref"] != head:
                    continue
                if state == "open" and one["state"] != "open":
                    continue
                if state == "closed" and one["state"] == "open":
                    continue
                row = {"number": one["number"], "state": one["state"],
                       "merged": one["state"] == "merged",
                       "merged_at": one.get("merged_at"),
                       # the service's own order key: the last time this request
                       # moved (a merge or a comment), which `sort=updated` reads
                       "updated_at": (one.get("updated_at")
                                      or one.get("merged_at")
                                      or one.get("created_on"))}
                rows.append(row)
            if "sort=updated" in query:
                rows.sort(key=lambda row: str(row.get("updated_at") or ""),
                          reverse="direction=asc" not in query)
            return Answer(200, rows)
        if method == "POST" and tail == "/pulls":
            head_ref = str(body.get("head") or "")
            base_ref = str(body.get("base") or "")
            if head_ref not in s.branches or base_ref not in s.branches:
                return Answer(422, {"message": "Validation Failed"})
            if s.branches[head_ref] == s.branches[base_ref]:
                return Answer(422, {"message": "No commits between"})
            number = s.add_pr(head_ref, base_ref, str(body.get("title") or ""),
                              str(body.get("body") or ""))
            return Answer(201, {"number": number})
        if method == "GET" and re.fullmatch(r"/pulls/\d+", tail):
            one = s.prs.get(int(tail.split("/")[-1]))
            if one is None:
                return Answer(404, {"message": "Not Found"})
            merged = one["state"] == "merged"
            return Answer(200, {
                "number": one["number"], "state": one["state"].lower(),
                "title": one["title"], "body": one["body"],
                "merged": merged,
                "merged_at": "2026-12-24T12:00:00Z" if merged else None,
                "mergeable": s.mergeable_of(int(tail.split("/")[-1])),
                "head": {"ref": one["head_ref"], "sha": one["head"]},
                "base": {"ref": one["base_ref"], "sha": one["base"]},
                "user": one["author"],
                # GitHub states a **test merge** on an open pull request too:
                # the sha is there, and only `merged` says whether it landed
                "merge_commit_sha": (one["merge_sha"] if merged
                                     else "f" * 40)})
        if method == "PUT" and re.fullmatch(r"/pulls/\d+/merge", tail):
            number = int(tail.split("/")[2])
            one = s.prs.get(number)
            if one is None:
                return Answer(404, {"message": "Not Found"})
            if str(body.get("sha") or "") != one["head"]:
                return Answer(409, {"message": "Head branch was modified"})
            if one["state"] != "open":
                return Answer(405, {"message": "Pull Request is not mergeable"})
            unsatisfied = s.required_checks_unsatisfied(number)
            if unsatisfied:
                return Answer(405, {"message": "Required status check %r is "
                                               "expected" % unsatisfied[0]})
            sha = s.merge_now(number)
            return Answer(200, {"merged": True, "sha": sha})
        if method == "GET" and re.fullmatch(r"/pulls/\d+/reviews", tail):
            number = int(tail.split("/")[2])
            return Answer(200, s.reviews.get(number, []))
        if method == "POST" and tail == "/check-runs":
            summary = str((body.get("output") or {}).get("summary") or "")
            if len(summary) > GITHUB_SUMMARY_TEXT:
                # the real limit, enforced here: a run's summary takes 65535
                # characters, and a text that does not fit is fitted, never cut
                # (r18)
                return Answer(422, {"message": "summary is longer than %d "
                                               "characters"
                                               % GITHUB_SUMMARY_TEXT})
            sha = str(body.get("head_sha") or "")
            s.next_check += 1
            run = {"id": s.next_check, "name": body.get("name"),
                   "head_sha": sha, "status": "completed",
                   "conclusion": body.get("conclusion"),
                   "output": body.get("output") or {},
                   "app": {"slug": s.posting_app,
                           "id": s.app_ids.get(s.posting_app, 0)},
                   "started_at": s.stamp_of("2026-12-24T10:00:0%dZ"
                                            % (s.next_check % 10))}
            s.checks.setdefault(sha, []).append(run)
            return Answer(201, run)
        if method == "GET" and re.fullmatch(r"/commits/[^/]+/check-runs", tail):
            sha = tail.split("/")[2]
            rows = list(s.checks.get(sha, []))
            name = re.search(r"check_name=([^&]+)", query)
            if name:
                rows = [one for one in rows if one["name"] == unquote(name.group(1))]
            here, headers = page_of(rows, urlparse(url))
            return Answer(200, {"total_count": len(rows), "check_runs": here},
                          headers)
        if method == "GET" and re.fullmatch(r"/commits/[^/]+/statuses", tail):
            sha = tail.split("/")[2]
            # the platform's own order for a commit's statuses: newest first
            here, headers = page_of(list(reversed(s.statuses.get(sha, []))),
                                    urlparse(url))
            return Answer(200, here, headers)
        if method == "GET" and tail == "/search/issues":
            return Answer(200, {"items": []})
        if method == "GET" and re.fullmatch(r"/issues/\d+/comments", tail):
            return Answer(200, s.comments.get(int(tail.split("/")[2]), []))
        if method == "GET" and tail.startswith("/branches/") and tail.endswith("/protection"):
            ref = tail[len("/branches/"):-len("/protection")]
            if ref not in s.present:
                return Answer(404, {"message": "Branch not protected"})
            here = s.present.get(ref, set())
            body = {"required_pull_request_reviews":
                    {"required_approving_review_count": s.approvals_required}
                    if "required_approvals" in here else None,
                    "required_status_checks":
                    {"strict": False, "contexts": ["suites"]}
                    if "required_checks" in here else None,
                    "enforce_admins": {"enabled": True},
                    "allow_force_pushes": {"enabled": "no_force_push" not in here},
                    "allow_deletions": {"enabled": "no_deletion" not in here}}
            return Answer(200, body)
        if method == "GET" and tail.startswith("/rules/branches/"):
            ref = tail[len("/rules/branches/"):]
            return Answer(200, s.rules_for(ref))
        if method == "GET" and tail.startswith("/rulesets/"):
            rid = int(tail[len("/rulesets/"):] or 0)
            one = s.rulesets.get(rid)
            if one is None or not s.bypass_visible:
                return Answer(404, {"message": "Not Found"})
            return Answer(200, one)
        if method == "GET" and tail == "/actions/runs":
            sha = re.search(r"head_sha=([^&]+)", query)
            sha = sha.group(1) if sha else ""
            rows = [{"id": rid, "head_sha": one["sha"],
                     "status": one["status"], "conclusion": one["conclusion"],
                     "run_started_at": one["started_at"]}
                    for rid, one in s.runs.items() if one["sha"] == sha]
            here, headers = page_of(rows, urlparse(url))
            return Answer(200, {"total_count": len(rows), "workflow_runs": here},
                          headers)
        if method == "GET" and re.fullmatch(r"/actions/runs/[^/]+", tail):
            rid = tail.split("/")[3]
            one = s.runs.get(rid)
            if one is None:
                return Answer(404, {"message": "Not Found"})
            return Answer(200, {"id": rid, "head_sha": one["sha"],
                                "status": one["status"],
                                "conclusion": one["conclusion"],
                                "run_started_at": one["started_at"]})
        if method == "GET" and re.fullmatch(r"/actions/runs/[^/]+/jobs", tail):
            rid = tail.split("/")[3]
            one = s.runs.get(rid)
            if one is None:
                return Answer(404, {"message": "Not Found"})
            here, headers = page_of(list(one["jobs"]), urlparse(url))
            return Answer(200, {"total_count": len(one["jobs"]), "jobs": here},
                          headers)
        if method == "GET" and tail.startswith("/contents/"):
            rel = tail[len("/contents/"):]
            rev = re.search(r"ref=([^&]+)", query)
            rev = unquote(rev.group(1)) if rev else ""
            sha = s.branches.get(rev) or resolve(s, rev)
            tree = s.commits.get(sha or "", {}).get("tree")
            blob = s.trees.get(tree, {}).get(rel)
            if blob is None:
                return Answer(404, {"message": "Not Found"})
            return Answer(200, s.blobs[blob])
        if method == "GET" and tail.startswith("/compare/"):
            left, right = tail[len("/compare/"):].split("...")
            left_sha = s.branches.get(left, left)
            right_sha = s.branches.get(right, right)
            ahead, behind = _distance(s.commits, left_sha, right_sha)
            if s.compare_files is not None:
                files = [{"filename": rel, "status": "modified",
                          "additions": 1, "deletions": 0}
                         for rel in s.compare_files]
            else:
                files = _changed(s.commits, s.trees, left_sha, right_sha)
            # no `files_count`: the real answer states none, and a reader that
            # needs one is reading a field the platform does not send
            return Answer(200, {"status": "ahead" if ahead else "identical",
                                "ahead_by": ahead, "behind_by": behind,
                                "files": files, "commits": []})
        raise Unrecorded("%s %s" % (method, url))


# ---------------------------------------------------------------------------
# Bitbucket's dialect: the documented 2.0 paths and shapes.
# ---------------------------------------------------------------------------
class Bitbucket:
    API = "https://api.bitbucket.org/2.0/repositories/%s" % REPO

    def __init__(self, state):
        self.state = state
        self.contract_seed = state.contract_seed

    def __call__(self, method, url, headers, payload):
        self.state.calls.append((method, url))
        body = json.loads(payload) if payload else {}
        parsed = urlparse(url)
        path = unquote(parsed.path)
        s = self.state
        api = "/2.0/repositories/%s" % s.repo
        if path == "/2.0/user":
            # the account endpoint is the API's own root (documented path), not
            # the repository's: `hosts.BitbucketHost.identity` reads it there
            return Answer(200, {"uuid": "{me}", "account_id": "acc-gov",
                                "nickname": "gov"})
        if not path.startswith(api):
            raise Unrecorded("%s %s" % (method, url))
        tail = path[len(api):]
        if method == "GET" and tail.startswith("/refs/branches/"):
            name = tail[len("/refs/branches/"):]
            if name not in s.branches:
                return Answer(404, {"type": "error", "error": {}})
            return Answer(200, {"name": name,
                                "target": {"hash": s.branches[name]}})
        if method == "POST" and tail == "/refs/branches":
            name = str(body.get("name") or "")
            if name in s.branches:
                return Answer(409, {"type": "error", "error": {}})
            sha = str((body.get("target") or {}).get("hash") or "")
            if sha not in s.commits:
                return Answer(400, {"type": "error", "error": {}})
            s.branches[name] = sha
            return Answer(201, {"name": name, "target": {"hash": sha}})
        if method == "POST" and tail.startswith("/refs/branches/"):
            name = tail[len("/refs/branches/"):]
            sha = str((body.get("target") or {}).get("hash") or "")
            if name not in s.branches:
                return Answer(404, {"type": "error", "error": {}})
            s.branches[name] = sha
            return Answer(200, {"name": name, "target": {"hash": sha}})
        if method == "GET" and tail.startswith("/commit/") and \
                tail.count("/") == 2:
            sha = resolve(s, tail[len("/commit/"):])
            one = s.commits.get(sha)
            if one is None:
                return Answer(404, {"type": "error", "error": {}})
            return Answer(200, {"hash": sha, "message": one["message"],
                                "date": one.get("date") or CREATED_AT})
        if method == "GET" and tail.startswith("/commits/") and \
                tail.count("/") == 2 and "path=" in parsed.query:
            rev = tail[len("/commits/"):]
            sha = s.branches.get(rev) or resolve(s, rev)
            asked = parse_qs(parsed.query)
            path = (asked.get("path") or [""])[0]
            rows = [{"hash": one, "message": s.commits[one]["message"],
                     "parents": [{"hash": parent} for parent in
                                 s.commits[one].get("parents") or ()]}
                    for one in _touching(s, sha, path)]
            try:
                per = int((asked.get("pagelen") or [100])[0])
                page = int((asked.get("page") or ["1"])[0])
            except ValueError:
                per, page = 100, 1
            start = max(0, page - 1) * max(1, per)
            body = {"values": rows[start:start + max(1, per)],
                    "pagelen": max(1, per), "page": page}
            if start + max(1, per) < len(rows):
                rest = dict(parse_qsl(parsed.query, keep_blank_values=True))
                rest["page"] = str(page + 1)
                body["next"] = "%s?%s" % (api + tail, urlencode(rest))
            return Answer(200, body)
        if method == "GET" and tail.startswith("/src/"):
            # Bitbucket documents `/src/{commit}/{path}`: the first segment is a
            # commit (or a branch/tag whose name has no slash), and nothing
            # else. A ref carrying a slash cannot travel here — `/src/
            # integration/s2/README.md` names the commit `integration` — so a
            # client that holds a ref resolves it first (`/refs/branches/…`,
            # r47). The double states what the platform states, no more.
            rest = tail[len("/src/"):]
            rev, _, rel = rest.partition("/")
            sha = s.branches.get(rev) or resolve(s, rev)
            tree = s.commits.get(sha, {}).get("tree")
            blob = s.trees.get(tree, {}).get(rel)
            if blob is None:
                return Answer(404, {"type": "error", "error": {}})
            return Answer(200, s.blobs[blob])
        if method == "GET" and tail.startswith("/diffstat/"):
            pair = tail[len("/diffstat/"):]
            left, _, right = pair.partition("..")
            left_sha = s.branches.get(left, left)
            right_sha = s.branches.get(right, right)
            one = s.commits.get(left_sha, {}).get("tree")
            other = s.commits.get(right_sha, {}).get("tree")
            if one == other:
                return Answer(200, {"values": [], "size": 0})
            return Answer(200, {"size": 1, "values": [
                {"status": "modified", "old": {"path": "README.md"},
                 "new": {"path": "README.md"}}]})
        if method == "GET" and tail == "/commits":
            include = re.search(r"include=([^&]+)", parsed.query)
            exclude = re.search(r"exclude=([^&]+)", parsed.query)
            inc = unquote(include.group(1)) if include else ""
            exc = unquote(exclude.group(1)) if exclude else ""
            ahead, _behind = _distance(s.commits, s.branches.get(exc, exc),
                                       s.branches.get(inc, inc))
            return Answer(200, {"size": ahead, "values": []})
        if method == "GET" and tail == "/pullrequests":
            if "state=OPEN" in parsed.query:
                rows = [{"id": one["number"],
                         "destination": {"branch": {"name": one["base_ref"]}}}
                        for one in s.prs.values() if one["state"] == "open"]
                return Answer(200, {"values": rows})
            asked = re.search(r"q=([^&]+)", parsed.query)
            if asked:
                query_text = unquote(unquote(asked.group(1)))
                source = re.search(r'source\.branch\.name="([^"]+)"', query_text)
                dest = re.search(r'destination\.branch\.name="([^"]+)"', query_text)
                want = re.search(r'state="([^"]+)"', query_text)
                if not (source or dest or want):
                    # a **word** search, which is all Bitbucket Cloud offers for
                    # `lookup_by_key`: `description ~ "bvh:90"` asks for every
                    # pull request whose words carry the key
                    quoted = re.search(r'"([^"]+)"', query_text)
                    key = quoted.group(1) if quoted else ""
                    rows = [{"id": one["number"], "title": one["title"],
                             "description": one["body"]}
                            for one in s.prs.values()
                            if key and key in ("%s\n%s" % (one["title"],
                                                           one["body"]))]
                    return Answer(200, {"values": rows})
                rows = []
                for one in s.prs.values():
                    if source and one["head_ref"] != source.group(1):
                        continue
                    if dest and one["base_ref"] != dest.group(1):
                        continue
                    if want and one["state"].upper() != want.group(1).upper():
                        continue
                    rows.append({"id": one["number"],
                                 "updated_on": (one.get("updated_at")
                                                or one.get("touched_on")
                                                or one.get("merged_at")
                                                or one.get("created_on")),
                                 "destination": {"branch": {"name": one["base_ref"]}},
                                 "source": {"branch": {"name": one["head_ref"]}}})
                if "sort=-updated_on" in parsed.query:
                    # the service's own order: the last time each request moved
                    rows.sort(key=lambda row: str(row.get("updated_on") or ""),
                              reverse=True)
                return Answer(200, {"values": rows})
            wanted = re.search(r"%22([^&]+?)%22", parsed.query)
            key = unquote(wanted.group(1)) if wanted else ""
            rows = [{"id": one["number"], "title": one["title"],
                     "description": one["body"]}
                    for one in s.prs.values()
                    if key and key in ("%s\n%s" % (one["title"], one["body"]))]
            return Answer(200, {"values": rows})
        if method == "POST" and tail == "/pullrequests":
            head_ref = str(((body.get("source") or {}).get("branch") or {})
                           .get("name") or "")
            base_ref = str(((body.get("destination") or {}).get("branch") or {})
                           .get("name") or "")
            if head_ref not in s.branches or base_ref not in s.branches:
                return Answer(400, {"type": "error", "error": {}})
            if s.branches[head_ref] == s.branches[base_ref]:
                return Answer(400, {"type": "error", "error": {}})
            number = s.add_pr(head_ref, base_ref, str(body.get("title") or ""),
                              str(body.get("description") or ""))
            return Answer(201, {"id": number})
        if method == "GET" and re.fullmatch(r"/pullrequests/\d+", tail):
            one = s.prs.get(int(tail.split("/")[2]))
            if one is None:
                return Answer(404, {"type": "error", "error": {}})
            participants = []
            for review in s.reviews.get(one["number"], []):
                participants.append({"user": review["user"],
                                     "approved": review["state"] == "APPROVED",
                                     "state": "approved"
                                     if review["state"] == "APPROVED" else
                                     "changes_requested"})
            words = {"open": "OPEN", "merged": "MERGED",
                     "closed": "DECLINED", "superseded": "SUPERSEDED"}
            # the platform states a shortened hash here (12 characters) when a
            # test asks for its real shape; the full one is on the commit
            def named(sha):
                if not sha:
                    return sha
                return sha[:12] if s.short_hashes else sha
            return Answer(200, {
                "id": one["number"],
                "state": words.get(one["state"], one["state"].upper()),
                "author": {"account_id": "acc-gov", "nickname": "gov"},
                "source": {"branch": {"name": one["head_ref"]},
                           "commit": {"hash": named(one["head"])}},
                "destination": {"branch": {"name": one["base_ref"]},
                                "commit": {"hash": named(one["base"])}},
                "participants": participants,
                "created_on": one.get("created_on"),
                "updated_on": (one.get("updated_at")
                               or one.get("touched_on")
                               or one.get("merged_at")
                               or one.get("created_on")),
                "merge_commit": ({"hash": named(one["merge_sha"])}
                                 if one["merge_sha"] else None)})
        if method == "GET" and re.fullmatch(r"/pullrequests/\d+/merge", tail):
            one = s.prs.get(int(tail.split("/")[2]))
            return Answer(200, {"mergeable": bool(one and one["state"] == "open"
                                                  and one["mergeable"])})
        if method == "POST" and re.fullmatch(r"/pullrequests/\d+/merge", tail):
            one = s.prs.get(int(tail.split("/")[2]))
            if one is None or one["state"] != "open":
                return Answer(400, {"type": "error", "error": {}})
            sha = s.merge_now(one["number"])
            return Answer(200, {"merge_commit": {"hash": sha}})
        if method == "POST" and re.fullmatch(r"/pullrequests/\d+/approve", tail):
            number = int(tail.split("/")[2])
            s.next_comment += 1
            s.reviews.setdefault(number, []).append(
                {"state": "APPROVED", "commit_id": s.prs[number]["head"],
                 "submitted_at": "2026-12-24T10:00:00Z",
                 "user": {"account_id": "acc-gov", "nickname": "gov"}})
            return Answer(200, {})
        if method == "DELETE" and re.fullmatch(r"/pullrequests/\d+/approve", tail):
            number = int(tail.split("/")[2])
            if s.delete_status >= 400:
                # the platform refused the call: our approval stays live
                return Answer(s.delete_status, {"type": "error", "error": {
                    "message": "the service could not answer"}})
            s.reviews[number] = [one for one in s.reviews.get(number, [])
                                 if one["state"] != "APPROVED"]
            return Answer(204)
        if method == "GET" and re.fullmatch(r"/pullrequests/\d+/comments", tail):
            return Answer(200, {"values": s.comments.get(
                int(tail.split("/")[2]), [])})
        if method == "POST" and re.fullmatch(r"/commit/[^/]+/statuses", tail):
            sha = tail.split("/")[2]
            description = str(body.get("description") or "")
            if len(description) > BITBUCKET_STATUS_TEXT:
                # the real limit, enforced here: a status takes 255 characters,
                # and a longer text goes to a commit comment (r18)
                return Answer(400, {"type": "error", "error": {
                    "message": "description is longer than %d characters"
                               % BITBUCKET_STATUS_TEXT}})
            s.next_comment += 1
            row = {"key": body.get("key"), "state": body.get("state"),
                   "name": body.get("name"),
                   "description": description,
                   "created_on": s.stamp_of("2026-12-24T10:00:%02dZ"
                                            % (s.next_comment % 60)),
                   "creator": {"account_id": "acc-gov"}}
            s.statuses.setdefault(sha, []).append(row)
            return Answer(201, row)
        if method == "GET" and re.fullmatch(r"/commit/[^/]+/statuses", tail):
            sha = tail.split("/")[2]
            # newest first, as the platform lists them
            return Answer(200, {"values": list(reversed(s.statuses.get(sha, [])))})
        if method == "POST" and re.fullmatch(r"/commit/[^/]+/comments", tail):
            sha = tail.split("/")[2]
            content = body.get("content") or {}
            raw = str(content.get("raw") or "")
            if len(raw) > BITBUCKET_COMMENT_TEXT:
                # the real limit, enforced here: a comment takes 65535 characters
                return Answer(400, {"type": "error", "error": {
                    "message": "content is longer than %d characters"
                               % BITBUCKET_COMMENT_TEXT}})
            s.next_comment += 1
            row = {"id": s.next_comment, "content": {"raw": raw},
                   "user": {"account_id": "acc-gov", "nickname": "gov"},
                   "created_on": "2026-12-24T10:00:%02dZ" % (s.next_comment % 60)}
            s.commit_comments.setdefault(sha, []).append(row)
            return Answer(201, row)
        if method == "GET" and re.fullmatch(r"/commit/[^/]+/comments", tail):
            sha = tail.split("/")[2]
            return Answer(200, {"values": list(s.commit_comments.get(sha, []))})
        if method == "GET" and tail == "/branch-restrictions":
            rows = []
            for ref in s.present:
                rows.extend(s.restrictions_for(ref))
            return Answer(200, {"values": rows})
        if method == "GET" and tail == "/default-reviewers":
            if s.default_reviewers is None:
                return Answer(500, {"type": "error", "error": {}})
            return Answer(200, {"values": list(s.default_reviewers)})
        if method == "GET" and tail == "/pipelines":
            sha = re.search(r"target\.commit\.hash=([^&]+)", parsed.query)
            sha = sha.group(1) if sha else ""
            rows = [{"uuid": rid, "created_on": one["started_at"],
                     "state": {"name": "COMPLETED",
                               "result": {"name":
                                          "SUCCESSFUL" if one["conclusion"] ==
                                          "success" else "FAILED"}}}
                    for rid, one in s.runs.items() if one["sha"] == sha]
            return Answer(200, {"values": rows})
        if method == "GET" and re.fullmatch(r"/pipelines/[^/]+", tail):
            rid = tail.split("/")[2].strip("{}")
            one = s.runs.get(rid)
            if one is None:
                return Answer(404, {"type": "error", "error": {}})
            return Answer(200, {"uuid": rid,
                                "created_on": one["started_at"],
                                "target": {"commit": {"hash": one["sha"]}},
                                "state": {"name": "COMPLETED",
                                          "result": {"name":
                                                     "SUCCESSFUL"
                                                     if one["conclusion"] ==
                                                     "success" else "FAILED"}}})
        if method == "GET" and re.fullmatch(r"/pipelines/[^/]+/steps", tail):
            rid = tail.split("/")[2].strip("{}")
            one = s.runs.get(rid)
            if one is None:
                return Answer(404, {"type": "error", "error": {}})
            rows = [{"step": {"name": job["name"]},
                     "state": {"name": "COMPLETED",
                               "result": {"name": "SUCCESSFUL"
                                          if job["conclusion"] == "success"
                                          else "FAILED"}}}
                    for job in one["jobs"]]
            return Answer(200, {"values": rows})
        raise Unrecorded("%s %s" % (method, url))


_BB_KINDS = {"push": "no_direct_push", "delete": "no_deletion",
             "force": "no_force_push",
             "require_approvals_to_merge": "required_approvals",
             "require_passing_builds_to_merge": "required_checks"}


def _touching(state, start, path):
    """The commits reachable from `start` whose tree changed `path`, first first.

    The platforms list a path's history **newest first**; the fixture's
    histories are one line, so the walk from the tip is that order. A commit
    with no parent touched the path when it holds it.
    """
    rows = []
    seen, todo = set(), [start]
    while todo:
        sha = todo.pop(0)
        if sha in seen or sha not in state.commits:
            continue
        seen.add(sha)
        one = state.commits[sha]
        todo.extend(one.get("parents") or ())
        tree = state.trees.get(one.get("tree"), {})
        if path not in tree:
            continue
        parents = one.get("parents") or ()
        if not parents:
            rows.append(sha)
            continue
        parent = state.commits.get(parents[0], {})
        before = state.trees.get(parent.get("tree"), {})
        if before.get(path) != tree.get(path):
            rows.append(sha)
    return rows


def _changed(commits, trees, left, right):
    """The paths whose blob differs between two commits, as GitHub lists them."""
    left_tree = trees.get(commits.get(left, {}).get("tree"), {})
    right_tree = trees.get(commits.get(right, {}).get("tree"), {})
    out = []
    for rel in sorted(set(left_tree) | set(right_tree)):
        if left_tree.get(rel) == right_tree.get(rel):
            continue
        out.append({"filename": rel,
                    "status": "modified" if rel in left_tree else "added",
                    "additions": 1, "deletions": 0})
    return out


def resolve(state, rev):
    """The full commit a (possibly shortened) revision names, or None."""
    rev = str(rev or "")
    if rev in state.commits:
        return rev
    if len(rev) < 7:
        return None
    hits = [sha for sha in state.commits if sha.startswith(rev)]
    return hits[0] if len(hits) == 1 else None


def _distance(commits, left, right):
    """(ahead of left, ahead of right) over the commit graph, by parents."""
    def ancestors(sha):
        seen, todo = set(), [sha]
        while todo:
            one = todo.pop()
            if one in seen or one not in commits:
                continue
            seen.add(one)
            todo.extend(commits[one]["parents"])
        return seen
    left_side, right_side = ancestors(left), ancestors(right)
    return len(right_side - left_side), len(left_side - right_side)


def platform(present=None):
    return Platform(present)


def github(state):
    return GitHub(state)


def bitbucket(state):
    return Bitbucket(state)

#: The cases the frozen suite cannot hold for Bitbucket by the platform's nature:
#: its REST surface states no tree id, so `tree_of` answers `not_implemented`
#: (the CodeHost interface's own name for it) and every fixture that asks for a
#: tree id on the way to its own call stops there. The suite's words in
#: implemented mode: "a consumer cannot use it".
TREE_OF_FAMILY = (
    "tree_of", "compare", "open_pr", "pr_state", "merge", "post_check",
    "approve", "revoke_approval", "lookup_by_key", "list_prs",
    "read_pr_comments", "validate_delivery",
)



def bitbucket_treeful(state, *, principal="", owner=""):
    """Bitbucket with a `tree_of` the double can answer (test-only).

    Kept here, not in a test module: `count_tests` reads a class whose base is
    another module's class as undecidable, and a test that subclasses a host
    would trip it. The real host's `tree_of` stays `not_implemented`.
    """
    import hosts as hosts_module

    class Treeful(hosts_module.BitbucketHost):
        def tree_of(self, rev):
            import interfaces as ifc
            rev = rev if isinstance(rev, str) else ""
            sha = state.branches.get(rev, rev)
            commit = state.commits.get(sha)
            if commit is None:
                raise ifc.InterfaceRefused("CodeHost", "tree_of",
                                           ifc.ADAPTER_UNKNOWN,
                                           "the double holds no commit %r" % rev)
            return commit["tree"]

    return Treeful(bitbucket(state), state.repo, principal=principal,
                   owner=owner)


# ---------------------------------------------------------------------------
# the state in a file: a governor process of its own reads and writes it
#
# S3-O10's first missing fact: the fake family built its code host in the
# process, so a killed governor left no object behind. The state is written
# *before* the answer is returned and held for the delay a test arms, so a
# governor killed inside a write leaves the object the platform holds while its
# reply was never read -- the case the settle exists for.
# ---------------------------------------------------------------------------
_DELAY_SUFFIX = ".delay.json"


def delay_path(path):
    """The file a test arms with `{"seconds": n}`: the host holds each answer."""
    return str(path) + _DELAY_SUFFIX


def _delay_seconds(path):
    try:
        with open(delay_path(path), encoding="utf-8") as handle:
            body = json.load(handle) or {}
        return float(body.get("seconds") or 0.0)
    except (OSError, ValueError, TypeError):
        return 0.0


def to_dict(state):
    """The state as JSON: blobs base64, sets as sorted lists, PR keys as text."""
    return {
        "repo": state.repo,
        "branches": dict(state.branches),
        "commits": dict(state.commits),
        "trees": dict(state.trees),
        "blobs": {key: base64.b64encode(value).decode("ascii")
                  for key, value in state.blobs.items()},
        "prs": {str(key): value for key, value in state.prs.items()},
        "reviews": {str(key): value for key, value in state.reviews.items()},
        "comments": {str(key): value for key, value in state.comments.items()},
        "checks": dict(state.checks),
        "statuses": dict(state.statuses),
        "present": {ref: sorted(names) for ref, names in state.present.items()},
        "runs": dict(state.runs),
        "next_pr": state.next_pr, "next_check": state.next_check,
        "next_comment": state.next_comment, "next_ruleset": state.next_ruleset,
        "rulesets": dict(state.rulesets), "required_app": state.required_app,
        "posting_app": state.posting_app, "app_ids": dict(state.app_ids),
        "bypass_visible": state.bypass_visible, "owner": state.owner,
        "default_reviewers": list(state.default_reviewers),
        "stamps": list(state.stamps), "short_hashes": state.short_hashes,
        "delete_status": state.delete_status,
        "compare_files": (None if state.compare_files is None
                          else list(state.compare_files)),
        "status_creator": dict(state.status_creator),
        "calls": [list(one) for one in state.calls],
    }


def from_dict(data):
    """A state from `to_dict`'s text; absent keys keep the fixture's defaults."""
    state = Platform(present={})
    state.repo = str(data.get("repo") or state.repo)
    state.branches = dict(data.get("branches") or {})
    state.commits = dict(data.get("commits") or {})
    state.trees = dict(data.get("trees") or {})
    state.blobs = {key: base64.b64decode(value)
                   for key, value in (data.get("blobs") or {}).items()}
    state.prs = {int(key): value for key, value in (data.get("prs") or {}).items()}
    state.reviews = {int(key): value
                     for key, value in (data.get("reviews") or {}).items()}
    state.comments = {int(key): value
                      for key, value in (data.get("comments") or {}).items()}
    state.checks = dict(data.get("checks") or {})
    state.statuses = dict(data.get("statuses") or {})
    state.present = {ref: set(names)
                     for ref, names in (data.get("present") or {}).items()}
    state.runs = dict(data.get("runs") or {})
    state.next_pr = int(data.get("next_pr") or 1)
    state.next_check = int(data.get("next_check") or 900)
    state.next_comment = int(data.get("next_comment") or 90)
    state.next_ruleset = int(data.get("next_ruleset") or 100)
    state.rulesets = {int(key): value
                      for key, value in (data.get("rulesets") or {}).items()}
    state.required_app = data.get("required_app")
    state.posting_app = str(data.get("posting_app") or APP)
    state.app_ids = {str(key): value
                     for key, value in (data.get("app_ids") or {}).items()}
    state.bypass_visible = bool(data.get("bypass_visible", True))
    state.owner = str(data.get("owner") or "owner")
    state.default_reviewers = list(data.get("default_reviewers") or [])
    state.stamps = list(data.get("stamps") or [])
    state.short_hashes = bool(data.get("short_hashes"))
    state.delete_status = int(data.get("delete_status") or 204)
    files = data.get("compare_files")
    state.compare_files = None if files is None else list(files)
    state.status_creator = dict(data.get("status_creator") or {
        "id": 999, "login": "ci-bot"})
    state.calls = [tuple(one) for one in (data.get("calls") or [])]
    return state


def _shared(act):
    """`act()`, again for at most two seconds while Windows holds the file.

    A test and the killed process share one file; an open that meets the other
    side's replace answers PermissionError for a moment. Nothing else is retried.
    """
    until = time.monotonic() + 2.0
    while True:
        try:
            return act()
        except PermissionError:
            if time.monotonic() >= until:
                raise
            time.sleep(0.01)


def save(state, path):
    """Write the state atomically: a process killed mid-write leaves a whole file."""
    text = json.dumps(to_dict(state), indent=1, sort_keys=True) + "\n"
    temporary = str(path) + ".tmp"
    with _shared(lambda: open(temporary, "w", encoding="utf-8",
                              newline="\n")) as handle:
        handle.write(text)
    _shared(lambda: os.replace(temporary, path))


def load(path):
    with _shared(lambda: open(path, encoding="utf-8")) as handle:
        return from_dict(json.load(handle))


class FileGitHub(GitHub):
    """GitHub's dialect over one file: the write is saved, then the answer held.

    The save lands before the answer, so a governor killed while it waits leaves
    the object the platform holds and its intent `OUTCOME_UNKNOWN` -- the state
    the restart's lookup settles. The delay is read from `delay_path` on every
    write, so a test arms it from outside the process.
    """

    def __init__(self, path):
        self.path = str(path)
        super().__init__(load(self.path))

    def __call__(self, method, url, headers, payload):
        answer = super().__call__(method, url, headers, payload)
        if method != "GET":
            save(self.state, self.path)
            seconds = _delay_seconds(self.path)
            if seconds:
                time.sleep(seconds)
        return answer


class FileBitbucket(Bitbucket):
    """Bitbucket's dialect over one file: the write is saved, then held.

    The same two facts as `FileGitHub`, in this dialect's own shapes: a build
    status and a commit comment are the objects a findings list or a withdrawal
    is, and a test that kills the writer between one of them and its answer
    needs the platform to hold what the kill left behind.
    """

    def __init__(self, path):
        self.path = str(path)
        super().__init__(load(self.path))

    def __call__(self, method, url, headers, payload):
        answer = super().__call__(method, url, headers, payload)
        if method != "GET":
            save(self.state, self.path)
            seconds = _delay_seconds(self.path)
            if seconds:
                time.sleep(seconds)
        return answer


def github_in_file(path):
    """The GitHub dialect whose state is the file at `path` (read, saved, held)."""
    return FileGitHub(path)


def bitbucket_in_file(path):
    """The Bitbucket dialect over the same file (read, saved, held)."""
    return FileBitbucket(path)
