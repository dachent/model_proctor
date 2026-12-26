#!/usr/bin/env python3
"""receipts — LED-3's issuer: the receipt the governor itself observed.

`core/receipt_store.py` is the store and its one reader rule. This module is the
**producer** the bar was missing: before the bar reads a PR head, the governor
observes that head and, when the observation is a pass, writes one receipt for
it. Nothing else issues: `origin` is `code_host_run`, the run result the code
host reports for the SHA, and the tree is the host's own tree id — never a hash
of ours and never the head's sha standing in for one.

What one observation is
=======================
For every configured target (a governed lane), the lane's branch is
`step/<lane>` (the branch `dispatch._bind_run` writes and `mint` binds):

  1. **the lane is the governor's own**: the ticket row carries that branch, and
     the newest `assignment_start` event for the ticket names the same branch.
     No assignment, no receipt — an assignment is how the governor says this run
     was its work, and a receipt without one would be a receipt for a lane
     nobody started;
  2. **one open PR** whose head is that branch (more than one is refused by
     name, none is a quiet `no_open_pr`);
  3. **the head, pinned**: the PR's state and the branch's head are read, and
     they must name one commit;
  4. **every run of that SHA, every attempt**: the host's list (its adapter
     pages to the end or refuses), then `read_run` for each id, so each run's
     jobs and state are the ones the host states now. A run whose `sha` is not
     the head refuses the observation (`run_other_head`);
  5. **the tree of the head** — the host's own answer, or, where the host
     states no tree id (Bitbucket Cloud's REST surface), git's own object for
     the commit: the governor's checkout (`repo_checkout`) is asked, a commit it
     does not hold is fetched from `origin` by that exact id, `git cat-file -t`
     must say `commit`, and `git rev-parse <id>^{tree}` is git's own tree. The
     evidence records which answered (`tree_source`); `tree_of()` is the one
     function, and the bar's receipt read uses the same one. No checkout, a
     fetch that fails, an object that is not a commit or a head that is not a
     commit id is `tree_unread`, and the head's sha is never substituted for a
     tree (S5's C5);
  6. **the required jobs**, from the base branch's own inventory
     (`bar/inventory.py`), exactly as the bar reads them;
  7. **the head again, and the branch again** after the runs and the tree were
     read: a head that moved between the observation and the write is
     `head_moved`, and the next tick issues for the new head. A moved head is a
     new receipt id; the old receipt still validates only for its own tree, so a
     different tree never passes on it.

Red or unfinished is no receipt
===============================
A passing receipt is written only when every run of the head succeeded and the
newest run names every required job `success`. A red or unfinished run writes
**no** receipt at all, and the reason is named on the report: the bar's reader
takes the newest row per acceptance item, so a failed row would shadow the
green one a later rerun of the same SHA produces, and the bar would keep
refusing a head that is green now. The bar re-reads the runs each tick
(`run_not_success`, `run_earlier_red`), so "no passing receipt" is what it sees
and what it says.

The evidence fields
===================
`ifc.Receipt`'s #121 fields are all filled from the observation, never from a
caller: `input_hash` is the head commit (git's own hash of the input tree),
`artifact_hash` is the canonical hash of the run evidence recorded here,
`provider_kind`/`provider_id` name the run the verdict was read from,
`terminal_status` is `passed`, `verified_tree` is the host's tree, and usage is
`unknown` — this stage reads no usage row, and a missing reading is UNKNOWN,
never a zero.

A spool request may ask, never supply
=====================================
Nothing here reads a request, a payload or a file: the receipt's fields come
from the host and the ledger. The store refuses `origin='spool'` on its own, and
a request that carries a receipt is refused by the spool's schema before it
reaches a row; both are shown in the lane's tests.

The kill between observe and write
==================================
`stage()` observes, then writes; `after_observe` is the documented seam a test
kills at. Nothing is durable before `ReceiptStore.issue`, whose row and ledger
event commit together, so a kill there leaves no receipt and the next tick
issues the same one.

Stdlib only, Python 3.10.
"""
import json
import os
import re
import subprocess
import sys
from typing import NamedTuple

