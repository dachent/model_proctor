"""One read of the host at a head: everything the verdict is allowed to decide from.

The rule of the bar is that it decides from what it read and from nothing else:
no cache, no earlier tick, no model, no council row. `read()` performs that read
once and names each part, so a reason points at the field it came from and a
caller can print the evidence beside the verdict.

Nothing here decides anything. A field the host did not answer is `None` and
carries its reason; the evaluator turns that into a refusal rather than a pass.
One failed read does not stop the others (lesson 3): every part is attempted and
every failure is named.
"""
import os
import re
import sys
from typing import NamedTuple

_HERE = os.path.dirname(os.path.abspath(__file__))
_REPO = os.path.dirname(os.path.dirname(os.path.dirname(_HERE)))
_PKG = os.path.dirname(_HERE)
_CORE = os.path.join(_REPO, "core")
_GOV = os.path.join(_PKG, "gov")
for _path in (_CORE, _PKG, _GOV):
    if _path not in sys.path:
        sys.path.insert(0, _path)

import interfaces as ifc  # noqa: E402
import refusal  # noqa: E402

INTERFACE = "Evidence"
#: The intent-key prefix a governor approval carries, so the bar can tell which
#: head an approval was given at when the host states no per-approval commit.
APPROVE_KEY = "bvh:bar-approve:"


class Approval(NamedTuple):
    """One approval: its account, and the head it was given at (`""` = unstated)."""

    author_id: str
    head_sha: str = ""

    def as_dict(self):
        return {"author_id": self.author_id, "head_sha": self.head_sha}


class RuleRead(NamedTuple):
    """What the repo says its rule is, at this base ref, as the host states it."""

    ref: str
    checks: tuple = ()
    settings: tuple = ()
    state: str = "unknown"

    def setting(self, name):
        for one in self.settings:
            if one.name == name:
                return one
        return None

    def required_count(self):
        """The count the repo's rule asks for, read from the platform's words.

        `None` when no setting states one: the bar then decides on
        `approval_missing` against the approvals present and no count at all,
        rather than inventing one (MRG-1: the count is the project's). A rule
        with no effect is stated `absent` **with its value** (CFG-2), so
        `absent, "0"` is a count of zero and not an unread rule.
        """
        for one in self.settings:
            if one.name not in ("required_approvals", "required_approvals_count"):
                continue
            if not one.value:
                continue
            digits = "".join(ch for ch in one.value if ch.isdigit())
            if digits:
                return int(digits)
        return None

    def as_dict(self):
        return {"ref": self.ref, "state": self.state,
                "checks": list(self.checks),
                "settings": [{"name": one.name, "state": one.state,
                              "value": one.value} for one in self.settings]}


class Read(NamedTuple):
    """What the bar read, with the reason each missing part is missing."""

    pr: object
    run: object = None
    runs: tuple = ()
    approvals: tuple = ()
    rule: object = None
    comments: tuple = ()
    trees: tuple = ()
    reasons: tuple = ()
    source: str = ""
    same: object = None

    @property
    def head(self):
        return getattr(self.pr, "head_sha", "") if self.pr is not None else ""

    @property
    def base_ref(self):
        return getattr(self.pr, "base_ref", "") if self.pr is not None else ""

    @property
    def base_sha(self):
        return getattr(self.pr, "base_sha", "") if self.pr is not None else ""

    def tree_of(self, rev):
        for one_rev, tree in self.trees:
            if one_rev == rev:
                return tree
        return None

    def as_dict(self):
        pr = self.pr
        return {
            "source": self.source,
            "pr": None if pr is None else {
                "number": pr.number, "repo": pr.repo, "head_ref": pr.head_ref,
                "head_sha": pr.head_sha, "base_ref": pr.base_ref,
                "base_sha": pr.base_sha, "author_id": pr.author_id,
                "state": pr.state, "mergeable": pr.mergeable,
                "merge_sha": pr.merge_sha, "approvals": list(pr.approvals),
                "checks": list(pr.checks)},
            "run": None if self.run is None else {
                "run_id": self.run.run_id, "sha": self.run.sha,
                "status": self.run.status, "jobs": list(self.run.jobs),
                "started_at": self.run.started_at},
            "runs": [{"run_id": one.run_id, "sha": one.sha, "status": one.status,
                      "started_at": one.started_at} for one in self.runs],
            "approvals": [one.as_dict() for one in self.approvals],
            "rule": None if self.rule is None else self.rule.as_dict(),
            "comments": [{"comment_id": one.comment_id,
                          "author_id": one.author_id, "at": one.at}
                         for one in self.comments],
            "trees": [list(pair) for pair in self.trees],
            "reasons": [one.as_dict() for one in self.reasons],
        }


