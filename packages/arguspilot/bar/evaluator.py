"""The one verdict: a PR may carry the governor's approval only if every check here passes.

It decides from `evidence.Read` and from inputs the caller hands it (the diff,
the rulings, the texts a host does not carry). It reads no council row and
imports no council module (COU-4): a finding reaches the pull request as text
`approval.list_findings` writes, and never as an input to this function.

Every check runs, every failure is its own reason, and an input the bar did not
get is a refusal rather than a pass. `Verdict.necessity` says whether the
governor's verdict is required by the rule as the repo states it; `met_without`
is the CFG-2 outcome (the rule can be met by an account the agent profile can
use), `owner_override` is the plan's 'override by <account>, actor unknown'.
"""
import os
import sys
from typing import NamedTuple

_HERE = os.path.dirname(os.path.abspath(__file__))
_REPO = os.path.dirname(os.path.dirname(os.path.dirname(_HERE)))
_CORE = os.path.join(_REPO, "core")
if _CORE not in sys.path:
    sys.path.insert(0, _CORE)

import decisions  # noqa: E402
import interfaces as ifc  # noqa: E402
import inventory as inventory_module  # noqa: E402
import refusal  # noqa: E402

INTERFACE = "Evaluator"

#: The controls this module is the live implementation of (CTL-1).
CONTROLS = ("ctl-mrg-1-required-jobs",)
#: Path classes whose diff needs a ruling naming the file (CTL-3, plan 3.3).
T3_PATHS = (
    ".github/**", "docs/baseline/**", "docs/controls/**", "docs/steps/**",
    "core/interfaces.py", "core/contract_suite.py", "core/outbound_gate.py",
    "core/state_schema.py", "core/paths.py", "core/decisions.py",
    "core/grant_register.py", "core/interface_freeze.py",
    "harnesses/kimi-code/hooks/**", "scripts/install.py",
    "packages/arguspilot/bar/**",
)
TIERS = ("T0", "T1", "T2", "T3")
SKIP_MARKS = ("[skip ci]", "[ci skip]", "[no ci]", "[skip actions]")
DONE_MARKS = ("#done", "#close", "#wontfix")
SMART_MARKS = ("fixes #", "closes #", "resolves #")
CHECK_NAME = "governor-bar"
#: The states a job name may carry after its last colon (`name:state`).
JOB_STATES = ("success", "failure", "skipped", "cancelled", "canceled",
              "neutral", "pending")


class Verdict(NamedTuple):
    """The answer, its reasons, and what the rule says about the governor."""

    approved: bool
    reasons: tuple = ()
    necessity: str = "unknown"
    read: object = None
    checks: tuple = ()
    listed: tuple = ()

    @property
    def codes(self):
        return [one.code for one in self.reasons]

    def as_dict(self):
        return {"approved": self.approved,
                "reasons": [one.as_dict() for one in self.reasons],
                "necessity": self.necessity,
                "checks": list(self.checks),
                "read": None if self.read is None else self.read.as_dict()}

    def text(self):
        if self.approved:
            return "approved (%s)" % self.necessity
        return "refused: " + "; ".join(one.text() for one in self.reasons)


def _job_state(entry):
    """`name:state` as a host states a job, split at the **last** colon.

    A job may be named `build: linux`, so the tail is a state only when it is
    one of `JOB_STATES`; anything else is part of the name and the state is
    unstated (`""`), which is never green.
    """
    text = str(entry).strip()
    head, sep, tail = text.rpartition(":")
    if sep and tail.strip().lower() in JOB_STATES:
        return head.strip(), tail.strip().lower()
    return text, ""


def job_states(jobs):
    """Every state a name was stated with: a matrix or a rerun states it twice."""
    out = {}
    for entry in jobs or ():
        name, state = _job_state(entry)
        out.setdefault(name, []).append(state)
    return out


def tier_of(paths):
    """The tier the diff reaches, from the one path table this step owns.

    SEAM: `packages/arguspilot/tier.py` (S8) holds the tier classifier, and this
    function becomes `tier.merge(...)` when both are in one tree; until then it
    is the only place `T3_PATHS` is read, so that change is one function.
    """
    for path in paths or ():
        for pattern in T3_PATHS:
            if decisions.in_scope(str(path), [pattern]):
                return "T3"
    return None


def reached_tier(paths):
    """Kept for callers of the older name; `tier_of` is the one reading."""
    return tier_of(paths)


