#!/usr/bin/env python3
"""fake_code_host — TEST CODE ONLY: the one fake `CodeHost` (TRK-2).

The frozen suite runs against it (`core/tests/test_fake_adapters.py`, through
`core/conformance.py`), and P8's settings preflight and the E2E-1 fixture mission
build on it. It is not part of the product: `core/tests/test_no_fake_import.py`
fails on an import of this file or of the `fakes` directory from any product
module.

What it is built to show:

  * **A ref's restrictions, with their state.** `read_settings(ref)` answers for
    each ref the fixture governs — `main`, `integration/s1` and a `release/*`
    branch, the three the preflight reads — and refuses a ref it does not know
    (`ADAPTER_UNKNOWN`), so a configured ref nobody can read is never mistaken
    for a branch with no restrictions (CFG-2).
  * **Real pins.** Commits have parents, a branch moves only forward, a pull
    request needs a commit its base does not have, a merge makes a merge commit
    from the PR's head and base, and a merge or approval at another head is
    refused (`HEAD_MOVED`, `BASE_MOVED`) — the gates MRG-1/MRG-3 read.
  * **A run per commit.** `runs_for_commit` answers for exactly one commit, and
    `[]` there is "no run", never a pass.

No git, no network, no clock. Every SHA is derived from a label, so two runs of
the suite see the same tree. Stdlib only, Python 3.10.
"""
import hashlib
import os
import sys

_HERE = os.path.dirname(os.path.abspath(__file__))
_CORE = os.path.dirname(os.path.dirname(_HERE))     # core/tests/fakes -> core
if _CORE not in sys.path:
    sys.path.insert(0, _CORE)

import interfaces as ifc  # noqa: E402

BASE_REF = "integration/s1"
RELEASE_REF = "release/1.0"
CHECK_STATES = ("success", "failure", "pending", "neutral")
REPO = "example/repo"


def sha_of(label):
    """A 40-character SHA for a label, so the fixture is deterministic."""
    return hashlib.sha1(label.encode("utf-8")).hexdigest()


BASE_SHA = sha_of("the base commit")
HEAD_SHA = sha_of("a commit on top of the base")