_HERE = os.path.dirname(os.path.abspath(__file__))
_PKG = os.path.dirname(_HERE)
_REPO = os.path.dirname(os.path.dirname(_PKG))
_CORE = os.path.join(_REPO, "core")
_BAR = os.path.join(_PKG, "bar")
for _path in (_CORE, _BAR, _PKG):
    if _path not in sys.path:
        sys.path.insert(0, _path)

import interfaces as ifc  # noqa: E402

INTERFACE = "GovernorReceipts"
#: The registry reads a module's controls from here; this stage is the live
#: producer of the store's LED-3 rows, and the store ships their seeds.
CONTROLS = ()
#: One acceptance item for the bar's receipt: the head's required runs. It is
#: stable across heads, so the bar's newest-per-item rule compares like with
#: like, and it is not the ticket key (one receipt covers one ticket).
ITEM = "the required runs at the head"
ITEM_SLUG = "required-runs"
ORIGIN = "code_host_run"
ISSUER = "governor"
PASS_STATES = ("success", "green")
BRANCH_PREFIX = "step/"
#: A target's lane becomes one branch name the same way `dispatch` spells it.
ASSIGNMENT = "assignment_start"
#: A commit id, and nothing a shell could read as an option or a ref expression.
COMMIT = re.compile(r"[0-9a-f]{40}|[0-9a-f]{64}")

#: The stage's own reasons. Codes the bar also uses keep the bar's spelling, so
#: one report reads alike; the ones only this stage has say what the governor
#: observed (or could not).
REASONS = {
    "no_code_host": "no code host is built, so no run can be observed",
    "no_targets": "the configuration names no governed lane",
    "target_unread": "a configured target could not be read",
    "ticket_missing": "the target's ticket is not in the store",
    "lane_unbound": "the ticket is not bound to the lane's branch: no run "
                    "started on it, so nothing to receipt",
    "branch_shared": "more than one ticket is bound to the lane's branch, so a "
                     "receipt for it would cover two tickets",
    "no_assignment": "the governor minted no assignment for this ticket and "
                     "branch: the lane's start is not its own record",
    "prs_unread": "the open pull requests could not be listed",
    "pr_ambiguous": "more than one open pull request carries the lane's branch",
    "pr_unreadable": "the pull request could not be read",
    "pr_not_open": "the pull request is not open",
    "head_moved": "the head moved between the observation and the write: the "
                  "next tick observes the new head",
    "tree_unread": "the head's tree was not proved: the host states none and "
                   "the checkout could not",
    "run_unreadable": "a run of the head could not be read",
    "run_missing": "no run of the head exists",
    "run_other_head": "a run of this head's list names another commit",
    "run_ambiguous": "runs of the head carry no host order to pick between them",
    "run_not_success": "a run of the head did not succeed",
    "run_earlier_red": "an earlier run of this head is red",
    "inventory_missing": "the base states no required-job inventory",
    "inventory_unreadable": "the required-job inventory could not be read",
    "inventory_item": "the required-job inventory is malformed",
    "job_missing": "the run does not name a required job",
    "job_state_unknown": "a required job states no state",
    "job_not_success": "a required job did not succeed",
    "receipt_exists": "the store already holds a row for this receipt id",
    "receipt_unprovable": "the observation passed and the receipt was refused",
}


def _reason(code, subject="", detail=""):
    """One named state for the report; a code outside the table is a bug."""
    if code not in REASONS:
        raise ValueError("%r is not a receipts reason; known: %s"
                         % (code, ", ".join(sorted(REASONS))))
    return {"call": "receipts", "code": code, "subject": str(subject)[:200],
            "detail": str(detail)[:600], "text": REASONS[code]}