def _ruled(paths, rulings):
    """The paths that reach a T3 class and no ruling's scope covers."""
    out = []
    scopes = []
    for one in rulings or ():
        scope = getattr(one, "scope", None)
        if scope is None and isinstance(one, dict):
            scope = one.get("scope")
        if isinstance(scope, str):
            scope = [scope]
        scopes.append(list(scope or ()))
    for path in paths or ():
        hit = [pattern for pattern in T3_PATHS
               if decisions.in_scope(str(path), [pattern])]
        if not hit:
            continue
        if any(decisions.in_scope(str(path), scope) for scope in scopes if scope):
            continue
        out.append(str(path))
    return out


def evaluate(read, cfg=None):
    """Every check, one pass; the verdict is approved only with no reason at all."""
    cfg = dict(cfg or {})
    log = refusal.ReasonLog()
    checks = []

    if read is None or read.pr is None:
        log.add("adapter_unknown", "the pull request",
                "there is no read to decide from")
        return Verdict(False, tuple(log.reasons), "unknown", read, (), ())

    pr = read.pr
    for one in read.reasons:
        log.add(one.code, one.subject, one.detail)

    if str(pr.state).lower() not in ("open", "opened"):
        log.add("pr_not_open", "PR %s" % pr.number, "the PR is %r" % (pr.state,))
    checks.append("open")

    # -- the required-job inventory and the run of this head --------------
    stock = cfg.get("inventory")
    for one in inventory_module.reasons(stock):
        log.add(one.code, one.subject, one.detail)
    required = stock.names() if stock is not None else ()
    run = read.run
    if run is None:
        log.add("run_missing", pr.head_sha[:12] if pr.head_sha else "the head",
                "no run of this head was read")
    else:
        if str(run.status).lower() not in ("success", "green"):
            log.add("run_not_success", run.run_id, "the run is %r" % (run.status,))
        stated = job_states(run.jobs)
        for name in required:
            if name not in stated:
                log.add("job_missing", name,
                        "the run %s does not name it" % run.run_id)
                continue
            for state in stated[name]:
                if not state:
                    log.add("job_state_unknown", name,
                            "the run %s states no state for it" % run.run_id)
                elif state != "success":
                    log.add("job_not_success", name,
                            "the job is %r in %s" % (state, run.run_id))
        for one in read.runs or ():
            if run is not None and one.run_id == run.run_id:
                continue
            if str(one.status).lower() in ("failure", "failed", "cancelled",
                                           "stopped"):
                log.add("run_earlier_red", one.run_id,
                        "an earlier run of this head is %r" % (one.status,))
    checks.append("jobs")

    # -- the rule the repo states, and the approvals it counts ------------
    rule = read.rule
    count = None
    if rule is None or rule.state != "read":
        log.add("rule_unread", pr.base_ref, "the rule at the base was not read")
    else:
        count = rule.required_count()
    agents = tuple(str(one) for one in cfg.get("agent_accounts") or ())
    owners = tuple(str(one) for one in cfg.get("owner_accounts") or ())
    counted, agent_votes, owner_votes = [], [], []
    for one in read.approvals or ():
        if one.author_id in agents:
            agent_votes.append(one.author_id)
            continue
        counted.append(one.author_id)
        if one.author_id in owners:
            owner_votes.append(one.author_id)
    for one in agent_votes:
        log.add("approval_agent", one,
                "an approval by the agent profile does not count")
    if count is None:
        necessity = "unknown" if rule is not None and rule.state == "read" \
            else "unknown"
        if rule is not None and rule.state == "read" and count is None:
            log.add("rule_unread", pr.base_ref,
                    "the rule states no approval count; none is assumed")
    else:
        # The governor's own approval is one of the votes the rule counts: the
        # verdict is "this head may carry it", so the question is whether the
        # rule is met once it does.
        if len(counted) + 1 < count:
            log.add("approval_missing", pr.base_ref,
                    "%d counted approval(s) and the governor's make %d, the "
                    "rule asks for %d" % (len(counted), len(counted) + 1, count))
        governor_is_one = bool(cfg.get("governor_accounts")
                              and set(counted) & set(cfg["governor_accounts"]))
        without = len([one for one in counted
                       if one not in set(cfg.get("governor_accounts") or ())])
        if without >= count:
            necessity = "owner_override" if count >= 1 and \
                len(owner_votes) >= count else "met_without"
        elif governor_is_one or (without + 1 >= count):
            necessity = "governor_required"
        else:
            necessity = "unknown"
    checks.append("rule")

    # -- the composed tree is the tested tree (MRG-3) ---------------------
    if cfg.get("expect_contains"):
        tested = cfg.get("tested_tree")
        if tested is None:
            log.add("tree_not_tested", pr.head_sha[:12] if pr.head_sha else "head",
                    "no tested tree was read: nothing to compare against")
        else:
            head_tree = read.tree_of(pr.head_sha)
            if head_tree != tested:
                log.add("tree_not_tested",
                        pr.head_sha[:12] if pr.head_sha else "head",
                        "the head's tree %r is not the tested tree %r"
                        % (head_tree, tested))
            merge_tree = read.tree_of(pr.merge_sha) if pr.merge_sha else None
            if merge_tree is not None and merge_tree != tested:
                log.add("tree_not_tested", pr.merge_sha[:12],
                        "the merge result's tree %r is not the tested tree %r"
                        % (merge_tree, tested))
        # The same question through the transport that cannot state a tree:
        # "is the merge result the tested head's tree?" — one answer or none.
        tested_head = cfg.get("tested_head")
        if pr.merge_sha and tested_head and read.same is not None:
            try:
                answer = read.same(pr.merge_sha, tested_head)
            except Exception as exc:               # noqa: BLE001
                answer = None
                why = getattr(exc, "code", None) or type(exc).__name__
            else:
                why = getattr(answer, "why", "")
            same = answer if isinstance(answer, bool) else getattr(answer, "same", None)
            if same is None:
                log.add("adapter_unknown", pr.merge_sha[:12],
                        "the tree question was not answered: %s" % (why or "unknown"))
            elif not same:
                log.add("tree_not_tested", pr.merge_sha[:12],
                        "the merge result is not the tested head's tree")
    elif cfg.get("contains") is False:
        log.add("base_moved", pr.base_ref,
                "the head no longer contains the base it would merge into")
    checks.append("contains")

    # -- the tier the diff reaches, and its ruling (CTL-3, COU-1) --------
    paths = list(cfg.get("diff_paths") or ())
    unruled = _ruled(paths, cfg.get("rulings"))
    for path in unruled:
        log.add("paths_unruled", path, "a T3 path with no ruling in scope")
    reached = reached_tier(paths)
    declared = cfg.get("declared_tier")
    if reached and declared in TIERS and TIERS.index(declared) < TIERS.index(reached)             and not unruled:
        # an unruled path is already the sharper reason; this one is for a ruling
        # that covers the file but a tier declared below what the diff reaches
        log.add("tier_unruled", str(declared),
                "the diff reaches %s" % reached)
    if cfg.get("pipeline_edit"):
        log.add("pipeline_edit", str(cfg["pipeline_edit"]),
                "a required job calls this file")
    checks.append("tier")

    # -- receipts ---------------------------------------------------------
    receipts = cfg.get("receipts")
    if callable(receipts):
        for problem in receipts(pr) or ():
            code = getattr(problem, "code", None) or "receipt_missing"
            log.add("receipt_missing" if code not in refusal.MEANINGS else code,
                    getattr(problem, "subject", "the receipt"),
                    getattr(problem, "detail", str(problem)))
    checks.append("receipts")

    # -- what the head says, in the texts the caller read -----------------
    texts = list(cfg.get("texts") or ())
    for one in read.comments or ():
        if getattr(one, "body", None):
            texts.append(("comment %s" % one.comment_id, one.body))
    for source, text in texts:
        lowered = str(text or "").lower()
        for mark in SKIP_MARKS:
            if mark in lowered:
                log.add("skip_ci", str(source), mark)
        for mark in DONE_MARKS:
            if mark in lowered:
                log.add("done_marker", str(source), mark)
        for mark in SMART_MARKS:
            if mark in lowered:
                log.add("smart_commit", str(source), mark)
    checks.append("text")

    # -- a check carrying the governor's name from another app ------------
    authors = dict(cfg.get("check_authors") or {})
    governors = set(cfg.get("governor_accounts") or ())
    for name, author in authors.items():
        if name == cfg.get("check_name", CHECK_NAME) and governors and \
                str(author) not in governors:
            log.add("forged_status", str(name),
                    "posted by %r, not the governor" % (author,))
    checks.append("check")

    approved = not log.reasons
    return Verdict(approved, tuple(log.reasons), necessity, read, tuple(checks))


if __name__ == "__main__":
    import cli

    ARGV = sys.argv[1:]
    if not ARGV or ARGV[0] not in ("check", "suite", "prepush", "merge",
                                   "council", "drift"):
        ARGV = ['check'] + ARGV
    sys.exit(cli.main(ARGV))
