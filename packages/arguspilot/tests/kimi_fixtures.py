#!/usr/bin/env python3
"""kimi_fixtures — the `kimi-code` family's doubles: invented answers, no network.

The family's three adapters are real (`jira_adapter.JiraTrackerAdapter`,
`bar.hosts.GitHubHost`, `session_host.SessionHost`); what stands behind them here
is a **recording**, in the documented shape of each platform:

  * `FileScene` is `jira_adapter.SceneTransport` (the adapter's own stand-in)
    kept in a JSON file and extended in two ways the shipped one has no use for:
    an HTTP-style refusal (`{"http": {"view": 401}}`) and a write that is held
    open (`{"stall": "comment"}` waits for a release file). Both let a *process*
    be killed in the middle of a real write and the outcome be settled by the
    next process's lookup.
  * `Recording` and `reply` are `test_bar_evidence`'s own (`hosts.Reply`), reused
    rather than copied: a request the recording does not hold is refused by the
    transport, so no test can reach a network.
  * `GoHost` wraps the session host's own loopback server (`fake_host.FakeHost`)
    the way `tests/smoke/host_server.py` serves it to a governor of its own.

Nothing here is a value: the bearer readers return invented text, and the
project config is one invented project.

Stdlib only, Python 3.10.
"""
import json
import os
import sys
import time
from pathlib import Path

_HERE = Path(__file__).resolve().parent
_PKG = _HERE.parent
_CORE = _PKG.parents[1] / "core"
for _path in (_CORE, _HERE, _PKG, str(_PKG / "bar")):
    if str(_path) not in sys.path:
        sys.path.insert(0, str(_path))

import fake_host  # noqa: E402
import jira_adapter  # noqa: E402
import session_host  # noqa: E402
from test_bar_evidence import Recording, reply  # noqa: E402,F401  (reused)

#: The invented project: its own status words, none of them this build's `DONE`.
PROJECT = {
    "schema": "bvh.project-config/v1",
    "project_id": "sample.project",
    "tracker": {"kind": "jira", "url": "https://tracker.example.test/jira",
                "statuses": {"workable": ["To Do", "In Progress"],
                             "done": ["Closed"],
                             "held": ["Waiting"]}},
    "code": {"host": "github", "repo": "example/assignment",
             "default_branch": "main", "owner": "owner-account-1"},
    "selection": {"keys": ["PROJ-7"]},
    "plan_home": {"kind": "comment", "allowed_authors": ["owner"]},
    "verification": {"trusted_commands": [["python", "-m", "unittest"]]},
    "settings": {"release_refs": []},
    "policy": {},
    "data_policy": {"scan": "secret-engine/v1", "fail_closed": True,
                    "publish": {"surfaces": ["comment"]}},
}
TICKET = "PROJ-7"
TOKEN = "an-invented-bearer"


def project_file(folder, **over):
    """The invented project written as the config file the family is given."""
    body = json.loads(json.dumps(PROJECT))
    for key, value in over.items():
        if value is None:
            body.pop(key, None)
        else:
            body[key] = value
    path = Path(folder) / "project.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(body, indent=1), encoding="utf-8")
    return str(path)


# -- the tracker's recorded answers -----------------------------------------
class Refused(Exception):
    """A platform refusal with the status the adapter reports (never its text)."""

    def __init__(self, status):
        self.status = status
        super().__init__("the platform answered %d" % status)


def scene(key=TICKET, state="In Progress", **over):
    """One ticket in the shape `jira_adapter` reads, with invented text."""
    ticket = {"key": key, "state": state, "revision": 1,
              "summary": "an invented ticket",
              "description": "",
              "links": [], "comments": [], "history": [],
              "fields": {}}
    ticket.update(over.pop("ticket", {}))
    body = {"key": key, "tickets": {key: ticket},
            "bot": "gov-bot", "now_ms": 0,
            # the tracker conditions the settings preflight reads (CFG-2): the
            # done category named status by status, each one owner-only
            "settings": [
                {"name": "done_statuses", "state": "present", "value": "Closed"},
                {"name": "owner_only:Closed", "state": "present", "value": ""},
                {"name": "transition_automations_off", "state": "present",
                 "value": ""},
                {"name": "smart_commits_off", "state": "present", "value": ""}]}
    body.update(over)
    return body


