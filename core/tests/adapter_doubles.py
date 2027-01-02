#!/usr/bin/env python3
"""adapter_doubles — TEST CODE ONLY: a strict CodeHost and a strict tracker.

They exist for one reason: the contract suite's success calls must not lean on
bench data. Each double starts **empty** — one base branch, one blob on it, one
run and one ticket, all declared through the documented `contract_seed()` hook —
and everything else the suite reads it builds through the interface itself. The
host uses 40-character SHAs, refuses a SHA it does not know, and pins both the
head and the base on a merge and an approval.

Not S5's and not S-PLN's implementation: no git, no network, no policy.
"""
import hashlib
import os
import sys

_HERE = os.path.dirname(os.path.abspath(__file__))
_CORE = os.path.dirname(_HERE)
if _CORE not in sys.path:
    sys.path.insert(0, _CORE)

import interfaces as ifc  # noqa: E402

#: One merged pull request as the reads beside the frozen interface answer it
#: (`gov/item_receipts.py` asks `list_merged_prs`, whose rows carry a time).
_Merged = __import__("collections").namedtuple("_Merged",
                                              "number view merged_at",
                                              defaults=("",))

BASE_REF = "integration/s1"
TICKET = "PROJ-1"
# What publish_plan takes as its expected_version for a first publish: the
# version a home that holds no plan answers with.
FIRST_VERSION = ""


def sha_of(text):
    """A real 40-character SHA the host can look up and refuse."""
    return hashlib.sha1(text.encode("utf-8")).hexdigest()


BASE_SHA = sha_of("the base commit")
HEAD_SHA = sha_of("a second commit on the suite's branch")
RUN_ID = "run-1"


#: A counted rule stated `present` has something behind it (a rule with no text
#: has no effect, and the settings preflight refuses it as absent).
_COUNTED_VALUE = {"required_checks": "pinned-check", "required_approvals": "1",
                  "governor_approval": "1"}


