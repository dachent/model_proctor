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
        # What a ref created under a pattern would be born with, and so what the
        # pattern's weakest answer has to account for.
        self.pattern_future = {"release/*": {"no_force_push": "absent"}}
        self.prs = {}
        self.comments = {}
        self.keys = {}
        self.checks = []
        self.approvals = {}
        #: every write the host was asked for, in order: (call, number, ...)
        self.writes = []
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
                "count_settings": ("required_approvals",),
                "host_settings": {ref: {name: state
                                        for name, (state, _value) in stated.items()}
                                  for ref, stated in self.settings.items()},
                "host_patterns": {
                    "release/*": {"pr_only": "present",
                                  "required_checks": "present",
                                  "no_force_push": "absent",
                                  "no_deletion": "present"}}}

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
            # the platform's own answer for a file it does not hold: a stated
            # 404. The port marks it (`not_found`) so a reader can tell "no such
            # file" from a host that could not answer (STANDING's fact).
            refusal = ifc.InterfaceRefused("CodeHost", "read_blob",
                                           ifc.ADAPTER_UNKNOWN, path)
            refusal.not_found = True
            raise refusal
        return self.blobs[(sha, path)]

    def compare(self, base_ref, head_ref):
        """Up to date, and how far ahead or behind, by walking the ancestry."""
        if not base_ref or not head_ref:
            raise ifc.InterfaceRefused("CodeHost", "compare",
                                       ifc.ARGUMENT_MISSING)
        base = self._commit_of(base_ref)
        head = self._commit_of(head_ref)
        if base is None or head is None:
            raise ifc.InterfaceRefused("CodeHost", "compare", ifc.ADAPTER_UNKNOWN)
        behind = self._reachable(base) - self._reachable(head)
        ahead = self._reachable(head) - self._reachable(base)
        return ifc.Compare(base_ref, head_ref, not behind,
                           ahead=len(ahead), behind=len(behind))

    def _reachable(self, commit):
        """This commit and every ancestor of it."""
        seen = set()
        stack = [commit]
        while stack:
            current = stack.pop()
            if current in seen:
                continue
            seen.add(current)
            stack.extend(self.parents.get(current, ()))
        return seen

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
        """One pull request per intent key, with a commit its base does not have."""
        if not head_ref or not base_ref or not title:
            raise ifc.InterfaceRefused("CodeHost", "open_pr",
                                       ifc.ARGUMENT_MISSING)
        if not intent_key:
            raise ifc.InterfaceRefused("CodeHost", "open_pr",
                                       ifc.INTENT_KEY_REQUIRED)
        spent = self.keys.get(intent_key)
        if spent is not None and spent.kind == "pr":
            return int(spent.remote_id)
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
        """The PR as the host reads it now: heads, approvals and settings of now.

        A merged PR is **frozen**: its heads and approvals are the ones the merge
        was made on, and a later push moves nothing that was merged.
        """
        if not number:
            raise ifc.InterfaceRefused("CodeHost", "pr_state",
                                       ifc.ARGUMENT_MISSING)
        stored = self.prs.get(number)
        if stored is None:
            raise ifc.InterfaceRefused("CodeHost", "pr_state",
                                       ifc.ADAPTER_UNKNOWN, number)
        if stored.state == "merged":
            return stored
        head = self.refs.get(stored.head_ref, stored.head_sha)
        base = self.refs.get(stored.base_ref, stored.base_sha)
        approved = self.approvals.get(number, {})
        return ifc.PrView(stored.repo, stored.number, stored.head_ref, head,
                          stored.base_ref, base, stored.author_id,
                          stored.state, stored.mergeable, stored.merge_sha,
                          tuple(sorted(approved.get(head, ()))),
                          stored.checks)

    def merge(self, number, expected_head, expected_base, message, intent_key):
        """A merge pinned to the head the PR has now and the base it composes on."""
        if not expected_head or not expected_base:
            raise ifc.InterfaceRefused("CodeHost", "merge",
                                       ifc.ARGUMENT_MISSING)
        if not intent_key:
            raise ifc.InterfaceRefused("CodeHost", "merge",
                                       ifc.INTENT_KEY_REQUIRED)
        view = self.pr_state(number)
        if view.state == "merged":
            raise ifc.InterfaceRefused("CodeHost", "merge", ifc.ADAPTER_REFUSED,
                                       f"{number} is already merged at "
                                       f"{view.merge_sha}")
        if view.base_sha != expected_base:
            raise ifc.InterfaceRefused("CodeHost", "merge", ifc.BASE_MOVED,
                                       f"composed on {expected_base}, "
                                       f"found {view.base_sha}")
        if view.head_sha != expected_head:
            raise ifc.InterfaceRefused("CodeHost", "merge", ifc.HEAD_MOVED,
                                       f"expected {expected_head}, "
                                       f"found {view.head_sha}")
        merge_commit = self._new_commit((view.base_sha, view.head_sha))
        # the base moves with the merge; the PR keeps its head ref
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
        """An approval is of a **head**; it shows in that head's pr_state."""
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
        self.writes.append(("approve", int(number), intent_key))
        approved = self.approvals.setdefault(number, {}).setdefault(
            expected_head, [])
        if "governor" not in approved:
            approved.append("governor")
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
        view = self.pr_state(number)
        self.writes.append(("revoke", int(number), intent_key))
        self.approvals.pop(number, None)
        # the real hosts post their withdrawal as the same object the approval
        # is -- the bar's own verdict at that head -- under the caller's intent
        # key (hosts.py `revoke_approval`), so the key answers a look-up here
        # too, in the approval's own kind (r16)
        self.checks.append((view.head_sha, "bar-withdrawn", "failure"))
        self.keys[intent_key] = ifc.Found(intent_key, f"check-revoke-{number}",
                                          "approval")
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
        """The open PRs on a base, each read as the host holds it **now**."""
        if not base_ref:
            raise ifc.InterfaceRefused("CodeHost", "list_prs",
                                       ifc.ARGUMENT_MISSING)
        return [self.pr_state(number) for number, view in sorted(self.prs.items())
                if view.base_ref == base_ref]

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
        """A ref's restrictions, or a pattern's weakest; an unknown ref is refused."""
        if not ref:
            raise ifc.InterfaceRefused("CodeHost", "read_settings",
                                       ifc.ARGUMENT_MISSING)
        if ref.endswith("*") and "*" not in ref[:-1]:
            return self._pattern(ref)
        stated = self.settings.get(ref)
        if stated is None:
            raise ifc.InterfaceRefused("CodeHost", "read_settings",
                                       ifc.ADAPTER_UNKNOWN, ref)
        return [ifc.SettingView(name, state, value)
                for name, (state, value) in sorted(stated.items())]

    def _pattern(self, pattern):
        """Per setting, the weakest over the matching refs and a ref to come.

        `absent` is weaker than `unknown`, and `unknown` weaker than `present`:
        a rule that holds on one branch under the pattern is no rule for the
        branches to come, and a setting nobody states under it is `unknown`
        (the host cannot tell).
        """
        prefix = pattern[:-1]
        matching = [stated for name, stated in self.settings.items()
                    if name.startswith(prefix)]
        future = self.pattern_future.get(pattern, {})
        names = {name for stated in matching for name in stated}
        names |= set(future)
        rank = {"absent": 0, "unknown": 1, "present": 2}
        out = []
        for name in sorted(names):
            # a matching ref that does not state the setting counts as `absent`:
            # a rule that one branch under the pattern lacks is no rule for it
            states = [stated[name][0] if name in stated else "absent"
                      for stated in matching]
            if name in future:
                states.append(future[name])
            weakest = min(states, key=lambda state: rank.get(state, 1))
            values = [stated[name][1] for stated in matching
                      if name in stated and stated[name][1]]
            out.append(ifc.SettingView(name, weakest,
                                       values[0] if values else None))
        return out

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