class FileScene(jira_adapter.SceneTransport):
    """`SceneTransport` kept in a file: writes and refusals a second process reads."""

    def __init__(self, path, body=None):
        self.path = Path(path)
        if body is None:
            body = json.loads(self.path.read_text(encoding="utf-8"))
        super().__init__(body)
        self._save()

    def _save(self):
        temporal = self.path.with_suffix(".json.tmp")
        temporal.write_text(json.dumps(self.scene, indent=1, sort_keys=True),
                            encoding="utf-8")
        os.replace(str(temporal), str(self.path))

    def _status(self, name):
        status = (self.scene.get("http") or {}).get(name)
        if status:
            raise Refused(int(status))

    def _held(self, name):
        """A write held open until the test's release file appears."""
        if self.scene.get("stall") != name:
            return
        marker = self.path.with_suffix(".stalling")
        marker.write_text("writing\n", encoding="utf-8")
        release = self.path.with_suffix(".release")
        deadline = time.monotonic() + 120
        while not release.exists() and time.monotonic() < deadline:
            time.sleep(0.05)

    def view(self, key):
        self._status("view")
        return super().view(key)

    def comments(self, key):
        self._status("comments")
        return super().comments(key)

    def search(self, jql):
        self._status("search")
        return super().search(jql)

    def settings(self):
        self._status("settings")
        return super().settings()

    def history(self, key):
        self._status("history")
        return super().history(key)

    def read_field(self, key, field):
        self._status("read_field")
        return super().read_field(key, field)

    def comment(self, key, body):
        self._status("comment")
        try:
            return super().comment(key, body)
        finally:
            # a reply lost after the write is still a write: what landed is in
            # the file the next process reads
            self._save()
            self._held("comment")

    def transition(self, key, state):
        self._status("transition")
        try:
            return super().transition(key, state)
        finally:
            self._save()
            self._held("transition")

    def set_field(self, key, field, value):
        self._status("set_field")
        try:
            return super().set_field(key, field, value)
        finally:
            self._save()
            self._held("set_field")


def tracker_transport():
    """The factory a config names (`kimi_fixtures:tracker_transport`).

    The recording's own file is a setting of the process, not of the config: the
    governor's config names a transport, never a value or a path of its own.
    """
    path = os.environ.get("KIMI_FIXTURES_SCENE")
    if not path:
        raise RuntimeError("KIMI_FIXTURES_SCENE names no scene")
    return FileScene(path)