class StrictCodeHost:
    """A host that knows only what the seed declares, with real ancestry.

    Commits have parents, a branch moves only forward (a fast-forward), a pull
    request needs a commit its base does not have, and a merge makes a merge
    commit whose parents are the base and the head. Nothing arrives from a
    fixture except the base branch, its one descendant and one blob and run.
    """

    def __init__(self):
        self.refs = {BASE_REF: BASE_SHA}
        self.shas = {BASE_SHA, HEAD_SHA}
        self.parents = {BASE_SHA: (), HEAD_SHA: (BASE_SHA,)}
        self.blobs = {(BASE_SHA, "AGENTS.md"): b"the base blob"}
        self.trees = {sha: "tree-" + sha[:12] for sha in self.shas}
        self.prs = {}
        self.keys = {}
        self.comments = {}
        self.runs = {
            RUN_ID: ifc.RunView(RUN_ID, BASE_SHA, "success", jobs=("suites",),
                                started_at="2026-12-24T09:00:00Z"),
            "run-2": ifc.RunView("run-2", BASE_SHA, "success", jobs=("suites",),
                                 started_at="2026-12-24T10:00:00Z"),
        }
        self._number = 0
        self._commit = 0
        self.open_pairs = set()

    def _commit_of(self, rev):
        if rev in self.shas:
            return rev
        return self.refs.get(rev)

    def _ancestor(self, older, newer):
        """True when `older` is `newer` or one of its ancestors."""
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

    def contract_seed(self):
        return {"base_ref": BASE_REF, "base_sha": BASE_SHA,
                "head_sha": HEAD_SHA, "blob_path": "AGENTS.md",
                "run_id": RUN_ID, "repo": "example/repo",
                "run_ids": (RUN_ID, "run-2"), "run_commit": BASE_SHA,
                "count_settings": ("required_approvals",),
                "host_settings": {"main": {"no_direct_push": "present",
                                           "owner_only_merge": "present",
                                           "pr_only": "present",
                                           "required_checks": "present",
                                           "no_force_push": "present",
                                           "no_deletion": "present",
                                           "governor_approval": "present",
                                           "required_approvals": "present"},
                                  BASE_REF: {"pr_only": "present",
                                             "required_checks": "present",
                                             "no_force_push": "present",
                                             "no_deletion": "present",
                                             "governor_approval": "present",
                                             "required_approvals": "present"},
                                  "release/1.0": {"pr_only": "present",
                                                  "no_force_push": "present"}},
                "host_patterns": {"release/*": {"pr_only": "present",
                                                "no_force_push": "present"}}}

    # -- refs -------------------------------------------------------------
    def _known(self, rev):
        return rev in self.refs or rev in self.shas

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
        if not self._known(rev):
            raise ifc.InterfaceRefused("CodeHost", "tree_of",
                                       ifc.ADAPTER_UNKNOWN, rev)
        return self.trees[rev if rev in self.shas else self.refs[rev]]

    def read_blob(self, rev, path):
        if not rev or not path:
            raise ifc.InterfaceRefused("CodeHost", "read_blob",
                                       ifc.ARGUMENT_MISSING)
        if not self._known(rev):
            raise ifc.InterfaceRefused("CodeHost", "read_blob",
                                       ifc.ADAPTER_UNKNOWN, rev)
        sha = rev if rev in self.shas else self.refs[rev]
        if (sha, path) not in self.blobs:
            missing = ifc.InterfaceRefused("CodeHost", "read_blob",
                                           ifc.ADAPTER_UNKNOWN, path)
            # the platform's own 404 shape: a stated absence, not a failed read
            missing.not_found = True
            raise missing
        return self.blobs[(sha, path)]

    def compare(self, base_ref, head_ref):
        if not base_ref or not head_ref:
            raise ifc.InterfaceRefused("CodeHost", "compare",
                                       ifc.ARGUMENT_MISSING)
        for ref in (base_ref, head_ref):
            if ref not in self.refs:
                raise ifc.InterfaceRefused("CodeHost", "compare",
                                           ifc.ADAPTER_UNKNOWN, ref)
        return ifc.Compare(base_ref, head_ref,
                           self.refs[base_ref] == self.refs[head_ref])

    def create_branch(self, name, rev, intent_key):
        if not name or not rev:
            raise ifc.InterfaceRefused("CodeHost", "create_branch",
                                       ifc.ARGUMENT_MISSING)
        if not intent_key:
            raise ifc.InterfaceRefused("CodeHost", "create_branch",
                                       ifc.INTENT_KEY_REQUIRED)
        if not self._known(rev):
            raise ifc.InterfaceRefused("CodeHost", "create_branch",
                                       ifc.ADAPTER_UNKNOWN, rev)
        if name in self.refs:
            raise ifc.InterfaceRefused("CodeHost", "create_branch",
                                       ifc.BRANCH_EXISTS, name)
        sha = rev if rev in self.shas else self.refs[rev]
        self.refs[name] = sha
        self.keys[intent_key] = ifc.Found(intent_key, name, "branch")
        return ifc.RefWrite(name, sha, True, intent_key)

    def update_branch(self, name, rev, expected_sha, intent_key):
        if not name or not rev or not expected_sha:
            raise ifc.InterfaceRefused("CodeHost", "update_branch",
                                       ifc.ARGUMENT_MISSING)
        if not intent_key:
            raise ifc.InterfaceRefused("CodeHost", "update_branch",
                                       ifc.INTENT_KEY_REQUIRED)
        if name not in self.refs:
            raise ifc.InterfaceRefused("CodeHost", "update_branch",
                                       ifc.BRANCH_MISSING, name)
        if not self._known(rev):
            raise ifc.InterfaceRefused("CodeHost", "update_branch",
                                       ifc.ADAPTER_UNKNOWN, rev)
        if self.refs[name] != expected_sha:
            raise ifc.InterfaceRefused("CodeHost", "update_branch",
                                       ifc.HEAD_MOVED, self.refs[name])
        sha = rev if rev in self.shas else self.refs[rev]
        if not self._ancestor(self.refs[name], sha):
            raise ifc.InterfaceRefused("CodeHost", "update_branch",
                                       ifc.ADAPTER_REFUSED,
                                       "the move is not a fast-forward")
        self.refs[name] = sha
        return ifc.RefWrite(name, sha, False, intent_key)

    # -- pull requests ----------------------------------------------------
    def open_pr(self, head_ref, base_ref, title, body, intent_key):
        if not head_ref or not base_ref or not title:
            raise ifc.InterfaceRefused("CodeHost", "open_pr",
                                       ifc.ARGUMENT_MISSING)
        if not intent_key:
            raise ifc.InterfaceRefused("CodeHost", "open_pr",
                                       ifc.INTENT_KEY_REQUIRED)
        for ref in (head_ref, base_ref):
            if ref not in self.refs:
                raise ifc.InterfaceRefused("CodeHost", "open_pr",
                                           ifc.ADAPTER_UNKNOWN, ref)
        if self._ancestor(self.refs[head_ref], self.refs[base_ref]):
            raise ifc.InterfaceRefused("CodeHost", "open_pr",
                                       ifc.ADAPTER_REFUSED,
                                       "no commits between the base and the "
                                       "head")
        pair = (head_ref, base_ref)
        if pair in self.open_pairs:
            raise ifc.InterfaceRefused("CodeHost", "open_pr",
                                       ifc.ADAPTER_REFUSED,
                                       "a pull request is already open for "
                                       "this head and base branch")
        self.open_pairs.add(pair)
        self._number += 1
        view = ifc.PrView("example/repo", self._number, head_ref,
                          self.refs[head_ref], base_ref, self.refs[base_ref],
                          "author", "open", True)
        self.prs[self._number] = view
        self.comments[self._number] = []
        self.keys[intent_key] = ifc.Found(intent_key, str(self._number), "pr")
        return self._number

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
                                       f"composed on {expected_base}, found "
                                       f"{view.base_sha}")
        if view.head_sha != expected_head:
            raise ifc.InterfaceRefused("CodeHost", "merge", ifc.HEAD_MOVED,
                                       f"expected {expected_head}, found "
                                       f"{view.head_sha}")
        merged = self._new_commit((view.base_sha, view.head_sha))
        self.refs[view.base_ref] = merged
        import dataclasses
        self.prs[number] = dataclasses.replace(view, state="merged",
                                               merge_sha=merged)
        self.keys[intent_key] = ifc.Found(intent_key, str(number), "merge")
        return merged

    def post_check(self, sha, name, state, summary, intent_key):
        if not sha or not name:
            raise ifc.InterfaceRefused("CodeHost", "post_check",
                                       ifc.ARGUMENT_MISSING)
        if state not in ("success", "failure", "pending"):
            raise ifc.InterfaceRefused("CodeHost", "post_check",
                                       ifc.CHECK_REFUSED, state)
        if not intent_key:
            raise ifc.InterfaceRefused("CodeHost", "post_check",
                                       ifc.INTENT_KEY_REQUIRED)
        if not self._known(sha):
            raise ifc.InterfaceRefused("CodeHost", "post_check",
                                       ifc.CHECK_REFUSED, sha)
        self.keys[intent_key] = ifc.Found(intent_key, "check-" + name, "check")
        return ifc.Delivery("written", key=intent_key,
                            remote_id="check-" + name)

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
                                       f"expected {expected_head}, found "
                                       f"{view.head_sha}")
        self.keys[intent_key] = ifc.Found(intent_key, "approval-%d" % number,
                                          "approval")
        return ifc.Delivery("written", key=intent_key,
                            remote_id="approval-%d" % number)

    def revoke_approval(self, number, intent_key):
        if not number:
            raise ifc.InterfaceRefused("CodeHost", "revoke_approval",
                                       ifc.ARGUMENT_MISSING)
        if not intent_key:
            raise ifc.InterfaceRefused("CodeHost", "revoke_approval",
                                       ifc.INTENT_KEY_REQUIRED)
        self.pr_state(number)
        return ifc.Delivery("written", key=intent_key)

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
        return [view for view in self.prs.values() if view.base_ref == base_ref]

    def list_merged_prs(self, base_ref, head_ref):
        """The reads `gov/item_receipts.py` asks beside the frozen interface."""
        if not base_ref or not head_ref:
            raise ifc.InterfaceRefused("CodeHost", "list_merged_prs",
                                       ifc.ARGUMENT_MISSING)
        out = []
        for view in self.prs.values():
            if view.base_ref != base_ref or view.head_ref != head_ref:
                continue
            if str(getattr(view, "state", "")).lower() != "merged":
                continue
            out.append(_Merged(int(view.number), view))
        return tuple(out)

    def commit_of(self, rev):
        if not rev:
            raise ifc.InterfaceRefused("CodeHost", "commit_of",
                                       ifc.ARGUMENT_MISSING)
        return str(rev)

    def read_pr_comments(self, number):
        self.pr_state(number)
        return list(self.comments.get(number, []))

    def required_checks(self, ref):
        if not ref:
            raise ifc.InterfaceRefused("CodeHost", "required_checks",
                                       ifc.ARGUMENT_MISSING)
        return ["pinned-check", "suites"]

    def read_settings(self, ref):
        """The restrictions of the base ref it knows; a pattern's weakest answer."""
        if not ref:
            raise ifc.InterfaceRefused("CodeHost", "read_settings",
                                       ifc.ARGUMENT_MISSING)
        seed = self.contract_seed()
        if ref.endswith("*") and "*" not in ref[:-1]:
            prefix = ref[:-1]
            states = {}
            rank = {"absent": 0, "unknown": 1, "present": 2}
            for name, stated in seed["host_settings"].items():
                if not name.startswith(prefix):
                    continue
                for setting, state in stated.items():
                    if setting not in states or rank.get(state, 1) < rank.get(
                            states[setting], 1):
                        states[setting] = state
            return [ifc.SettingView(name, state, _COUNTED_VALUE.get(name)
                                    if state == "present" else None)
                    for name, state in sorted(states.items())]
        stated = seed["host_settings"].get(ref)
        if stated is None:
            raise ifc.InterfaceRefused("CodeHost", "read_settings",
                                       ifc.ADAPTER_UNKNOWN, ref)
        return [ifc.SettingView(name, state, _COUNTED_VALUE.get(name)
                                if state == "present" else None)
                for name, state in sorted(stated.items())]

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


