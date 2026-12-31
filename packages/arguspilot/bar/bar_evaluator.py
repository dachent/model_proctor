"""The one verdict: a PR may carry the governor's approval only if every check here passes.

It decides from `evidence.Read` and from inputs the caller hands it (the diff,
the rulings, the texts a host does not carry). It reads no council row and
imports no council module (COU-4): a finding reaches the pull request as text
`approval.list_findings` writes, and never as an input to this function.

Every check runs, every failure is its own reason, and an input the bar did not
get is a refusal rather than a pass. `Verdict.necessity` says whether the
governor's verdict is required by the rule as the repo states it; `met_without`
is the CFG-2 outcome (the rule can be met by an account the agent profile can
use), `owner_override` is the plan's 'override by <account>, actor unknown', and
`Verdict.override` names those accounts — the record names the account, never
who used it.
"""
import os
import re
import sys
from typing import NamedTuple

_HERE = os.path.dirname(os.path.abspath(__file__))
_REPO = os.path.dirname(os.path.dirname(os.path.dirname(_HERE)))
_PKG = os.path.dirname(_HERE)
_CORE = os.path.join(_REPO, "core")
for _path in (_CORE, _PKG):
    if _path not in sys.path:
        sys.path.insert(0, _path)

import decisions  # noqa: E402
import tier as tier_module  # noqa: E402
import interfaces as ifc  # noqa: E402
import pr_words  # noqa: E402
import inventory as inventory_module  # noqa: E402
import project_config  # noqa: E402
import refusal  # noqa: E402

INTERFACE = "Evaluator"

#: The controls this module is the live implementation of (CTL-1).
CONTROLS = ("ctl-mrg-1-required-jobs",)
TIERS = ("T0", "T1", "T2", "T3")
#: Every commit-message command word a platform documents, one row per word
#: (r43): (the action it performs, the platform, the word, the platform's own
#: example). The markers below are **built from this table**, so a word a
#: platform documents cannot be missing from the bar, and the test drives one
#: text per row.
#:
#: Bitbucket Cloud, "Set up the Issues service": "To link commit to an issue
#: from a commit message, include an command-issue pair somewhere in your commit
#: message ... `<command> <issue id>` ... The `<issue id>` can take any of the
#: following forms: `#4711`, `issue #4711`, `bug #4711`, `ticket #4711` ... All
#: the keywords are case insensitive."
#:
#: GitHub, "Linking a pull request to an issue": "You can link a pull request to
#: an issue by using one of the supported keywords ... close, closes, closed,
#: fix, fixes, fixed, resolve, resolves, resolved" followed by the issue's number.
COMMIT_WORDS = (
    # Bitbucket Cloud, the Issues service's table, word by word. The fifth value
    # is `acts`: a word that **changes an issue's state** is a smart commit the
    # bar refuses; a word that only **links** a changeset to an issue
    # ("link to a changeset for the issue") changes nothing, and a PR text
    # "see #206" is ordinary work (r44).
    ("resolve an issue", "bitbucket", "close", "close #845", True),
    ("resolve an issue", "bitbucket", "closes", "closes #845", True),
    ("resolve an issue", "bitbucket", "closed", "closed #845", True),
    ("resolve an issue", "bitbucket", "closing", "closing #845", True),
    ("resolve an issue", "bitbucket", "fix", "fix bug #89", True),
    ("resolve an issue", "bitbucket", "fixed", "fixed #89", True),
    ("resolve an issue", "bitbucket", "fixes", "fixes issue #746", True),
    ("resolve an issue", "bitbucket", "fixing", "fixing #89", True),
    ("resolve an issue", "bitbucket", "resolve", "resolve #3117", True),
    ("resolve an issue", "bitbucket", "resolves", "resolves #3117", True),
    ("resolve an issue", "bitbucket", "resolved", "resolved #3117", True),
    ("resolve an issue", "bitbucket", "resolving", "resolving #3117", True),
    ("reopen an issue", "bitbucket", "reopen", "reopen #746", True),
    ("reopen an issue", "bitbucket", "reopens", "reopens #746", True),
    ("reopen an issue", "bitbucket", "reopening", "reopening #78", True),
    ("mark an issue on hold", "bitbucket", "hold", "hold #123", True),
    ("mark an issue on hold", "bitbucket", "holds", "holds #123", True),
    ("mark an issue on hold", "bitbucket", "holding", "holding #123", True),
    ("mark an issue wontfix", "bitbucket", "wontfix", "wontfix #12", True),
    ("mark an issue invalid", "bitbucket", "invalidate", "invalidate #45", True),
    ("mark an issue invalid", "bitbucket", "invalidates", "invalidates #45",
     True),
    ("mark an issue invalid", "bitbucket", "invalidated", "invalidated #45",
     True),
    ("mark an issue invalid", "bitbucket", "invalidating", "invalidating #45",
     True),
    ("link to a changeset for the issue", "bitbucket", "addresses",
     "addresses #55", False),
    ("link to a changeset for the issue", "bitbucket", "re", "re bug #55",
     False),
    ("link to a changeset for the issue", "bitbucket", "references",
     "references #55", False),
    ("link to a changeset for the issue", "bitbucket", "ref", "ref #55", False),
    ("link to a changeset for the issue", "bitbucket", "refs", "refs #55",
     False),
    ("link to a changeset for the issue", "bitbucket", "see",
     "see #34 and #456", False),
    # GitHub, the closing keywords: each closes the linked issue on merge.
    ("link a pull request to an issue", "github", "close", "close #12", True),
    ("link a pull request to an issue", "github", "closes", "closes #12", True),
    ("link a pull request to an issue", "github", "closed", "closed #12", True),
    ("link a pull request to an issue", "github", "fix", "fix #12", True),
    ("link a pull request to an issue", "github", "fixes", "fixes #12", True),
    ("link a pull request to an issue", "github", "fixed", "fixed #12", True),
    ("link a pull request to an issue", "github", "resolve", "resolve #12",
     True),
    ("link a pull request to an issue", "github", "resolves", "resolves #12",
     True),
    ("link a pull request to an issue", "github", "resolved", "resolved #12",
     True),
)