def branch_of(lane):
    """The branch a lane's work is pushed to, as `dispatch` spells it."""
    return BRANCH_PREFIX + str(lane or "").strip("/")


class Pending(NamedTuple):
    """One receipt the observation proved: every field, and nothing to fill in."""

    target: str
    lane: str
    branch: str
    number: int
    repo: str
    base_ref: str
    ticket_key: str
    acceptance_item: str
    assignment_id: str
    run_id: str
    provider_id: str
    head: str
    tree: str
    tree_source: str
    input_hash: str
    artifact_hash: str
    receipt_id: str
    runs: tuple


class Tree(NamedTuple):
    """The head's tree, where it came from, and why it is not here when it is not."""

    tree: str = ""
    source: str = ""       # "host" | "git object"
    host_none: bool = False
    why: str = ""


#: The governor's checkout: the folder `git` may read the head from.
CHECKOUT_KEY = "repo_checkout"
REMOTE = "origin"


def checkout_of(governor):
    """The checkout the configuration names, or None (WIRE-C's `repo_checkout`)."""
    value = getattr(governor, "checkout", None)
    if isinstance(value, str) and value.strip():
        return value.strip()
    config = getattr(governor, "config", None) or {}
    value = config.get(CHECKOUT_KEY)
    if isinstance(value, str) and value.strip():
        return value.strip()
    return None


def _git(where, *args, timeout=300):
    """git in `where`, never through an inherited `GIT_*` or a replace ref."""
    base = {key: value for key, value in os.environ.items()
            if not key.startswith("GIT_")}
    try:
        done = subprocess.run(
            ["git", "--no-replace-objects", "-C", str(where)]
            + [str(argument) for argument in args],
            capture_output=True, text=True, timeout=timeout, env=base)
    except (OSError, subprocess.SubprocessError) as exc:
        return None, "%s: %s" % (type(exc).__name__, exc)
    if done.returncode != 0:
        return None, ((done.stderr or "") + (done.stdout or "")).strip()[:300]
    return done.stdout.strip(), ""


def tree_of(host, rev, checkout=None):
    """The tree of `rev`: the host's answer, or git's own object for the commit.

    A host that states no tree id (Bitbucket Cloud's REST surface answers
    `not_implemented`) is not a host without trees: the commit id is a
    content-addressed name, so the tree is proved from the object itself. The
    governor's checkout is asked first; a commit it does not hold is fetched
    from origin by that exact id, `git cat-file -t` must say `commit`, and
    `git rev-parse <id>^{tree}` is git's own tree. `source` records which of the
    two answered, because the receipt's evidence must say how the tree was
    proved.
    """
    handler = getattr(host, "tree_of", None)
    if callable(handler):
        try:
            stated = handler(rev)
        except ifc.InterfaceRefused as exc:
            if exc.code != ifc.NOT_IMPLEMENTED:
                return Tree(why="the host's tree read refused: %s: %s"
                            % (exc.code, exc.detail or ""))
            stated = None
        except Exception as exc:               # noqa: BLE001 - not read
            return Tree(why="the host's tree read raised %s: %s"
                        % (type(exc).__name__, str(exc)[:200]))
        if isinstance(stated, str) and stated:
            return Tree(tree=stated, source="host")
        if stated is not None:
            return Tree(why="the host states no tree for the head")
        host_none = True
    else:
        host_none = True
    rev = str(rev or "").strip()
    if not COMMIT.fullmatch(rev):
        return Tree(host_none=host_none,
                    why="a tree is proved for a commit id, not %r"
                    % (rev[:40],))
    if not checkout:
        return Tree(host_none=host_none,
                    why="the host states no tree and the config names no %s"
                    % (CHECKOUT_KEY,))
    kind, why = _git(checkout, "cat-file", "-t", rev)
    if kind is None:
        fetched, fetch_why = _git(checkout, "fetch", "--no-tags", REMOTE, rev)
        if fetched is None:
            return Tree(host_none=host_none,
                        why="the head is in no local object and the fetch from "
                        "%s failed: %s" % (REMOTE, fetch_why or ""))
        kind, why = _git(checkout, "cat-file", "-t", rev)
    if kind != "commit":
        return Tree(host_none=host_none,
                    why="git does not hold %s as a commit (%s)"
                    % (rev[:12], (why or kind or "no answer")[:200]))
    tree, why = _git(checkout, "rev-parse", "--verify", rev + "^{tree}")
    if tree is None or not COMMIT.fullmatch(tree):
        return Tree(host_none=host_none,
                    why="git cannot read the tree of %s: %s"
                    % (rev[:12], (why or tree or "no answer")[:200]))
    return Tree(tree=tree, source="git object")