class StrictTracker:
    """A tracker whose only preloaded rows are the seeded tickets.

    Six tickets besides the seeded one: three more open ones, two that close a
    dependency cycle (declared as the fixture's cycle in `contract_seed()`), and
    two finished ones that a board read must leave out. The tracker judges
    nothing: a blocked ticket and a cycle member come back like any other.
    """

    def __init__(self):
        self.tickets = {
            TICKET: ifc.TicketView(TICKET, "In Progress", 0,
                                   title="the seeded ticket", body="the body"),
            "PROJ-2": ifc.TicketView("PROJ-2", "CODING", 0),
            "PROJ-3": ifc.TicketView("PROJ-3", "CODING", 0,
                                     dependencies=(TICKET,)),
            "PROJ-4": ifc.TicketView("PROJ-4", "CODING", 0,
                                     dependencies=("PROJ-5",)),
            "PROJ-5": ifc.TicketView("PROJ-5", "CODING", 0,
                                     dependencies=("PROJ-4",)),
            "PROJ-6": ifc.TicketView("PROJ-6", "DONE", 3),
            "PROJ-8": ifc.TicketView("PROJ-8", "DONE", 3),
            "PROJ-9": ifc.TicketView("PROJ-9", "DONE", 3),
        }
        self.comments = {}
        self.plans = {TICKET: ifc.PlanView("comment:1", "d", "v1")}
        self._plan_writes = 100
        self.fields = {}
        self.fields_by_key = {}
        self.keys = {}
        self._comment = 0

    def contract_seed(self):
        return {"ticket_key": TICKET,
                "planless_key": "PROJ-2",
                "board_keys": ("PROJ-1", "PROJ-6", "PROJ-8", "PROJ-9",
                               "PROJ-3", "PROJ-4", "PROJ-5"),
                "open_keys": ("PROJ-1", "PROJ-3", "PROJ-4", "PROJ-5"),
                "cycle_keys": ("PROJ-4", "PROJ-5"),
                "blocked_pairs": (("PROJ-3", TICKET),),
                "unreadable_link_key": "PROJ-11",
                "unwritable_field": "estimate",
                "second_ticket_key": "PROJ-3",
                "field_name": "assignment",
                "raw_states": {TICKET: "In Progress"},
                "tracker_settings": {"done_statuses": "present",
                                     "owner_only:Done": "present",
                                     "owner_only:Won't Do": "present",
                                     "transition_automations_off": "present",
                                     "smart_commits_off": "unknown"}}

    def _ticket(self, key):
        if not key:
            raise ifc.InterfaceRefused("TrackerAdapter", "read_ticket",
                                       ifc.ARGUMENT_MISSING)
        if key == "PROJ-11":
            raise ifc.InterfaceRefused("TrackerAdapter", "read_ticket",
                                       ifc.ADAPTER_UNKNOWN,
                                       "PROJ-11: its link cannot be read")
        ticket = self.tickets.get(key)
        if ticket is None:
            raise ifc.InterfaceRefused("TrackerAdapter", "read_ticket",
                                       ifc.ADAPTER_UNKNOWN, key)
        return ticket

    def read_ticket(self, key):
        return self._ticket(key)

    def list_ready(self, query):
        if not query or not query.get("keys"):
            raise ifc.InterfaceRefused("TrackerAdapter", "list_ready",
                                       ifc.ADAPTER_UNKNOWN,
                                       "no selection in the query")
        page = query.get("page") or 1
        size = query.get("page_size") or 50
        board = [self.tickets[key] for key in query["keys"]
                 if key in self.tickets
                 and key not in ("PROJ-6", "PROJ-8", "PROJ-9")]
        return board[(page - 1) * size:page * size]

    def read_settings(self):
        stated = self.contract_seed()["tracker_settings"]
        values = {"done_statuses": "Done\nWon't Do",
                  "owner_only:Done": "owner only",
                  "owner_only:Won't Do": "owner only"}
        return [ifc.SettingView(name, state, values.get(name))
                for name, state in sorted(stated.items())]

    def set_field(self, key, field, value, expected_version, intent_key):
        """One value per ticket and field, over the version that was read."""
        if not key or not field or not value:
            raise ifc.InterfaceRefused("TrackerAdapter", "set_field",
                                       ifc.ARGUMENT_MISSING)
        if not intent_key:
            raise ifc.InterfaceRefused("TrackerAdapter", "set_field",
                                       ifc.INTENT_KEY_REQUIRED)
        self._ticket(key)
        if field != "assignment":
            raise ifc.InterfaceRefused("TrackerAdapter", "set_field",
                                       ifc.ADAPTER_REFUSED, field)
        spent = self.fields_by_key.get(intent_key)
        if spent is not None:
            if spent != (key, field, value):
                raise ifc.InterfaceRefused("TrackerAdapter", "set_field",
                                           ifc.DUPLICATE_EVENT,
                                           f"{intent_key} already wrote another")
            return self._field_delivery(key, field, value, intent_key)
        current = self.fields.setdefault((key, field),
                                         {"value": "", "version": "0"})
        if current["version"] != expected_version:
            raise ifc.InterfaceRefused("TrackerAdapter", "set_field",
                                       ifc.VERSION_CONFLICT,
                                       f"the field is at version "
                                       f"{current['version']!r}")
        current["value"] = value
        current["version"] = str(int(current["version"] or 0) + 1)
        self.fields_by_key[intent_key] = (key, field, value)
        self._comment += 1
        self.comments.setdefault(key, []).append(
            ifc.Comment("c-%d" % self._comment, "author-1", "t", body=value,
                        key=intent_key))
        return self._field_delivery(key, field, value, intent_key)

    def _field_delivery(self, key, field, value, intent_key):
        remote_id = "field:%s:%s" % (key, field)
        self.keys[intent_key] = ifc.Found(
            intent_key, remote_id, "field",
            body_hash=hashlib.sha256(
                self.fields[(key, field)]["value"].encode("utf-8")).hexdigest())
        return ifc.Delivery("read_back", key=intent_key, remote_id=remote_id,
                            read_back=value)

    def read_field(self, key, field):
        if not key or not field:
            raise ifc.InterfaceRefused("TrackerAdapter", "read_field",
                                       ifc.ARGUMENT_MISSING)
        self._ticket(key)
        if field != "assignment":
            raise ifc.InterfaceRefused("TrackerAdapter", "read_field",
                                       ifc.ADAPTER_REFUSED, field)
        current = self.fields.setdefault((key, field),
                                         {"value": "", "version": "0"})
        return ifc.FieldView(current["value"], current["version"])

    def comment(self, key, body, intent_key):
        if not key or not body:
            raise ifc.InterfaceRefused("TrackerAdapter", "comment",
                                       ifc.ARGUMENT_MISSING)
        if not intent_key:
            raise ifc.InterfaceRefused("TrackerAdapter", "comment",
                                       ifc.INTENT_KEY_REQUIRED)
        self._ticket(key)
        spent = self.keys.get(intent_key)
        if spent is not None and spent.kind == "comment":
            return ifc.Delivery("read_back", key=intent_key,
                                remote_id=spent.remote_id, read_back=body)
        self._comment += 1
        # the author the platform states for a comment it received: a test sets
        # `author` to answer what the real service answers, and nothing in the
        # product reads a declared name instead. The body posted carries its
        # intent key's last line, as the shipped Jira adapter posts one, so the
        # writer's lookup finds the content hash it wrote (`remote_writes`).
        # the key line is appended once, as the shipped adapter appends it; a
        # body that already carries its key (the anchor writes its own) is
        # posted verbatim, or the platform would hold two
        posted = (body if intent_key and intent_key in (body or "")
                  else body.rstrip(chr(10)) + (chr(10)
                                               if (body or "").strip() else "")
                  + intent_key)
        comment = ifc.Comment("c-%d" % self._comment,
                              str(getattr(self, "author", "author")),
                              "2026-12-22T00:00:00", body=posted,
                              key=intent_key)
        self.comments.setdefault(key, []).append(comment)
        # the key line the shipped adapter appends at post time is part of the
        # object the platform holds, so the writer's lookup finds the content it
        # wrote; the listing keeps the caller's text for the tests that read it
        self.keys[intent_key] = ifc.Found(
            intent_key, comment.comment_id, "comment",
            body_hash=hashlib.sha256(posted.encode("utf-8")).hexdigest())
        return ifc.Delivery("read_back", key=intent_key,
                            remote_id=comment.comment_id, read_back=posted)

    def transition(self, key, state, source_id, intent_key):
        if not key or not source_id:
            raise ifc.InterfaceRefused("TrackerAdapter", "transition",
                                       ifc.ARGUMENT_MISSING)
        if not intent_key:
            raise ifc.InterfaceRefused("TrackerAdapter", "transition",
                                       ifc.INTENT_KEY_REQUIRED)
        ticket = self._ticket(key)
        current = "CODING" if ticket.state == "In Progress" else ticket.state
        if not _transition_allowed(current, state):
            raise ifc.InterfaceRefused("TrackerAdapter", "transition",
                                       ifc.ILLEGAL_TRANSITION, state)
        self.tickets[key] = ifc.TicketView(
            ticket.key, state, ticket.revision + 1, title=ticket.title,
            body=ticket.body, dependencies=ticket.dependencies)
        self.keys[intent_key] = ifc.Found(intent_key, "transition-" + key,
                                          "transition")
        return ifc.Delivery("read_back", key=intent_key,
                            read_back=state)

    def lookup_by_key(self, intent_key):
        if not intent_key:
            raise ifc.InterfaceRefused("TrackerAdapter", "lookup_by_key",
                                       ifc.ARGUMENT_MISSING)
        if intent_key not in self.keys:
            raise ifc.InterfaceRefused("TrackerAdapter", "lookup_by_key",
                                       ifc.KEY_LOOKUP_MISSING, intent_key)
        return self.keys[intent_key]

    def read_comments(self, key):
        if not key:
            raise ifc.InterfaceRefused("TrackerAdapter", "read_comments",
                                       ifc.ARGUMENT_MISSING)
        return list(self.comments.get(key, ()))

    def publish_plan(self, key, plan, expected_version, intent_key):
        if not key:
            raise ifc.InterfaceRefused("TrackerAdapter", "publish_plan",
                                       ifc.ARGUMENT_MISSING)
        if not intent_key:
            raise ifc.InterfaceRefused("TrackerAdapter", "publish_plan",
                                       ifc.INTENT_KEY_REQUIRED)
        self._ticket(key)
        current = self.plans.get(key)
        version = FIRST_VERSION if current is None else current.version
        if version != expected_version:
            raise ifc.InterfaceRefused("TrackerAdapter", "publish_plan",
                                       ifc.VERSION_CONFLICT,
                                       f"the tracker is at {version!r}")
        self.plans[key] = self._stored_plan(key, plan)
        self.keys[intent_key] = ifc.Found(intent_key, "plan-" + key, "plan")
        return ifc.Delivery("read_back", key=intent_key,
                            read_back=plan.digest)

    def _stored_plan(self, key, plan):
        """A published plan names a locator, as a platform ids what it created."""
        # the platform gives the plan its own locator **and its own token**, so
        # the token moves on every publish and an old token is a lost update
        self._plan_writes += 1
        locator = plan.locator or "comment:%s-%d" % (key.lower(),
                                                     self._plan_writes)
        return ifc.PlanView(locator, plan.digest,
                            "v%d" % self._plan_writes, plan.body)

    def read_plan(self, key):
        if not key:
            raise ifc.InterfaceRefused("TrackerAdapter", "read_plan",
                                       ifc.ARGUMENT_MISSING)
        plan = self.plans.get(key)
        if plan is not None:
            return plan
        if key in self.tickets:
            return ifc.PlanView("", "", FIRST_VERSION, None)
        raise ifc.InterfaceRefused("TrackerAdapter", "read_plan",
                                   ifc.ADAPTER_UNKNOWN, key)

    def validate_delivery(self, key, expected):
        if not key or expected is None:
            raise ifc.InterfaceRefused("TrackerAdapter", "validate_delivery",
                                       ifc.ARGUMENT_MISSING)
        found = self.lookup_by_key(expected.key) if expected.key else None
        if found is None or (expected.remote_id
                             and found.remote_id != expected.remote_id):
            raise ifc.InterfaceRefused("TrackerAdapter", "validate_delivery",
                                       ifc.ADAPTER_UNKNOWN, key)
        return expected

    def principal_account(self):
        """The account this fake's own writes go as: `author`, as the real one answers.

        The shipped adapter answers the platform's "myself" call; the fake's own
        posts carry `author` as their author id, so that is what it is
        authenticated as. `""` is "the platform cannot state it" — the drift
        then names the identity as not checked (LED-4#0), never a silent pass.
        """
        return str(getattr(self, "author", "author") or "")


_TICKET_STATES = ("PLAN_DRAFT", "PLAN_PUBLISHED", "PLAN_VERIFIED", "CODING",
                  "VERIFY", "REVIEW", "INTEGRATE", "DONE")

# The ticket table the repository's ledger speaks (state_schema.TICKET_TRANSITIONS).
_TICKET_TRANSITIONS = {
    "PLAN_DRAFT": ("PLAN_PUBLISHED",),
    "PLAN_PUBLISHED": ("PLAN_VERIFIED", "PLAN_DRAFT"),
    "PLAN_VERIFIED": ("CODING", "PLAN_DRAFT"),
    "CODING": ("VERIFY", "PLAN_VERIFIED"),
    "VERIFY": ("REVIEW", "CODING"),
    "REVIEW": ("INTEGRATE", "CODING"),
    "INTEGRATE": ("DONE", "CODING"),
    "DONE": (),
}


def _transition_allowed(from_state, to_state):
    return (to_state in _TICKET_STATES
            and (to_state == from_state
                 or to_state in _TICKET_TRANSITIONS.get(from_state, ())))