class FakeCodeHost:
    """A host in memory: branches with ancestry, PRs, checks, approvals, runs."""

    def __init__(self):
        self.base_ref = BASE_REF
        self.refs = {BASE_REF: BASE_SHA}
        self.shas = {BASE_SHA, HEAD_SHA}
        self.parents = {BASE_SHA: (), HEAD_SHA: (BASE_SHA,)}
        self.trees = {sha: "tree-" + sha[:12] for sha in self.shas}
        self.blobs = {(BASE_SHA, "AGENTS.md"): b"the fixture blob"}
        self.settings = {
            "main": {"no_direct_push": ("present", "owner only"),
                     "owner_only_merge": ("present", "owner"),
                     "required_approvals": ("absent", "0")},
            BASE_REF: {"pr_only": ("present", None),
                       "required_checks": ("present", "required: 2"),
                       "no_force_push": ("present", None),
                       "no_deletion": ("present", None),
                       "governor_approval": ("unknown", None)},
            RELEASE_REF: {"pr_only": ("present", None),
                          "required_checks": ("present", "required: 2"),
                          "no_force_push": ("present", None),
                          "no_deletion": ("present", None)},
        }
        self.prs = {}
        self.comments = {}
        self.keys = {}
        self.checks = []
        self.approvals = {}
        self.runs = {
            "run-1": ifc.RunView("run-1", BASE_SHA, "success",
                                 jobs=("suites", "registry"),
                                 started_at="2026-12-24T10:00:00Z"),
            "run-2": ifc.RunView("run-2", BASE_SHA, "failure",
                                 jobs=("suites",),
                                 started_at="2026-12-24T11:00:00Z"),
        }
        self._pr_number = 0
        self._commit = 0

    def contract_seed(self):
        return {"base_ref": BASE_REF, "base_sha": BASE_SHA, "head_sha": HEAD_SHA,
                "blob_path": "AGENTS.md", "run_id": "run-1", "repo": REPO,
                "run_ids": ("run-1", "run-2"),
                "run_commit": BASE_SHA,
                "host_settings": {ref: {name: state
                                        for name, (state, _value) in stated.items()}
                                  for ref, stated in self.settings.items()}}

    # -- refs and commits --------------------------------------------------
    def _commit_of(self, rev):
        if rev in self.shas:
            return rev
        return self.refs.get(rev)

    def _ancestor(self, older, newer):
        if older == newer:
            return True
        return any(self._ancestor(older, parent)
                   for parent in self.parents.get(newer, ()))

    def _new_commit(self, parents):
        self._commit += 1
        commit = sha_of("merge-%d-%s" % (self._commit, "-".join(parents)))
        self.shas.add(commit)
        self.parents[commit] = tuple(parents)
        self.trees[commit] = "tree-" + commit[:12]
        return commit

    def read_head(self, ref):
        if not ref:
            raise ifc.InterfaceRefused("CodeHost", "read_head",
                                       ifc.ARGUMENT_MISSING)
        if ref not in self.refs:
            raise ifc.InterfaceRefused("CodeHost", "read_head",
                                       ifc.ADAPTER_UNKNOWN, ref)
        return self.refs[ref]

    def tree_of(self, rev):
        if not rev:
            raise ifc.InterfaceRefused("CodeHost", "tree_of",
                                       ifc.ARGUMENT_MISSING)
        sha = self._commit_of(rev)
        if sha is None:
            raise ifc.InterfaceRefused("CodeHost", "tree_of",
                                       ifc.ADAPTER_UNKNOWN, rev)
        return self.trees[sha]

    def read_blob(self, rev, path):
        if not rev or not path:
            raise ifc.InterfaceRefused("CodeHost", "read_blob",
                                       ifc.ARGUMENT_MISSING)
        sha = self._commit_of(rev)
        if sha is None or (sha, path) not in self.blobs:
            raise ifc.InterfaceRefused("CodeHost", "read_blob",
                                       ifc.ADAPTER_UNKNOWN, path)
        return self.blobs[(sha, path)]

    def compare(self, base_ref, head_ref):
        if not base_ref or not head_ref:
            raise ifc.InterfaceRefused("CodeHost", "compare",
                                       ifc.ARGUMENT_MISSING)
        base = self._commit_of(base_ref)
        head = self._commit_of(head_ref)
        if base is None or head is None:
            raise ifc.InterfaceRefused("CodeHost", "compare", ifc.ADAPTER_UNKNOWN)
        return ifc.Compare(base_ref, head_ref, self._ancestor(base, head),
                           ahead=0 if self._ancestor(base, head) else 1)

    def create_branch(self, name, rev, intent_key):
        if not name:
            raise ifc.InterfaceRefused("CodeHost", "create_branch",
                                       ifc.ARGUMENT_MISSING)
        if not intent_key:
            raise ifc.InterfaceRefused("CodeHost", "create_branch",
                                       ifc.INTENT_KEY_REQUIRED)
        if name in self.refs:
            raise ifc.InterfaceRefused("CodeHost", "create_branch",
                                       ifc.BRANCH_EXISTS, name)
        sha = self._commit_of(rev)
        if sha is None:
            raise ifc.InterfaceRefused("CodeHost", "create_branch",
                                       ifc.ADAPTER_UNKNOWN, rev)
        self.refs[name] = sha
        self.keys[intent_key] = ifc.Found(intent_key, name, "branch")
        return ifc.RefWrite(name, sha, True, intent_key)

    def update_branch(self, name, rev, expected_sha, intent_key):
        if not name or not expected_sha:
            raise ifc.InterfaceRefused("CodeHost", "update_branch",
                                       ifc.ARGUMENT_MISSING)
        if not intent_key:
            raise ifc.InterfaceRefused("CodeHost", "update_branch",
                                       ifc.INTENT_KEY_REQUIRED)
        if name not in self.refs:
            raise ifc.InterfaceRefused("CodeHost", "update_branch",
                                       ifc.BRANCH_MISSING, name)
        sha = self._commit_of(rev)
        if sha is None:
            raise ifc.InterfaceRefused("CodeHost", "update_branch",
                                       ifc.ADAPTER_UNKNOWN, rev)
        if self.refs[name] != expected_sha:
            raise ifc.InterfaceRefused("CodeHost", "update_branch",
                                       ifc.HEAD_MOVED, self.refs[name])
        if not self._ancestor(self.refs[name], sha):
            raise ifc.InterfaceRefused("CodeHost", "update_branch",
                                       ifc.HEAD_MOVED,
                                       "a branch moves forward only")
        self.refs[name] = sha
        self.keys[intent_key] = ifc.Found(intent_key, name, "branch")
        return ifc.RefWrite(name, sha, False, intent_key)

    # -- pull requests -----------------------------------------------------
    def open_pr(self, head_ref, base_ref, title, body, intent_key):
        if not head_ref or not base_ref or not title:
            raise ifc.InterfaceRefused("CodeHost", "open_pr",
                                       ifc.ARGUMENT_MISSING)
        if not intent_key:
            raise ifc.InterfaceRefused("CodeHost", "open_pr",
                                       ifc.INTENT_KEY_REQUIRED)
        head = self.read_head(head_ref)
        base = self.read_head(base_ref)
        if head == base:
            raise ifc.InterfaceRefused("CodeHost", "open_pr", ifc.ADAPTER_REFUSED,
                                       "a pull request needs a commit of its own")
        self._pr_number += 1
        view = ifc.PrView(REPO, self._pr_number, head_ref, head, base_ref, base,
                          "author-1", "open", True)
        self.prs[self._pr_number] = view
        self.comments.setdefault(self._pr_number, [])
        self.keys[intent_key] = ifc.Found(intent_key, str(self._pr_number), "pr")
        return self._pr_number

    def pr_state(self, number):
        if not number:
            raise ifc.InterfaceRefused("CodeHost", "pr_state",
                                       ifc.ARGUMENT_MISSING)
        if number not in self.prs:
            raise ifc.InterfaceRefused("CodeHost", "pr_state",
                                       ifc.ADAPTER_UNKNOWN, number)
        return self.prs[number]

    def merge(self, number, expected_head, expected_base, message, intent_key):
        if not expected_head or not expected_base:
            raise ifc.InterfaceRefused("CodeHost", "merge",
                                       ifc.ARGUMENT_MISSING)
        if not intent_key:
            raise ifc.InterfaceRefused("CodeHost", "merge",
                                       ifc.INTENT_KEY_REQUIRED)
        view = self.pr_state(number)
        if view.base_sha != expected_base:
            raise ifc.InterfaceRefused("CodeHost", "merge", ifc.BASE_MOVED,
                                       f"composed on {expected_base}, "
                                       f"found {view.base_sha}")
        if view.head_sha != expected_head:
            raise ifc.InterfaceRefused("CodeHost", "merge", ifc.HEAD_MOVED,
                                       f"expected {expected_head}, "
                                       f"found {view.head_sha}")
        merge_commit = self._new_commit((view.base_sha, view.head_sha))
        self.refs[view.base_ref] = merge_commit
        self.prs[number] = ifc.PrView(
            view.repo, view.number, view.head_ref, view.head_sha, view.base_ref,
            view.base_sha, view.author_id, "merged", True, merge_commit,
            view.approvals, view.checks)
        self.keys[intent_key] = ifc.Found(intent_key, str(number), "merge")
        return merge_commit

    def post_check(self, sha, name, state, summary, intent_key):
        if not sha or not name:
            raise ifc.InterfaceRefused("CodeHost", "post_check",
                                       ifc.ARGUMENT_MISSING)
        if state not in CHECK_STATES:
            raise ifc.InterfaceRefused("CodeHost", "post_check",
                                       ifc.CHECK_REFUSED, state)
        if not intent_key:
            raise ifc.InterfaceRefused("CodeHost", "post_check",
                                       ifc.INTENT_KEY_REQUIRED)
        self.checks.append((sha, name, state))
        self.keys[intent_key] = ifc.Found(intent_key, f"check-{name}", "check")
        return ifc.Delivery("read_back", key=intent_key,
                            remote_id=f"check-{name}", read_back=state)

    def approve(self, number, expected_head, intent_key):
        if not number or not expected_head:
            raise ifc.InterfaceRefused("CodeHost", "approve",
                                       ifc.ARGUMENT_MISSING)
        if not intent_key:
            raise ifc.InterfaceRefused("CodeHost", "approve",
                                       ifc.INTENT_KEY_REQUIRED)
        view = self.pr_state(number)
        if view.head_sha != expected_head:
            raise ifc.InterfaceRefused("CodeHost", "approve", ifc.HEAD_MOVED,
                                       f"expected {expected_head}, "
                                       f"found {view.head_sha}")
        self.approvals[number] = expected_head
        self.keys[intent_key] = ifc.Found(intent_key, f"approval-{number}",
                                          "approval")
        return ifc.Delivery("read_back", key=intent_key,
                            remote_id=f"approval-{number}", read_back=expected_head)

    def revoke_approval(self, number, intent_key):
        if not number:
            raise ifc.InterfaceRefused("CodeHost", "revoke_approval",
                                       ifc.ARGUMENT_MISSING)
        if not intent_key:
            raise ifc.InterfaceRefused("CodeHost", "revoke_approval",
                                       ifc.INTENT_KEY_REQUIRED)
        self.pr_state(number)
        self.approvals.pop(number, None)
        return ifc.Delivery("read_back", key=intent_key,
                            remote_id=f"revoke-{number}")

    def lookup_by_key(self, intent_key):
        if not intent_key:
            raise ifc.InterfaceRefused("CodeHost", "lookup_by_key",
                                       ifc.ARGUMENT_MISSING)
        if intent_key not in self.keys:
            raise ifc.InterfaceRefused("CodeHost", "lookup_by_key",
                                       ifc.KEY_LOOKUP_MISSING, intent_key)
        return self.keys[intent_key]

    def list_prs(self, base_ref):
        if not base_ref:
            raise ifc.InterfaceRefused("CodeHost", "list_prs",
                                       ifc.ARGUMENT_MISSING)
        return [view for view in self.prs.values()
                if view.base_ref == base_ref and view.state == "open"]

    def read_pr_comments(self, number):
        self.pr_state(number)
        return list(self.comments.get(number, ()))

    # -- the branch's rules and its runs ------------------------------------
    def required_checks(self, ref):
        if not ref:
            raise ifc.InterfaceRefused("CodeHost", "required_checks",
                                       ifc.ARGUMENT_MISSING)
        self.read_head(ref)
        return ["pinned-check", "suites"]

    def read_settings(self, ref):
        """The ref's restrictions; an unknown ref is refused, never "none"."""
        if not ref:
            raise ifc.InterfaceRefused("CodeHost", "read_settings",
                                       ifc.ARGUMENT_MISSING)
        stated = self.settings.get(ref)
        if stated is None:
            raise ifc.InterfaceRefused("CodeHost", "read_settings",
                                       ifc.ADAPTER_UNKNOWN, ref)
        return [ifc.SettingView(name, state, value)
                for name, (state, value) in sorted(stated.items())]

    def runs_for_commit(self, repo, sha):
        if not repo or not sha:
            raise ifc.InterfaceRefused("CodeHost", "runs_for_commit",
                                       ifc.ARGUMENT_MISSING)
        return [run for run in self.runs.values() if run.sha == sha]

    def read_run(self, run_id):
        if not run_id:
            raise ifc.InterfaceRefused("CodeHost", "read_run",
                                       ifc.ARGUMENT_MISSING)
        if run_id not in self.runs:
            raise ifc.InterfaceRefused("CodeHost", "read_run",
                                       ifc.ADAPTER_UNKNOWN, run_id)
        return self.runs[run_id]

    def validate_delivery(self, repo, number, expected):
        if not repo or not number or expected is None:
            raise ifc.InterfaceRefused("CodeHost", "validate_delivery",
                                       ifc.ARGUMENT_MISSING)
        self.pr_state(number)
        return expected