def assignment(conn, ticket, branch, lane=""):
    """The newest `assignment_start` for the ticket, when it names this branch."""
    for row in conn.execute(
            "SELECT payload FROM events WHERE entity_type=? AND ticket_key=? "
            "ORDER BY seq DESC", (ASSIGNMENT, ticket)):
        try:
            body = json.loads(row["payload"] or "{}")
        except ValueError:
            continue
        if not isinstance(body, dict):
            continue
        named = str(body.get("branch") or "")
        if named and named == branch:
            return body
        if not named and lane and str(body.get("lane") or "") == lane:
            return body
    return None


def _open_pr(host, base_ref, branch):
    """The one open PR whose head is the lane's branch; `(pr, reason)`."""
    try:
        listed = list(host.list_prs(base_ref) or ())
    except ifc.InterfaceRefused as exc:
        return None, _reason("prs_unread", base_ref, "%s: %s"
                             % (exc.code, exc.detail or ""))
    found = [one for one in listed
             if str(getattr(one, "head_ref", "")) == branch
             and str(getattr(one, "state", "")).lower() in ("open", "opened")]
    if len(found) > 1:
        return None, _reason("pr_ambiguous", branch,
                             "%d open pull requests carry it" % len(found))
    if not found:
        return None, None
    return found[0], None


def _runs(host, repo, head):
    """Every run the host reports for the SHA, each read back by id.

    The list is the host adapter's own paging (to its end, or a refusal), so a
    later page that was not read is never "all the runs"; `read_run` then gives
    each run's jobs as the host states them now.
    """
    try:
        listed = list(host.runs_for_commit(repo, head) or ())
    except ifc.InterfaceRefused as exc:
        return None, _reason("run_unreadable", head, "%s: %s"
                             % (exc.code, exc.detail or ""))
    read = []
    for one in listed:
        run_id = str(getattr(one, "run_id", "") or "")
        try:
            read.append(host.read_run(run_id))
        except ifc.InterfaceRefused as exc:
            return None, _reason("run_unreadable", run_id, "%s: %s"
                                 % (exc.code, exc.detail or ""))
    return read, None


def _required(host, base_ref):
    """The required job names the base branch's inventory states; `(names, why)`."""
    import inventory
    try:
        stock = inventory.read(host, base_ref)
    except inventory.InventoryRefused as exc:
        code = ("inventory_missing" if exc.code == ifc.ADAPTER_UNKNOWN
                else "inventory_unreadable")
        return None, _reason(code, base_ref, exc.detail or "")
    except ifc.InterfaceRefused as exc:
        return None, _reason("inventory_unreadable", base_ref,
                             "%s: %s" % (exc.code, exc.detail or ""))
    problems = inventory.reasons(stock)
    if problems:
        first = problems[0]
        return None, _reason("inventory_item", getattr(first, "subject", ""),
                             "%s: %s" % (first.code, first.detail or ""))
    names = tuple(stock.names())
    if not names:
        return None, _reason("inventory_missing", base_ref,
                             "the inventory names no job")
    return names, None