def _code(exc):
    """The refusal code of anything that came out of a read, never a traceback."""
    code = getattr(exc, "code", None)
    if code:
        return code
    return ifc.ADAPTER_UNKNOWN


def _why(exc):
    code = getattr(exc, "code", None)
    if code:
        return code
    return "%s (not a documented refusal)" % type(exc).__name__


MOMENT = re.compile(r"^(\d{4})-(\d{2})-(\d{2})T(\d{2}):(\d{2}):(\d{2})"
                    r"(\.\d+)?(Z|[+-]\d{2}:\d{2})$")


def moment(text):
    """A host's moment as one instant in UTC, or `None`.

    A time without a zone, or one that is not a real date, is not a moment this
    module carries (MRG-1): the caller then refuses rather than guessing.
    """
    if not isinstance(text, str):
        return None
    hit = MOMENT.match(text.strip())
    if not hit:
        return None
    year, month, day, hour, minute, second, fraction, zone = hit.groups()
    import calendar
    try:
        seconds = calendar.timegm((int(year), int(month), int(day), int(hour),
                                   int(minute), int(second), 0, 0, 0))
    except (ValueError, OverflowError):
        return None
    if fraction:
        seconds += float(fraction)
    if zone != "Z":
        sign = 1 if zone[0] == "+" else -1
        hours, minutes = zone[1:].split(":")
        seconds -= sign * (int(hours) * 3600 + int(minutes) * 60)
    return seconds


def choose(runs):
    """The run the verdict reads: the latest of the head, or the ambiguity.

    Returns `(run, reason, earlier)`. Two runs of one head with no host time to
    order them is `run_ambiguous`; the earlier red runs of the same head come
    back with the chosen one so CTL-5 is decided on the read, not on history.
    """
    runs = [one for one in (runs or ()) if one is not None]
    if not runs:
        return None, refusal.make("run_missing", "the head",
                                  "no run of the head"), ()
    if len(runs) == 1:
        return runs[0], None, ()
    instants = [moment(one.started_at) for one in runs]
    if any(one is None for one in instants):
        return None, refusal.make(
            "run_ambiguous", "the head",
            "%d runs, and one states no usable start time to order them by"
            % len(runs)), ()
    if len(set(instants)) != len(instants):
        return None, refusal.make(
            "run_ambiguous", "the head",
            "%d runs started at the same moment: the order is the host's and "
            "it is not stated" % len(runs)), ()
    ordered = [one for _instant, one in sorted(zip(instants, runs),
                                               key=lambda pair: pair[0])]
    chosen = ordered[-1]
    earlier = tuple(one for one in ordered[:-1]
                    if str(one.status).lower() not in ("success", "green"))
    return chosen, None, earlier