def _words(platform):
    """One platform's words that **act**, in the table's order (r44).

    A word that only links a changeset to an issue changes nothing on it, so it
    is no smart commit and no marker is built from it; the table keeps it (with
    `acts=False`) so the test can show it is documented and not refused.
    """
    return tuple(word for _action, one, word, _text, acts in COMMIT_WORDS
                 if one == platform and acts)


def _link_words(platform):
    """One platform's words that only link, in the table's order (r44)."""
    return tuple(word for _action, one, word, _text, acts in COMMIT_WORDS
                 if one == platform and not acts)


#: The Bitbucket shape: the acting word, an optional colon (with or without a
#: space after it, as GitHub's), an optional `issue`/`bug`/`ticket`, then the
#: number -- and, as the page states, the keyword is case insensitive.
_BITBUCKET_COMMAND = re.compile(
    r"\b(?:%s)\s*:?\s*(?:(?:issue|bug|ticket)\s+)?#\d+\b"
    % "|".join(sorted(_words("bitbucket"), key=len, reverse=True)),
    re.IGNORECASE)
#: The GitHub shape: the word, an optional colon (a colon WITHOUT a space after
#: it is the same keyword: `fixes:#12`), then the number, a repository or an
#: address before it.
_GITHUB_CLOSING = re.compile(
    r"\b(?:%s)\s*:?\s*(?:(?:[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+|"
    r"https?://[^\s]+/issues/)?#\d+|https?://[^\s]+/issues/\d+)"
    % "|".join(sorted(_words("github"), key=len, reverse=True)),
    re.IGNORECASE)