def _verdict(read_runs, head, required):
    """`(chosen, why)`: the run the evidence stands on, or why nothing stands."""
    import bar_evaluator
    import evidence
    for one in read_runs:
        if str(getattr(one, "sha", "") or "") != head:
            return None, _reason(
                "run_other_head", getattr(one, "run_id", ""),
                "the run names %s, the head is %s"
                % (str(getattr(one, "sha", ""))[:12], head[:12]))
    chosen, why, earlier = evidence.choose(tuple(read_runs))
    if why is not None:
        code = why.code if why.code in REASONS else "run_unreadable"
        return None, _reason(code, why.subject, why.detail)
    if earlier:
        first = earlier[0]
        return None, _reason("run_earlier_red", first.run_id,
                             "an earlier run of this head is %r"
                             % (first.status,))
    if str(chosen.status).lower() not in PASS_STATES:
        return None, _reason("run_not_success", chosen.run_id,
                             "the run is %r" % (chosen.status,))
    stated = bar_evaluator.job_states(chosen.jobs)
    for name in required:
        if name not in stated:
            return None, _reason("job_missing", name,
                                 "the run %s does not name it" % chosen.run_id)
        for state in stated[name]:
            if not state:
                return None, _reason("job_state_unknown", name,
                                     "the run %s states no state for it"
                                     % chosen.run_id)
            if state != "success":
                return None, _reason("job_not_success", name,
                                     "the job is %r in %s"
                                     % (state, chosen.run_id))
    return chosen, None


def _evidence_hash(read_runs, head, tree, required, tree_source=""):
    """The artifact hash: the exact run evidence this receipt records."""
    import receipt_store
    body = {"head": head, "tree": tree, "tree_source": tree_source,
            "required": sorted(required),
            "runs": [{"id": str(getattr(one, "run_id", "")),
                      "sha": str(getattr(one, "sha", "") or ""),
                      "status": str(getattr(one, "status", "") or ""),
                      "started_at": getattr(one, "started_at", None),
                      "jobs": list(getattr(one, "jobs", ()) or ())}
                     for one in sorted(read_runs,
                                       key=lambda one: str(
                                           getattr(one, "run_id", "")))]}
    return receipt_store.exact_hash(json.dumps(
        body, sort_keys=True, separators=(",", ":"), ensure_ascii=True))


def _receipt_id(ticket, head):
    """One id per ticket and head: a moved head is another receipt."""
    return "R-%s-%s-%s" % (ticket, ITEM_SLUG, head[:12])