def conformance_scene():
    """The scene `core/contract_suite.py` asks of a `TrackerAdapter`, invented.

    Every seed the suite requires is declared here, and the tickets behind it
    carry the shape each scenario reads: a board that mixes finished tickets
    between open ones (its page size is two), a blocked pair whose link points
    one way, two tickets that close a cycle, a ticket whose link list cannot be
    read, a planless home, a field, and the tracker's conditions with their state.
    """
    in_progress, to_do, closed = "In Progress", "To Do", "Closed"
    blocked = {"type": {"name": "is blocked by"}, "inwardIssue": {"key": "PROJ-1"}}
    cycle = {"type": {"name": "is blocked by"}, "inwardIssue": {"key": "PROJ-8"}}
    cycle_back = {"type": {"name": "is blocked by"}, "inwardIssue": {"key": "PROJ-4"}}
    tickets = {
        "PROJ-1": {"key": "PROJ-1", "state": in_progress, "revision": 1,
                   "summary": "the first invented ticket", "description": "",
                   "links": [], "comments": [], "history": [],
                   "fields": {"assignment": "lane-a"}},
        "PROJ-2": {"key": "PROJ-2", "state": closed, "revision": 1,
                   "links": [], "comments": [], "history": [], "fields": {}},
        "PROJ-3": {"key": "PROJ-3", "state": closed, "revision": 1,
                   "links": [], "comments": [], "history": [], "fields": {}},
        "PROJ-9": {"key": "PROJ-9", "state": closed, "revision": 1,
                   "links": [], "comments": [], "history": [], "fields": {}},
        "PROJ-7": {"key": "PROJ-7", "state": to_do, "revision": 1,
                   "links": [blocked], "comments": [], "history": [],
                   "fields": {}},
        "PROJ-4": {"key": "PROJ-4", "state": to_do, "revision": 1,
                   "links": [cycle], "comments": [], "history": [], "fields": {}},
        "PROJ-8": {"key": "PROJ-8", "state": to_do, "revision": 1,
                   "links": [cycle_back], "comments": [], "history": [],
                   "fields": {}},
        "PROJ-11": {"key": "PROJ-11", "state": to_do, "revision": 1,
                    "no_links": True, "comments": [], "history": [], "fields": {}},
    }
    settings = [
        {"name": "done_statuses", "state": "present", "value": "Closed"},
        {"name": "owner_only:Closed", "state": "present", "value": ""},
        {"name": "smart_commits", "state": "absent", "value": ""},
    ]
    seed = {"ticket_key": "PROJ-1", "planless_key": "PROJ-7",
            "board_keys": ("PROJ-1", "PROJ-2", "PROJ-3", "PROJ-9", "PROJ-7",
                           "PROJ-4", "PROJ-8"),
            "open_keys": ("PROJ-1", "PROJ-7", "PROJ-4", "PROJ-8"),
            "cycle_keys": ("PROJ-4", "PROJ-8"),
            "blocked_pairs": (("PROJ-7", "PROJ-1"),),
            "unreadable_link_key": "PROJ-11",
            "field_name": "assignment",
            "raw_states": {"PROJ-1": in_progress},
            "unwritable_field": "estimate",
            "second_ticket_key": "PROJ-8",
            "tracker_settings": {row["name"]: row["state"] for row in settings}}
    return {"key": "PROJ-1", "tickets": tickets, "settings": settings,
            "seed": seed, "bot": "gov-bot", "now_ms": 0}


def conformance_scene_file(folder):
    """The conformance scene written where a transport reads it."""
    path = Path(folder) / "conformance-scene.json"
    path.write_text(json.dumps(conformance_scene(), indent=1), encoding="utf-8")
    return path


# -- the code host's recorded answers ---------------------------------------
def credential():
    """A reader that answers invented text; never a value from anywhere."""
    return lambda: TOKEN


def code_credential():
    """The factory a config names for the code host's reader."""
    return credential()


def code_transport():
    """The factory a config names: the bar's calls, recorded; nothing else answers.

    `KIMI_FIXTURES_MAIN` names the commit every ref answers. A fixture that
    starts a lane gives a real checkout and names its HEAD here, so the worktree
    a start cuts exists; unset, the invented commit is used.
    """
    return Recording(github_table(main=os.environ.get("KIMI_FIXTURES_MAIN")
                                  or None))


def reply_file(path):
    """One recorded answer kept in a file, so a config can name it (unused values)."""
    return json.loads(Path(path).read_text(encoding="utf-8"))


#: The account the invented project names as the only one that may merge.
OWNER = "owner-account-1"

#: A classic protection document, for the tests that read that shape instead.
PROTECTION = {"enforce_admins": {"enabled": True},
              "required_status_checks": {"strict": True,
                                         "contexts": ["CI", "governor-bar"]},
              "required_pull_request_reviews":
                  {"required_approving_review_count": 1},
              "restrictions": {"users": [OWNER], "teams": []},
              "allow_force_pushes": {"enabled": False},
              "allow_deletions": {"enabled": False}}