#: One table of the marks that act, each with the page that documents it. Words,
#: not letters: `this prefix #12` is a sentence, not a link.
MARKERS = (
    ("smart_commit", _GITHUB_CLOSING,
     "GitHub: linking a pull request to an issue -- the keyword table "
     "(close/closes/closed, fix/fixes/fixed, resolve/resolves/resolved), a "
     "colon with or without a space after it, and a repository or an address "
     "before the number"),
    ("smart_commit", _BITBUCKET_COMMAND,
     "Bitbucket Cloud: the Issues service's `<command> <issue id>` table -- the "
     "words that ACT on an issue (resolve: close, closes, closed, closing, fix, "
     "fixed, fixes, fixing, resolve, resolves, resolved, resolving; reopen: "
     "reopen, reopens, reopening; hold: hold, holds, holding; wontfix; invalid: "
     "invalidate, invalidates, invalidated, invalidating), an optional colon with "
     "or without a space, an optional issue/bug/ticket before the number, and "
     "case insensitive keywords as the page states. The page's link words "
     "(addresses, re, references, ref, refs, see) change nothing on an issue and "
     "are documented in the table with `acts=False`, never refused (r44)"),
    ("smart_commit",
     re.compile(r"\b(?i:%s)\s+#(?:comment|time|[A-Za-z][A-Za-z0-9_-]+)\b"
                % project_config.KEY_PATTERNS["jira"]),
     "Jira: processing smart commits (KEY-1 #<transition>, #comment, #time); the "
     "key is read from project_config.KEY_PATTERNS, the one place a project key "
     "is spelled (r39: an underscore in the key, `PROJ_A-12 #resolve`, is a key; "
     "r43: a lower-case key is refused too -- Jira's own smart-commit page does "
     "not state that it processes one, and refusing a key costs a rewording)"),
    ("skip_ci", re.compile(r"\[skip[ -]ci\]|\[ci[ -]skip\]|\[no[ -]ci\]|"
                           r"\[skip[ -]actions\]|\[actions[ -]skip\]|"
                           r"\*\*\*NO_CI\*\*\*|"
                           r"\bskip-checks\s*:\s*true\b", re.IGNORECASE),
     "the documented skip directives, whole (r34): GitHub Actions -- [skip ci], "
     "[ci skip], [no ci], [skip actions], [actions skip] and a skip-checks: "
     "true line (docs.github.com, 'Skipping workflow runs'); Bitbucket "
     "Pipelines -- [skip ci] and [ci skip] (support.atlassian.com); Azure "
     "Pipelines -- ***NO_CI*** (learn.microsoft.com)"),
    ("done_marker", re.compile(r"(?<![A-Za-z0-9_])#(?:done|close|wontfix)\b",
                               re.IGNORECASE),
     "the plan's closure markers (#done, #close, #wontfix): a transition is not a "
     "merge decision"),
)
CHECK_NAME = "governor-bar"
#: "Not given" is not "read and empty": the inputs are compared against this.
UNSET = object()
#: Every state a job name may carry after its last colon, and its class (r34):
#: "good" (the job ran and did not fail), "bad" (it failed, was cancelled or
#: could not start) or "unfinished" (it has not concluded). **One table**, so no
#: state is without a class, and `canceled` and `cancelled` are both bad.
#: The words are the adapters' own: GitHub's check-run conclusions and job
#: statuses (`success`, `failure`, `neutral`, `cancelled`, `skipped`,
#: `timed_out`, `action_required`, `startup_failure`, and `stale` (no result); `queued`,
#: `in_progress`, `waiting`, `requested`, `pending`), Bitbucket's pipeline
#: states (`completed` alone is not a result; its FAILED/ERROR/STOPPED arrive
#: through `bar/hosts.py` PIPELINE_RESULT) and the fake host's own words.
#: Sources: docs.github.com "About status checks" and the workflow-syntax
#: `conclusion` list; support.atlassian.com Bitbucket Pipelines states.
JOB_STATES = {
    "success": "good", "neutral": "good", "skipped": "good",
    "failure": "bad", "error": "bad", "timed_out": "bad",
    "cancelled": "bad", "canceled": "bad", "action_required": "bad",
    "startup_failure": "bad",
    "stale": "unfinished",
    "queued": "unfinished", "requested": "unfinished", "waiting": "unfinished",
    "in_progress": "unfinished", "pending": "unfinished", "completed": "unfinished",
}
#: The states that say the job failed: the "bad" class of the one table.
FAILED_STATES = tuple(name for name, kind in JOB_STATES.items() if kind == "bad")