def observe_lane(governor, target, at=None):
    """One lane: `(Pending, None)` when the evidence passes, else `(None, why)`.

    Nothing is written here, so a kill after this returns leaves no trace and
    the next tick observes the same head again.
    """
    host = governor.code_host
    conn = governor.store().connection()
    lane = str(target.lane)
    branch = branch_of(lane)
    row = conn.execute("SELECT key, branch FROM tickets WHERE key=?",
                       (target.tracker_ticket,)).fetchone()
    if row is None:
        return None, _reason("ticket_missing", target.tracker_ticket)
    if str(row["branch"] or "").strip() != branch:
        return None, _reason("lane_unbound", branch,
                             "the ticket's branch is %r"
                             % (row["branch"],))
    claimed = [one["key"] for one in conn.execute(
        "SELECT key FROM tickets WHERE branch=? ORDER BY key", (branch,))]
    if len(claimed) > 1:
        return None, _reason("branch_shared", branch,
                             "tickets %s claim it" % ", ".join(claimed))
    assigned = assignment(conn, target.tracker_ticket, branch, lane=lane)
    if assigned is None:
        return None, _reason("no_assignment", target.tracker_ticket,
                             "no %s names %s" % (ASSIGNMENT, branch))
    pr, why = _open_pr(host, target.base_ref, branch)
    if why is not None:
        return None, why
    if pr is None:
        return None, None
    try:
        view = host.pr_state(int(pr.number))
    except ifc.InterfaceRefused as exc:
        return None, _reason("pr_unreadable", pr.number, "%s: %s"
                             % (exc.code, exc.detail or ""))
    if str(getattr(view, "state", "")).lower() not in ("open", "opened"):
        return None, _reason("pr_not_open", pr.number,
                             "the PR is %r" % (getattr(view, "state", ""),))
    head = str(getattr(view, "head_sha", "") or "")
    try:
        branch_head = host.read_head(branch)
    except ifc.InterfaceRefused as exc:
        return None, _reason("pr_unreadable", branch, "%s: %s"
                             % (exc.code, exc.detail or ""))
    if branch_head != head:
        return None, _reason("head_moved", branch,
                             "the PR names %s, the branch %s"
                             % (head[:12], str(branch_head)[:12]))
    read_runs, why = _runs(host, str(getattr(view, "repo", "") or target.repo),
                           head)
    if why is not None:
        return None, why
    answer = tree_of(host, head, checkout_of(governor))
    if not answer.tree:
        detail = answer.why
        if answer.host_none:
            proven = ", ".join(str(getattr(one, "run_id", ""))
                               for one in read_runs) or "none"
            detail = ("the host states no tree id; %s; proven: %d run(s) of %s "
                      "(%s)" % (detail, len(read_runs), head[:12], proven))
        return None, _reason("tree_unread", head, detail)
    tree = answer.tree
    if not read_runs:
        return None, _reason("run_missing", head, "no run of the head")
    required, why = _required(host, str(getattr(view, "base_ref", "")
                                        or target.base_ref))
    if why is not None:
        return None, why
    chosen, why = _verdict(read_runs, head, required)
    if why is not None:
        return None, why
    # the head and the branch, once more: what was read must still be what a
    # write would claim, or the receipt is for a tree the PR no longer holds
    try:
        again = host.pr_state(int(pr.number))
        branch_again = host.read_head(branch)
    except ifc.InterfaceRefused as exc:
        return None, _reason("pr_unreadable", pr.number, "%s: %s"
                             % (exc.code, exc.detail or ""))
    if (str(getattr(again, "head_sha", "") or "") != head
            or branch_again != head):
        return None, _reason("head_moved", branch,
                             "the PR or the branch moved after the runs and the "
                             "tree were read")
    return Pending(
        target=str(target.key), lane=lane, branch=branch,
        number=int(pr.number),
        repo=str(getattr(view, "repo", "") or target.repo),
        base_ref=str(getattr(view, "base_ref", "") or target.base_ref),
        ticket_key=target.tracker_ticket, acceptance_item=ITEM,
        assignment_id=str(assigned.get("assignment_id") or ""),
        run_id=str(assigned.get("run_id") or ""),
        provider_id=str(getattr(chosen, "run_id", "") or ""),
        head=head, tree=str(tree), tree_source=str(answer.source),
        input_hash=head,
        artifact_hash=_evidence_hash(read_runs, head, str(tree), required,
                                     answer.source),
        receipt_id=_receipt_id(target.tracker_ticket, head),
        runs=tuple(str(getattr(one, "run_id", "")) for one in read_runs)), None


def covered(conn, store, pending):
    """The receipt id that already covers this ticket, item and tree, if one does."""
    for row in conn.execute(
            "SELECT id FROM receipts WHERE ticket_key=? AND acceptance_item=? "
            "AND tree_hash=? AND terminal_status='passed' ORDER BY rowid DESC",
            (pending.ticket_key, pending.acceptance_item, pending.tree)):
        try:
            store.validate(row["id"], pending.tree)
        except ifc.InterfaceRefused:
            continue
        return row["id"]
    return None