#: The rules a project whose owner is `owner-account-1` relies on, invented: the
#: only bypass on push and merge is the owner, the governor's check is required.
OWNER_RULES = [
    {"type": "pull_request", "ruleset_id": 1,
     "parameters": {"required_approving_review_count": 1}},
    {"type": "update", "ruleset_id": 2},
    {"type": "required_status_checks", "ruleset_id": 3,
     "parameters": {"required_status_checks": [{"context": "CI"},
                                               {"context": "governor-bar"}]}},
    {"type": "deletion", "ruleset_id": 4},
    {"type": "non_fast_forward", "ruleset_id": 5}]
BYPASS = {"bypass_actors": [{"actor_type": "User", "login": OWNER,
                             "bypass_mode": "always"}]}


def github_table(repo="example/assignment", main=None, rules=None,
                 bypass=None, protection=None):
    """What one tick of the governor reads from the bar's host, invented.

    `main` is the recorded head of every ref; a ref the table does not hold is
    refused by the transport, so a test shows what it read and nothing more.
    """
    root = "https://api.github.com/repos/%s" % repo
    main = main or ("a" * 40)
    integration = "https://api.github.com/repos/%s" % repo
    rules = OWNER_RULES if rules is None else rules
    bypass = BYPASS if bypass is None else bypass
    protection = (PROTECTION if protection is None else protection)
    table = {
        ("GET", "%s/git/ref/heads/main" % root): reply({"object": {"sha": main}}),
        ("GET", "%s/git/ref/heads/integration/s1" % root):
            reply({"object": {"sha": main}}),
        ("GET", "%s/git/ref/heads/integration%%2Fs1" % integration):
            reply({"object": {"sha": main}}),
        ("GET", "%s/git/ref/heads/no-such-branch" % root):
            reply({"message": "not found"}, 404),
        ("GET", "%s/git/commits/%s" % (root, main)):
            reply({"tree": {"sha": "tree-main"}}),
        ("GET", "%s/commits/%s" % (root, main)):
            reply({"commit": {"message": "an invented change"},
                   "sha": main}),
        ("GET", "%s/pulls?state=open&base=main&per_page=100" % root): reply([]),
        ("GET", "%s/pulls?state=open&base=integration/s1&per_page=100" % root):
            reply([]),
        ("GET", "%s/pulls?state=open&base=integration%%2Fs1&per_page=100"
         % root): reply([]),
        ("GET", "%s/pulls/1" % root):
            reply({"id": 7, "number": 1, "state": "open",
                   "title": "an invented change", "body": "why",
                   "user": {"id": 13, "login": "agent-bot"},
                   "head": {"sha": main, "ref": "topic"},
                   "base": {"ref": "integration/s1", "sha": main},
                   "mergeable": True, "mergeable_state": "clean",
                   "requested_reviewers": []}),
        ("GET", "%s/pulls/99" % root): reply({"message": "not found"}, 404),
        ("GET", "%s/issues/0/comments?per_page=100" % root): reply([]),
        ("GET", "%s/pulls/1/comments?per_page=100" % root): reply([]),
        ("GET", "%s/pulls/1/reviews?per_page=100" % root): reply([]),
        ("GET", "%s/pulls/1/files?per_page=100" % root): reply([]),
        ("GET", "https://api.github.com/search/issues?q=repo:%s+%%22bvh%%3Ax%%22"
         % repo): reply({"total_count": 0, "items": []}),
        ("GET",
         "https://api.github.com/search/issues?q=repo:%s+%%22bvh%%3Ano-such%%22"
         % repo): reply({"total_count": 0, "items": []}),
        ("GET", "%s/compare/integration/s1...bvh/suite-compare" % root):
            reply({"status": "ahead", "ahead_by": 1, "behind_by": 0,
                   "commits": [{"sha": main}]}),
        # the G0 gate asks for the manifest's history at the base (AUT-2 R24);
        # this base holds no commit with it, and the platform states that as its
        # empty list -- an absence, never an unrecorded read
        ("GET", "%s/commits?sha=integration/s1&path=docs/g0/manifest.json"
                "&per_page=100" % root):
            reply([]),
        ("GET", "%s/git/ref/heads/bvh%%2Fsuite-update" % root):
            reply({"object": {"sha": main}}),
        ("GET", "%s/actions/runs?head_sha=%s&per_page=100" % (root, main)):
            reply({"total_count": 1, "workflow_runs": [
                {"id": 55, "head_sha": main, "status": "completed",
                 "conclusion": "success", "created_at": "2026-12-24T10:00:00Z",
                 "updated_at": "2026-12-24T10:05:00Z", "run_started_at":
                     "2026-12-24T10:01:00Z", "name": "CI"}]}),
        ("GET", "%s/actions/runs/55/jobs?per_page=100" % root):
            reply({"total_count": 1, "jobs": [
                {"id": 1, "name": "suites", "status": "completed",
                 "conclusion": "success", "started_at": "2026-12-24T10:01:00Z",
                 "completed_at": "2026-12-24T10:04:00Z"}]}),
        # the bar reads the run itself (BAR-B's stage), not only the list
        ("GET", "%s/actions/runs/55" % root):
            reply({"id": 55, "head_sha": main, "status": "completed",
                   "conclusion": "success", "name": "CI",
                   "created_at": "2026-12-24T10:00:00Z",
                   "updated_at": "2026-12-24T10:05:00Z",
                   "run_started_at": "2026-12-24T10:01:00Z"}),
        ("GET", "%s/branches/integration%%2Fs1/protection" % root):
            reply({"enforce_admins": {"enabled": True},
                   "required_status_checks": {"strict": True,
                                              "contexts": ["CI"]},
                   "required_pull_request_reviews":
                       {"required_approving_review_count": 1},
                   "allow_force_pushes": {"enabled": False},
                   "allow_deletions": {"enabled": False}}),
        ("GET", "%s/branches/refs%%2Fheads%%2Fno-such-ref/protection" % root):
            reply({"message": "not found"}, 404),
        ("GET", "%s/rules/branches/integration%%2Fs1?per_page=100" % root):
            reply(rules),
        ("GET", "%s/rules/branches/main?per_page=100" % root):
            reply(rules),
        ("GET", "%s/branches/main/protection" % root): reply(protection),
        ("GET", "%s/rules/branches/refs%%2Fheads%%2Fno-such-ref?per_page=100"
         % root): reply({"message": "not found"}, 404),
        ("POST", "%s/git/refs" % root):
            reply({"ref": "refs/heads/topic", "object": {"sha": main}}),
        ("GET", "%s/check-runs" % root):
            reply({"total_count": 1, "check_runs": [
                {"id": 1, "name": "governor-bar", "status": "completed",
                 "conclusion": "success", "head_sha": main}]}),
        ("PUT", "%s/pulls/1/merge" % root):
            reply({"merged": True, "sha": main}),
        ("POST", "%s/pulls/1/reviews" % root): reply({"id": 5}),
        ("DELETE", "%s/pulls/1/reviews/5" % root): reply({}),
        ("PUT", "%s/branches/topic" % root): reply({}),
        ("POST", "%s/pulls" % root): reply({"number": 1, "id": 1}),
        ("PUT", "%s/git/refs/heads/topic" % root): reply({}),
        ("PATCH", "%s/git/refs/heads/bvh%%2Fsuite-update" % root): reply({}),
        ("GET", "%s/commits/%s/check-runs?per_page=100" % (root, main)):
            reply({"total_count": 1, "check_runs": [
                {"id": 1, "name": "CI", "status": "completed",
                 "conclusion": "success", "head_sha": main}]}),
        ("GET", "%s/commits/%s/status" % (root, main)):
            reply({"state": "success", "statuses": []}),
        ("GET", "%s/branches/main/protection" % root): reply(protection),
        ("GET", "%s/actions/permissions" % root): reply({"enabled": True}),
    }
    for number in (1, 2, 3, 4, 5):
        table[("GET", "%s/rulesets/%d" % (root, number))] = reply(bypass)
    # the governed project's own files, as the bar and the standing rules read
    # them through the contents API (the harness repository's valid register, a
    # manifest, its prepush file and the workflow it names — invented text)
    files = {
        "docs/ab/manifest.json":
            b'{"schema": "bvh.ab.manifest/1", "workflows": ["suites"]}',
        ".bvh/prepush.json":
            b'{"schema": "bvh.prepush/1", "python": "3.10", '
            b'"workflows": {"suites": [".github/workflows/suites.yml"]}, '
            b'"jobs": []}',
        ".github/workflows/suites.yml":
            b"name: suites\non:\n  pull_request:\njobs:\n  suites:\n"
            b"    runs-on: fixture\n    steps:\n      - run: |\n"
            b"          $suites = @(\n"
            b'            "core/tests",\n'
            b'            "packages/arguspilot/tests"\n'
            b"          )\n",
        "docs/controls/rule-register.json":
            (_PKG.parents[1] / "docs" / "controls" / "rule-register.json"
             ).read_bytes(),
        "docs/traceability/at-registry.json":
            b'{"entries": {}}',
    }
    for ref in ("main", "integration/s1", "integration%2Fs1", main):
        for path, body in files.items():
            table[("GET", "%s/contents/%s?ref=%s" % (root, path, ref))] = \
                reply(body)
    # the protected base's tip holds no G0 manifest (AUT-2 R24's second
    # question): the platform's own 404, never an unrecorded read
    for ref in ("main", "integration/s1", "integration%2Fs1"):
        table[("GET", "%s/contents/docs/g0/manifest.json?ref=%s"
               % (root, ref))] = reply({"message": "Not Found"}, 404)
    return table