def read(host, number, *, trees=("head", "base"), source="", checkout=None):
    """One read of PR `number`: every part attempted, every failure named.

    A tree is read through `gov/receipts.tree_of` — the host's answer first, and
    on a transport that states none (Bitbucket) git's own object for the commit,
    from the governor's checkout. So a no-tree host is not a host without trees:
    the admission's tree test runs there too, and a checkout the read cannot use
    is named (`adapter_unknown` with the reason), never silently no tree.
    """
    log = []
    pr = None
    try:
        pr = host.pr_state(number)
    except Exception as exc:                       # noqa: BLE001 - one refusal
        log.append(refusal.make("adapter_unknown", "PR %s" % (number,),
                                "pr_state: %s" % _why(exc)))
    if pr is None:
        return Read(None, reasons=tuple(log), source=source)

    runs, run, earlier = (), None, ()
    try:
        runs = tuple(host.runs_for_commit(pr.repo, pr.head_sha) or ())
    except Exception as exc:                       # noqa: BLE001
        log.append(refusal.make("run_unreadable", pr.head_sha,
                                "runs_for_commit: %s" % _why(exc)))
    run, why, earlier = choose(runs)
    if why is not None:
        log.append(why)

    answered = []
    for one in runs:
        try:
            answered.append(host.read_run(one.run_id))
        except Exception as exc:                   # noqa: BLE001
            log.append(refusal.make("run_unreadable", one.run_id,
                                    "read_run: %s" % _why(exc)))
            answered.append(one)
    for one in answered:
        if run is not None and one.run_id == run.run_id:
            run = one
    if run is not None and run.sha and run.sha != pr.head_sha:
        log.append(refusal.make("run_other_head", run.run_id,
                                "the run names %s, the head is %s"
                                % (run.sha[:12], pr.head_sha[:12])))

    approvals = ()
    reader = getattr(host, "approvals_at", None)
    if callable(reader):
        try:
            pairs = tuple(reader(number, pr.head_sha) or ())
            approvals = tuple(Approval(getattr(one, "id", str(one)),
                                       head if head is not None else "")
                              for one, head in pairs)
        except Exception as exc:                   # noqa: BLE001
            log.append(refusal.make("adapter_unknown", "PR %s approvals"
                                    % (number,),
                                    "approvals_at: %s" % _why(exc)))
    if not approvals:
        approvals = tuple(Approval(str(one), "") for one in (pr.approvals or ()))

    rule = None
    try:
        checks = tuple(host.required_checks(pr.base_ref) or ())
        settings = tuple(host.read_settings(pr.base_ref) or ())
        rule = RuleRead(pr.base_ref, checks, settings, "read")
    except Exception as exc:                       # noqa: BLE001
        log.append(refusal.make("rule_unread", pr.base_ref,
                                "the rule at %s: %s" % (pr.base_ref, _why(exc))))
        rule = RuleRead(pr.base_ref, (), (), "unknown")

    comments = ()
    try:
        comments = tuple(host.read_pr_comments(number) or ())
    except Exception as exc:                       # noqa: BLE001
        log.append(refusal.make("adapter_unknown", "PR %s comments" % (number,),
                                "read_pr_comments: %s" % _why(exc)))

    pairs = []
    for rev in list(trees) + (["merge"] if pr.merge_sha else []):
        if rev == "head":
            rev = pr.head_sha
        elif rev == "base":
            rev = pr.base_sha or pr.base_ref
        elif rev == "merge":
            rev = pr.merge_sha
        if not rev:
            continue
        answer = _tree_of(host, rev, checkout)
        if answer.tree:
            pairs.append((rev, answer.tree))
            continue
        log.append(refusal.make("adapter_unknown", rev,
                                "tree_of: %s" % (answer.why or "no tree")))

    return Read(pr, run, tuple(answered), approvals, rule, comments,
                tuple(pairs), tuple(log), source,
                getattr(host, "same_tree", None))


def _tree_of(host, rev, checkout):
    """`gov/receipts.tree_of` from the bar: host first, then git's own object.

    One function decides what a tree is for the bar and for the receipt's
    evidence. The import is lazy because `gov/receipts.py` imports the bar's
    modules; a module that cannot be read is a named unknown here, never a tree.
    """
    try:
        import receipts
    except Exception as exc:                       # noqa: BLE001 - not read
        return type("Answer", (), {"tree": None, "why":
                                   "the tree reader cannot be read: %s"
                                   % type(exc).__name__})()
    return receipts.tree_of(host, rev, checkout)