def issue(store, conn, pending, at=None):
    """One receipt, from the observation only; `(state, receipt_id, why)`."""
    import clock
    already = covered(conn, store, pending)
    if already is not None:
        return "covered", already, None
    one = ifc.Receipt(
        receipt_id=pending.receipt_id, ticket_key=pending.ticket_key,
        acceptance_item=pending.acceptance_item,
        assignment_id=pending.assignment_id,
        provider_kind="code_host_run", provider_id=pending.provider_id,
        origin=ORIGIN, input_hash=pending.input_hash,
        artifact_hash=pending.artifact_hash, tree_hash=pending.tree,
        observed_tree_hash=pending.tree, terminal_status="passed",
        verified_tree=pending.tree, issued_by=ISSUER,
        issued_at=clock.now(at), run_id=pending.run_id,
        usage_state="unknown", usage_id=None)
    try:
        stored = store.issue(one)
    except ifc.InterfaceRefused as exc:
        if exc.code == ifc.RECEIPT_EXISTS:
            # another head with this tree: the tree, not the head, is what a
            # receipt covers, and the store allows one passed row per tree
            already = covered(conn, store, pending)
            if already is not None:
                return "covered", already, None
        return "refused", None, _reason("receipt_unprovable", pending.receipt_id,
                                        "%s: %s" % (exc.code, exc.detail or ""))
    return "issued", stored.receipt_id, None


def stage(governor, report=None, at=None, after_observe=None):
    """One tick's receipts: observe every governed lane, then write what passed.

    `after_observe` is the documented seam a test kills at: it runs after every
    lane was observed and before any receipt is written, and nothing it sees is
    durable.
    """
    host = getattr(governor, "code_host", None)
    if host is None:
        return {"state": "absent", "code": "no_code_host", "lanes": [],
                "issued": [], "covered": [], "named": []}
    targets = []
    for document in governor.targets or ():
        try:
            import targets as targets_module
            targets.append(targets_module.read(document))
        except Exception as exc:               # noqa: BLE001 - named, not fatal
            targets.append(exc)
    if not targets:
        return {"state": "absent", "code": "no_targets", "lanes": [],
                "issued": [], "covered": [], "named": []}
    pending, lanes, named = [], [], []
    for one in targets:
        if isinstance(one, Exception):
            named.append(_reason("target_unread", "config",
                                 "%s: %s" % (type(one).__name__, one)))
            continue
        try:
            ready, why = observe_lane(governor, one, at=at)
        except Exception as exc:               # noqa: BLE001 - one lane's fault
            ready, why = None, _reason(
                "pr_unreadable", one.lane,
                "%s: %s" % (type(exc).__name__, str(exc)[:300]))
        if ready is None and why is None:
            lanes.append({"lane": one.lane, "state": "no_open_pr"})
            continue
        if why is not None:
            lanes.append({"lane": one.lane, "state": "not_issued",
                          "code": why["code"], "detail": why["detail"]})
            named.append(why)
            continue
        lanes.append({"lane": one.lane, "state": "observed",
                      "pr": ready.number, "head": ready.head,
                      "tree": ready.tree, "receipt": ready.receipt_id})
        pending.append(ready)
    if after_observe is not None:
        after_observe(tuple(pending))
    issued, covered_ids = [], []
    import receipt_store
    store = receipt_store.ReceiptStore(governor.store())
    conn = governor.store().connection()
    for one in pending:
        try:
            state, receipt_id, why = issue(store, conn, one, at=at)
        except ifc.InterfaceRefused as exc:
            state, receipt_id, why = "refused", None, _reason(
                "receipt_unprovable", one.receipt_id,
                "%s: %s" % (exc.code, exc.detail or ""))
        if state == "issued":
            issued.append(receipt_id)
        elif state == "covered":
            covered_ids.append(receipt_id)
        else:
            named.append(why)
    body = {"state": "read", "lanes": lanes, "issued": issued,
            "covered": covered_ids, "named": named}
    if report is not None:
        for entry in named:
            report.named.append(entry)
    return body