def bitbucket_table(repo="example/assignment", main=None):
    """What one tick reads from the target repos' host, invented.

    Bitbucket states a push restriction as its own rule, so `no_direct_push` can
    be present there (the CFG-2 preflight's mandatory set) -- the GitHub recording
    cannot say it, which is a host gap, not a family one.
    """
    api = "https://api.bitbucket.org/2.0/repositories/%s" % repo
    sha = main or ("b" * 40)
    restrictions = {"values": [
        {"kind": "push", "pattern": "", "branch_match_kind": "glob",
         "users": [{"nickname": OWNER}], "groups": []},
        {"kind": "delete", "pattern": "", "branch_match_kind": "glob"},
        {"kind": "force", "pattern": "", "branch_match_kind": "glob"},
        {"kind": "restrict_merges", "pattern": "", "branch_match_kind": "glob",
         "users": [{"nickname": OWNER}], "groups": []},
        {"kind": "require_default_reviewer_approvals_to_merge", "value": 1,
         "pattern": "", "branch_match_kind": "glob"},
        {"kind": "require_passing_builds_to_merge", "value": 1,
         "pattern": "", "branch_match_kind": "glob"},
        {"kind": "require_approvals_to_merge", "value": 1,
         "pattern": "", "branch_match_kind": "glob"}]}
    table = {}
    for ref in ("main", "integration%2Fs1", "integration/s1"):
        table[("GET", "%s/refs/branches/%s" % (api, ref))] = reply(
            {"name": ref, "target": {"hash": sha}})
    # the bar's inventory: the manifest, the prepush file and the workflow it
    # names; the standing rules read the project's own register. All are text at
    # each ref (the harness repository's valid register, as invented text).
    files = {
        "docs/ab/manifest.json":
            b'{"schema": "bvh.ab.manifest/1", "workflows": ["suites"]}',
        ".bvh/prepush.json":
            b'{"schema": "bvh.prepush/1", "python": "3.10", '
            b'"workflows": {"suites": [".github/workflows/suites.yml"]}, '
            b'"jobs": []}',
        ".github/workflows/suites.yml":
            b"name: suites\non:\n  pull_request:\njobs:\n  suites:\n"
            b"    runs-on: fixture\n    steps:\n      - run: |\n"
            b"          $suites = @(\n"
            b'            "core/tests",\n'
            b'            "packages/arguspilot/tests"\n'
            b"          )\n",
        "docs/controls/rule-register.json":
            (_PKG.parents[1] / "docs" / "controls" / "rule-register.json"
             ).read_bytes(),
    }
    # r47: a ref is resolved to its commit before the blob is read, so the same
    # bytes answer at the commit the branch names -- the read the bar makes now
    for ref in ("main", "integration%2Fs1", "integration/s1", sha):
        for path, body in files.items():
            table[("GET", "%s/src/%s/%s" % (api, ref, path))] = reply(body)
    for base in ("main", "integration/s1", "integration%2Fs1"):
        table[("GET", "%s/pullrequests?state=OPEN&pagelen=50&q=%s"
               % (api, base))] = reply({"values": []})
        table[("GET", "%s/pullrequests?state=OPEN&pagelen=50" % api)] = reply(
            {"values": []})
    table[("GET", "%s/branch-restrictions?pagelen=50" % api)] = reply(
        restrictions)
    table[("GET", "%s/pipelines?target.commit.hash=%s&pagelen=20" % (api, sha))] =         reply({"values": []})
    table[("GET", "%s/default-reviewers?pagelen=100" % api)] = reply(
        {"values": [{"account_id": "gov-bot", "nickname": "gov-bot"}]})
    # the G0 gate asks for the manifest's history at the base (AUT-2 R24): this
    # base holds no commit with it, and the platform states that as its empty
    # list -- an absence, never an unrecorded read
    table[("GET", "%s/commits/%s?path=docs/g0/manifest.json&pagelen=100"
           % (api, sha))] = reply({"values": []})
    # and the protected base's tip holds none either: the platform's own 404
    table[("GET", "%s/src/%s/docs/g0/manifest.json" % (api, sha))] = reply(
        {"type": "error", "error": {}}, 404)
    return table