class Verdict(NamedTuple):
    """The answer, its reasons, what the rule says, and what is only listed.

    `override` names the counted accounts whose approvals met the rule without
    the governor's vote: CFG-2's "override by <account>, actor unknown" — the
    record names the account, never who used it.
    """

    approved: bool
    reasons: tuple = ()
    necessity: str = "unknown"
    read: object = None
    checks: tuple = ()
    notes: tuple = ()
    override: tuple = ()
    grant: object = None          # AUT-1#2: the grant an exception rests on, if any

    @property
    def codes(self):
        return [one.code for one in self.reasons]

    def as_dict(self):
        return {"approved": self.approved,
                "reasons": [one.as_dict() for one in self.reasons],
                "notes": [one.as_dict() for one in self.notes],
                "necessity": self.necessity,
                "override": list(self.override),
                "grant": self.grant,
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


#: The job states that say the job **failed**, in the words the adapters
#: themselves use: the "bad" class of `JOB_STATES` above (GitHub's check-run and
#: job conclusions `failure`, `timed_out`, `cancelled`/`canceled`,
#: `action_required`, `startup_failure`; its legacy commit statuses
#: `error` and `failure`; Bitbucket's FAILED and ERROR, whose STOPPED arrives as
#: `cancelled` through `bar/hosts.py` PIPELINE_RESULT). Everything else --
#: `success`, `skipped`, `neutral`, `queued`, `in_progress`, `pending`,
#: `completed`, `<<none>>`, an empty state -- says nothing about the job's
#: result, so an earlier run that states one is not a red.


def _say_failed(state):
    """True only for a state that says the job failed (`FAILED_STATES`)."""
    return str(state or "").strip().lower() in FAILED_STATES


def job_states(jobs):
    """Every state a name was stated with: a matrix or a rerun states it twice."""
    out = {}
    for entry in jobs or ():
        name, state = _job_state(entry)
        out.setdefault(name, []).append(state)
    return out


def tier_of(paths, declared="T3", classes=None, rows=None):
    """COU-1: the tier the diff reaches, from S8's one computation (`tier.merge`).

    The project's `extend` rows are passed in as `classes` (`tier.path_classes`
    reads them from the config), so a class a project adds is judged at merge the
    way the table says. `rows` states the diff-level terms the paths cannot
    (data, undo cost); an absent one is `tier`'s own T3, never a default here.
    An under-declared change is **re-tiered** to T3 by `tier._result` and comes
    back with `retiered: True`; the caller records it.
    """
    diff = {"paths": [str(one) for one in paths or ()]}
    for name in ("data", "undo_hours"):
        if isinstance(rows, dict) and rows.get(name):
            diff[name] = str(rows[name])
    return tier_module.merge(declared, diff, classes=classes)


def reached_tier(paths):
    """Kept for callers of the older name; `tier_of` is the one reading."""
    return tier_of(paths)


#: The kinds that can allow a change. A hold that names a file forbids it, and a
#: standing rule about a file is not a permission to change it.
RULING_KINDS = ("directive", "scope")
PATH_TOKEN = re.compile(r"[A-Za-z0-9_./*-]+")


def _names(text, path):
    """Does this ruling's text name that path, whole? A folder may end in `/**`."""
    for token in PATH_TOKEN.findall(str(text or "")):
        token = token.rstrip(".,;:()[]'\"")
        if not token:
            continue
        if token == path:
            return True
        if token.endswith("/**"):
            folder = token[:-3]
            if path == folder or path.startswith(folder + "/"):
                return True
    return False


def _owner_ruling(ruling, digest):
    """An owner's own ruling, verbatim, whose text still hashes to what it stored."""
    if not isinstance(ruling, dict):
        return False
    if str(ruling.get("author_kind")) != "owner":
        return False
    if ruling.get("kind") not in RULING_KINDS:
        return False
    if not ruling.get("verbatim"):
        return False
    text = ruling.get("text")
    stored = ruling.get("text_hash")
    if not text or not stored:
        return False
    return digest(text) == stored


def _ruled(paths, rulings, digest=None):
    """The paths that reach T3 and no owner's ruling names."""
    if digest is None:
        import ledger as ledger_module
        digest = ledger_module.text_hash
    covering = [one for one in (rulings or ()) if _owner_ruling(one, digest)]
    out = []
    for path in paths or ():
        if tier_module._path_tier(str(path)) != "T3":
            continue
        if any(_names(one.get("text"), str(path)) for one in covering):
            continue
        out.append(str(path))
    return out


GRANT_EXCEPTABLE = ("paths_unruled", "scope_outside")


def merge_scope(repo, pr):
    """The one merge a grant names: its repository, its pull request, its full head."""
    return "merge:%s#%s@%s" % (repo, getattr(pr, "number", ""),
                               getattr(pr, "head_sha", ""))


def moment(value):
    """A stored moment in the register's one spelling, or None when unreadable."""
    import ledger as ledger_module
    text = str(value or "").strip()
    if text.endswith("Z"):
        text = text[:-1]
    try:
        return ledger_module.utc_text(INTERFACE, "carrying_grant", "at", text)
    except Exception:                          # noqa: BLE001 - no time, no answer
        return None


def carrying_grant(register, *, repository, number, head, base, act_key="",
                   at=None, bases=("main",)):
    """The one grant that carries this act now, or None (AUT-1#2).

    The one question the evaluator, the hook and the approval write all ask:
    does this grant carry this act now? It carries only when it is **active**
    (not revoked, not held after a restore), its expiry is read and not past (a
    grant typed with no expiry carries nothing), its scope is **literally**
    ``merge:<repository>#<number>@<head>``, it is spent by nobody or by exactly
    this act's key, the pull request's own base is not ``main`` by
    ``refs.declared``, and the store is not held by an unaccepted restore or by
    one newer than the spend. None of those, an ambiguity (two candidates), and
    any read that fails each answer None: a grant that cannot be proved carries
    nothing.

    S-1: an act that was approved is carried by **the grant it was spent on**,
    never by a second grant of the scope -- a live grant is spent only by a new
    act, and only once the old act's grant has run out (then the old act itself
    carries nothing and a later act -- another occasion -- may spend the live
    one). A base is required (S-2): an empty one answers nothing, and a word the
    caller supplies is never a default for one the pull request does not state.
    """
    if register is None:
        return None
    repo = str(repository or "")
    if not repo:
        return None
    try:
        number = int(number)
    except (TypeError, ValueError):
        return None
    if number <= 0:
        return None
    head = str(head or "")
    if not head:
        return None
    base = str(base or "").strip()
    if not base:
        return None                            # no base, no answer (S-2)
    # the pull request's own base, through the one ref reader: `main` in any
    # spelling refuses, and a base the project does not declare refuses too
    import refs
    try:
        named = refs.declared(base, names=tuple(bases or ("main",)),
                              call="carrying_grant")
    except Exception:                          # noqa: BLE001 - unreadable base
        return None
    if named == "main":
        return None
    scope = "merge:%s#%s@%s" % (repo, number, head)
    acted = str(act_key or "")
    try:
        when = moment(at) if at else register.now()
        if not when:
            return None
        if register.unaccepted_restore() is not None:
            return None
        rows = list(register.named_grants(scope))
    except Exception:                          # noqa: BLE001 - nothing proved
        return None
    # S-1: the act's own grant first. A grant spent by this act carries it while
    # its expiry is read and not past; a revoked, expired or doubled one answers
    # None -- and a second grant of the scope is never this act's.
    spent = [] if not acted else [
        one for one in rows
        if getattr(one, "consumed_at", None) is not None
        and str(getattr(one, "action_id", "") or "") == acted]
    if spent:
        if len(spent) != 1 or str(getattr(spent[0], "state", "")) != "active":
            return None
        held = spent[0]
        if not isinstance(getattr(held, "expires_at", None), str) \
                or not str(held.expires_at).strip() \
                or str(held.expires_at) <= when:
            return None                        # the act's grant has run out
        try:
            if not register.spent_after_restore(held):
                return None                    # the spend predates a restore
        except Exception:                      # noqa: BLE001 - nothing proved
            return None
        return held
    live = [one for one in rows
            if str(getattr(one, "state", "")) == "active"
            and getattr(one, "consumed_at", None) is None
            and isinstance(getattr(one, "expires_at", None), str)
            and str(one.expires_at).strip()
            and str(one.expires_at) > when]
    if len(live) == 1:
        return live[0]
    return None                                # none, or two live: no one answer


def grant_exception(read, cfg, reasons):
    """The grant that excepts exactly these refusals — read, never spent (AUT-1#2).

    `evaluate` runs every tick, so this only reads. It answers at all only when
    every remaining refusal is on the closed list above (a code the list does
    not carry, a new code included, refuses), the register is handed in and
    readable, and exactly one grant carries this act (see `carrying_grant`).
    The base it judges is the pull request's own, never a word the caller
    supplies. A pull request into main takes no exception.
    """
    codes = sorted({one.code for one in reasons})
    if not codes or any(code not in GRANT_EXCEPTABLE for code in codes):
        return None
    register = cfg.get("grant_register")
    if register is None:
        return None           # no register handed in is no exception
    pr = getattr(read, "pr", None)
    if pr is None:
        return None
    repo = cfg.get("repository")
    if not isinstance(repo, str) or not repo:
        return None           # a run that names no repository takes no exception
    base = getattr(pr, "base_ref", None)
    if not isinstance(base, str) or not base.strip():
        return None           # no base, no exception: never a caller's word for it
    try:
        grant = carrying_grant(
            register, repository=repo, number=getattr(pr, "number", 0),
            head=getattr(pr, "head_sha", ""), base=base,
            act_key=str(cfg.get("merge_key") or ""), at=cfg.get("at"),
            bases=tuple(cfg.get("bases") or ("main",)))
    except Exception:         # noqa: BLE001 - an unreadable register is no exception
        return None
    if grant is None:
        return None
    return {"grant_id": str(grant.grant_id), "scope": str(grant.scope),
            "excepted": codes, "expires_at": grant.expires_at,
            "spent": grant.consumed_at is not None}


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

    if not pr_words.is_open(pr.state):
        log.add("pr_not_open", "PR %s" % pr.number, "the PR is %r" % (pr.state,))
    checks.append("open")

    # -- the required-job inventory and the run of this head --------------
    stock = cfg.get("inventory")
    given_problems = tuple(cfg.get("inventory_problems") or ())
    for one in given_problems:
        log.add(one.code, one.subject, one.detail)
    if not given_problems:
        for one in inventory_module.reasons(stock):
            log.add(one.code, one.subject, one.detail)
    required = stock.names() if stock is not None else ()
    run = read.run
    ambiguous = any(one.code == "run_ambiguous" for one in log.reasons)
    if run is None and not ambiguous:
        log.add("run_missing", pr.head_sha[:12] if pr.head_sha else "the head",
                "no run of this head was read")
    elif run is not None:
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
            if str(one.status).lower() not in ("success", "green"):
                log.add("run_earlier_red", one.run_id,
                        "an earlier run of this head is %r: only success is "
                        "not red" % (one.status,))
                continue
            # MRG-1: an earlier run that calls itself success is read for the
            # required jobs too. Only a state that says the job **failed** is a
            # red this head carried; `skipped`, `neutral` and a state nobody
            # read say nothing about the job's result — a conditional job, a
            # `needs:`-skipped dependency, a draft-only job or a
            # `continue-on-error` step produced them in an earlier push, and
            # the latest run (checked above) is the one that must carry every
            # required job. A required job the earlier run does not name at all
            # is not red either, for the same reason.
            earlier = job_states(one.jobs)
            for name in required:
                for state in earlier.get(name) or ():
                    if _say_failed(state):
                        log.add("run_earlier_red", one.run_id,
                                "the required job %r is %r in an earlier run of "
                                "this head that calls itself %r"
                                % (name, state, one.status))
    checks.append("jobs")

    # -- the rule the repo states, and the approvals it counts ------------
    rule = read.rule
    count = None
    necessity = "unknown"
    override = ()
    if rule is None or rule.state != "read":
        log.add("rule_unread", pr.base_ref, "the rule at the base was not read")
    else:
        count = rule.required_count()
    if cfg.get("accounts_given") is False:
        log.add("accounts_unread", "the project",
                "no accounts were handed in: whose approval counts is unknown")
    for one in cfg.get("account_problems") or ():
        log.add(one.code, one.subject, one.detail)
    agents = tuple(str(one) for one in cfg.get("agent_accounts") or ())
    owners = tuple(str(one) for one in cfg.get("owner_accounts") or ())
    counted, agent_votes, owner_votes, seen = [], [], [], set()
    notes = []
    for one in read.approvals or ():
        head = getattr(one, "head_sha", "") or ""
        if not head:
            log.add("approval_head_unknown", one.author_id,
                    "the host states no head for this approval, so the rule "
                    "cannot count it")
            continue
        if head != pr.head_sha:
            notes.append(refusal.make("approval_of_another_head", one.author_id,
                                      "given at %s, the head is %s: not counted"
                                      % (head[:12], (pr.head_sha or "")[:12])))
            continue
        if (one.author_id, head) in seen:
            continue
        seen.add((one.author_id, head))
        if one.author_id in agents:
            agent_votes.append(one.author_id)
            notes.append(refusal.make("approval_agent", one.author_id,
                                      "an approval by the agent profile is not "
                                      "counted"))
            continue
        counted.append(one.author_id)
        if one.author_id in owners:
            owner_votes.append(one.author_id)
    if count is None:
        necessity = "unknown" if rule is not None and rule.state == "read" \
            else "unknown"
        if rule is not None and rule.state == "read" and count is None:
            log.add("rule_unread", pr.base_ref,
                    "the rule states no approval count; none is assumed")
    else:
        # The governor's own approval is one of the votes the rule counts: the
        # verdict is "this head may carry it", so the question is whether the
        # rule is met once it does. A host that already lists the governor's own
        # vote (GitHub's check) must not have it counted a second time.
        without = [one for one in counted
                   if one not in set(cfg.get("governor_accounts") or ())]
        if len(without) + 1 < count:
            log.add("approval_missing", pr.base_ref,
                    "%d counted approval(s) and the governor's make %d, the "
                    "rule asks for %d" % (len(without), len(without) + 1, count))
        governor_is_one = bool(cfg.get("governor_accounts")
                              and set(counted) & set(cfg["governor_accounts"]))
        if len(without) >= count:
            necessity = "owner_override" if count >= 1 and \
                len(owner_votes) >= count else "met_without"
            # CFG-2: the accounts whose counted approvals met the rule alone
            override = tuple(sorted(set(without)))
        elif governor_is_one or (len(without) + 1 >= count):
            necessity = "governor_required"
        else:
            necessity = "unknown"
    checks.append("rule")

    # -- the composed tree is the tested tree (MRG-3) ---------------------
    if cfg.get("expect_contains"):
        tested = cfg.get("tested_tree", UNSET)
        unread_tree = tested is UNSET
        if unread_tree:
            log.add("tree_unread", pr.head_sha[:12] if pr.head_sha else "the head",
                    "no tested tree was handed in")
            tested = None
        if unread_tree:
            pass
        elif tested is None:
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
    elif cfg.get("contains", UNSET) in (UNSET, None):
        log.add("contains_unread", pr.base_ref,
                "whether the head contains its base was not read")
    elif cfg.get("contains") is False:
        log.add("base_moved", pr.base_ref,
                "the head no longer contains the base it would merge into")
    # A merge result on another tree than the head was tested on is never the
    # tested tree, whatever mode this PR is (MRG-3).
    if not pr.merge_sha and cfg.get("expect_contains"):
        if pr.mergeable is False:
            log.add("merge_conflict", "PR %s" % pr.number,
                    "the host states the merge conflicts")
        else:
            log.add("merge_pending", "PR %s" % pr.number,
                    "the host states no merge result yet")
    if pr.merge_sha and not cfg.get("expect_contains"):
        head_tree = read.tree_of(pr.head_sha)
        merge_tree = read.tree_of(pr.merge_sha)
        if head_tree is not None and merge_tree is not None and                 head_tree != merge_tree:
            log.add("tree_not_tested", pr.merge_sha[:12],
                    "the merge result's tree %r is not the head's %r"
                    % (merge_tree, head_tree))
    checks.append("contains")

    # -- the tier the diff reaches, and its ruling (CTL-3, COU-1) --------
    given_paths = cfg.get("diff_paths", UNSET)
    if given_paths is UNSET:
        log.add("diff_unread", pr.head_sha[:12] if pr.head_sha else "the head",
                "no diff was read: the tier and its rulings cannot be decided")
        paths = []
    else:
        paths = list(given_paths or ())
    given_rulings = cfg.get("rulings", UNSET)
    if given_rulings is UNSET:
        log.add("rulings_unread", "the project",
                "the owner's rulings were not read: a T3 path cannot be ruled")
        given_rulings = ()
    for one in cfg.get("ruling_problems") or ():
        log.add(one.code, one.subject, one.detail)
    unruled = _ruled(paths, given_rulings)
    for path in unruled:
        log.add("paths_unruled", path, "a T3 path no owner's ruling names")
    declared = cfg.get("declared_tier")
    classes = None
    try:
        classes = tier_module.path_classes(cfg.get("path_classes"))
    except tier_module.TierRefused as exc:
        log.add(getattr(exc, "code", None) or "tier_declaration_refused",
                "the project's path classes", str(exc)[:200])
    reached_result = tier_of(paths, declared if declared in TIERS else "T3",
                             classes,
                             {"data": cfg.get("diff_data"),
                              "undo_hours": cfg.get("diff_undo")})
    reached = reached_result.get("tier")
    if reached_result.get("retiered"):
        # COU-1: the diff is recomputed at merge; an under-declared change is
        # re-tiered to T3 and cannot be merged at the declared tier
        log.add("tier_retiered", str(declared),
                "the diff re-tiers this change to %s: %s"
                % (reached, "; ".join(str(one) for one in
                                      reached_result.get("reasons") or ())[:300]))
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
    receipts = cfg.get("receipts", UNSET)
    if receipts is UNSET:
        log.add("receipts_unread", "the head",
                "no receipt store answered for this head")
    elif callable(receipts):
        for problem in receipts(pr) or ():
            code = getattr(problem, "code", None) or "receipt_missing"
            log.add("receipt_missing" if code not in refusal.MEANINGS else code,
                    getattr(problem, "subject", "the receipt"),
                    getattr(problem, "detail", str(problem)))
    checks.append("receipts")

    # -- what the head says, in the texts the caller read -----------------
    texts = cfg.get("texts", UNSET)
    if texts is UNSET:
        log.add("texts_unread", pr.head_sha[:12] if pr.head_sha else "the head",
                "the head's commit message, title and body were not read")
        texts = ()
    for source, text in list(texts or ()):
        # one text can carry two platforms' syntax (a `fixes #12` is GitHub's
        # and Bitbucket's command at once); the refusal is the fact, and the
        # fact is the code -- so a code is added once per text (r43)
        seen = set()
        for code, pattern, _docs in MARKERS:
            for found in set(match.group(0) for match in
                             pattern.finditer(str(text or ""))):
                if (code, source) in seen:
                    continue
                seen.add((code, source))
                log.add(code, str(source), "%r (%s)" % (found, _docs))
    checks.append("text")

    # -- a check carrying the governor's name from another app ------------
    given_authors = cfg.get("check_authors", UNSET)
    if given_authors is UNSET:
        log.add("check_authors_unread", "the head",
                "who posted the checks was not read")
        given_authors = {}
    authors = dict(given_authors or {})
    governors = set(cfg.get("governor_accounts") or ())
    for name, author in authors.items():
        if name == cfg.get("check_name", CHECK_NAME) and governors and \
                str(author) not in governors:
            log.add("forged_status", str(name),
                    "posted by %r, not the governor" % (author,))
    checks.append("check")

    excepted = grant_exception(read, cfg, log.reasons) if log.reasons else None
    approved = not log.reasons or excepted is not None
    return Verdict(approved, tuple(log.reasons), necessity, read, tuple(checks),
                   tuple(notes), tuple(override), excepted)


if __name__ == "__main__":
    import cli

    ARGV = sys.argv[1:]
    if not ARGV or ARGV[0] not in ("check", "suite", "prepush", "merge",
                                   "council", "drift"):
        ARGV = ['check'] + ARGV
    sys.exit(cli.main(ARGV))