def bitbucket_transport():
    """The factory a config names for the target repos' host."""
    return Recording(bitbucket_table())


# -- the session host's own server ------------------------------------------
class GoHost:
    """The strict fake host on loopback, publishing the record and bearer it serves.

    `fake_host.FakeHost` is the shipped host's behaviour; this class only starts
    it on an ephemeral port and writes the record `host_instances` reads, so the
    real `SessionHost` reaches it through the shipped `HTTPTransport`.
    """

    def __init__(self, server_id="srv-live", token=TOKEN, host_version="2.11.0"):
        self.host = fake_host.FakeHost(server_id=server_id,
                                       host_version=host_version, token=token)
        self.host.start()
        self.folder = None

    def publish(self, folder):
        folder = Path(folder)
        folder.mkdir(parents=True, exist_ok=True)
        record = {"server_id": self.host.server_id, "host": "127.0.0.1",
                  "port": self.host.port, "pid": os.getpid(),
                  "product": "kimi-code-desktop",
                  "host_version": self.host.host_version,
                  "started_at": time.time(), "heartbeat_at": time.time() * 1000.0}
        temporal = folder / (self.host.server_id + ".json.tmp")
        temporal.write_text(json.dumps(record, indent=1), encoding="utf-8")
        os.replace(str(temporal), str(folder / (self.host.server_id + ".json")))
        (folder / "server.token").write_text(TOKEN + "\n", encoding="utf-8")
        self.folder = folder
        return folder

    def sessions(self):
        return dict(getattr(self.host, "sessions", {}) or {})

    def stop(self):
        try:
            self.host.stop()
        except Exception:                      # noqa: BLE001 - a stopped host
            pass


def session_transport():
    """The factory a config names when the host runs in this process."""
    return session_host.HTTPTransport()


def main(argv=None):
    """`gov/tick.py` in this process, with this process's own selftest token set.

    `selftest_gate` mints a token per process, so a test that runs a governor as
    a process of its own cannot hand it one from outside: the launcher admits
    this test's injected transport the way the port's rule asks — from inside the
    process that uses it — and then runs the shipped entry point unchanged.
    """
    import selftest_gate
    os.environ[selftest_gate.ENV] = jira_adapter.selftest_token()
    gov = _PKG / "gov"
    if str(gov) not in sys.path:
        sys.path.insert(0, str(gov))
    import tick
    return tick.main(argv)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
