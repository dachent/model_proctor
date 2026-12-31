"""The bar's reason vocabulary: one code per refusal, closed and checked.

A refusal is a record, not an exception: the evaluator returns every reason it
found and keeps going (one bad item never hides the others), so a caller can
count reasons across a suite and see *why* rather than only that. An unknown
code raises, so a typo can never reach a record.

The governor's reason lives beside the host's answer, never inside it
(`approval.outcome`): the host says mergeable or not; the bar says which of its
checks refused, and the two are asserted apart in the suite.
"""
from typing import NamedTuple

#: Every reason the bar can record, with the one sentence each stands for. The
#: sentence is the meaning: two causes never share a code. The `kind` groups
#: them for counting: a `read` problem means the evidence was not there, a
#: `rule` problem means the host's own rule was not met, a `write` problem means
#: an act was refused or undone.
MEANINGS = {
    # -- what the host did not answer (the evidence) ----------------------
    "adapter_unknown": (
        "read", "the host did not answer, or answered something this bar "
                "cannot read; that is never a pass"),
    "run_missing": ("read", "no run of this head exists"),
    "run_other_head": ("read", "the run names another commit than the head"),
    "run_unreadable": ("read", "the run's jobs or state could not be read"),
    "run_ambiguous": ("read", "more than one run of the head and no host order "
                              "to pick between them"),
    "run_earlier_red": ("rule", "an earlier run of this same head is red: a "
                                "later green one does not erase it (CTL-5)"),
    "run_not_success": ("rule", "the run of this head did not succeed"),
    "pr_not_open": ("read", "the pull request is not open, so there is nothing "
                            "to approve"),
    "merged_head_differs": ("rule", "the pull request was merged at a head the "
                                    "governor did not evaluate (MRG-1)"),
    "diff_unread": ("read", "the diff was not read: no path list was handed in "
                            "and the host states none"),
    "tree_unread": ("read", "no tested tree was handed in: nothing to compare "
                            "the head or the merge result with"),
    "receipts_unread": ("read", "the receipts were not read: no store answered"),
    "check_authors_unread": ("read", "the authors of the checks were not read"),
    "texts_unread": ("read", "the head's own texts were not read"),
    "accounts_unread": ("read", "the project's accounts were not read: whose "
                                "approval counts cannot be decided"),
    "account_ambiguous": ("rule", "one account stands in two of the project's "
                                  "lists, so a vote cannot be counted for one"),
    "contains_unread": ("read", "whether the head contains its base was not "
                                "read: the host answered nothing"),
    "merge_pending": ("read", "the host has not computed the merge result yet: "
                              "looked at again on the next tick"),
    "merge_conflict": ("rule", "the host states the merge conflicts, so there is "
                               "no tested merge result"),
    "prs_unread": ("read", "the open pull requests could not be listed: named, "
                           "and asked again on the next tick"),
    "check_author_unread": ("read", "who posted a check was not read"),
    "rulings_unread": ("read", "the owner's rulings were not read: a T3 path "
                                "cannot be ruled"),
    "register_unread": ("read", "the ruling register could not be read"),
    "intent_unread": ("read", "the intent store could not say which act this is "
                              "(the act's occasion): the act is refused and "
                              "nothing is sent"),
    "approval_unread": ("read", "the re-read after the write did not answer, or "
                                "did not show the approval: unknown, tried again "
                                "on the next tick"),
    "approval_head_unknown": ("read", "the rule counts approvals of a head and "
                                      "the host states no head for one"),
    "revoke_failed": ("write", "the revoke was refused or did not answer: an "
                               "approval stands on a moved head until it does"),
    "approval_superseded": ("write", "the ledger holds a withdrawal newer than "
                                     "this approval: nothing is sent, and the "
                                     "verdict the bar withdrew is not posted "
                                     "again"),
    "ref_unknown": ("rule", "the ref is spelled in a way this bar cannot read"),
    "train_main_refused": ("rule", "the train's branch is main; the train merges "
                                   "into an integration branch only"),
    "train_identity_unknown": ("rule", "the train writes as the governor App and "
                                       "the config names none"),
    "train_unwired": ("rule", "the train's block names no branch, remote, work "
                              "directory or run command"),
    "train_timeout": ("rule", "the train's run outlived its limit, so nothing it "
                              "composed is read as landed"),
    "train_failed": ("rule", "the train's script ended non-zero, so its report is "
                             "not read as done"),
    "setting_changed": ("rule", "a setting's value differs from the one the "
                                "project was onboarded with"),
    "setting_unonboarded": ("rule", "a ref the project relies on has no "
                                    "onboarded settings"),
    "step_failed": ("rule", "a pre-push step failed"),
    "commit_denied": ("rule", "the commit adds a path on the machine-local "
                              "denylist, which only the owner edits"),
    "denylist_unread": ("read", "the machine-local denylist is there and cannot "
                                "be read, so nothing is denied on a guess"),
    "paths_unread": ("read", "the commit's added paths were not read: not from "
                             "git, not from the file the caller named"),
    "tag_unrecorded": ("rule", "a tag exists that no harness record made"),
    "duplicate_title": ("rule", "a proposed ticket's title equals an open "
                                "ticket's, after normalising"),
    "job_missing": ("rule", "the run does not name a job the required-job "
                            "inventory demands"),
    "job_not_success": ("rule", "a job the inventory demands is skipped, "
                                "cancelled, neutral or failed"),
    "job_state_unknown": ("read", "a job of the run states no state this bar "
                                  "can read: unstated is not green"),
    "inventory_missing": ("read", "the base branch states no required-job "
                                  "manifest; an absent list is not 'none required'"),
    "inventory_unreadable": ("read", "the required-job manifest could not be "
                                     "read or validated"),
    "inventory_empty": ("read", "the required-job manifest names no job"),
    "inventory_item": ("read", "one entry of the manifest is malformed; the "
                               "others were read and the entry is named"),
    "hooks_refused": ("rule", "the repository's git hook is not in force (CTL-4): "
                              "the push or the run is refused, with the hook's "
                              "own code in the detail"),
    # -- the host's own rule ---------------------------------------------
    "approval_missing": ("rule", "the rule the repo states is not met by the "
                                 "approvals on the head"),
    "approval_of_another_head": ("rule", "an approval was given at another "
                                         "commit than this head"),
    "approval_agent": ("rule", "the approval the rule counts was given by the "
                               "agent profile, which the rule does not count"),
    "rule_unread": ("rule", "the repo's approval rule could not be read; no "
                            "count is assumed in its place"),
    "base_moved": ("rule", "the base moved and this head no longer contains it"),
    "bases_unread": ("read", "the write was given no declared bases: the pull "
                             "request's own base cannot be judged, so no grant "
                             "is spent and nothing is sent"),
    "head_moved": ("rule", "the head moved between the read and the approval"),
    "tree_not_tested": ("rule", "the tree the merge would make is not the tree "
                                "that was evaluated (MRG-3)"),
    "paths_unruled": ("rule", "the diff reaches a T3 path without a ruling id"),
    "tier_unruled": ("rule", "the declared tier is under the tier the diff "
                             "reaches"),
    "tier_retiered": ("rule", "the diff re-tiers the change to T3 at merge "
                              "(an under-declared plan, COU-1)"),
    "scope_outside": ("rule", "a changed path lies outside the owner's ruled "
                              "scope of the ticket (AUT-4)"),
    "directive_unwritten": ("rule", "the ticket carries an owner directive with "
                                    "no write-back row: dispatch is refused"),
    "change_unknown": ("read", "the change set handed to the scope rule is empty "
                               "or is not a list of relative paths"),
    "go_held": ("rule", "the ticket's text holds the owner's own step: "
                        "'do not start <key>'"),
    "go_untracked": ("rule", "the ticket's text calls a GO that no owner-written "
                             "directive names"),
    "scope_not_newest": ("rule", "the scope ruling named is not the newest one "
                                 "for the ticket"),
    "scope_not_owner": ("rule", "the scope ruling named is not the owner's"),
    "scope_order_unknown": ("read", "two scope rulings of the ticket cannot be "
                                    "ordered: the owner is asked"),
    "scope_withdrawn": ("rule", "the newest scope act of the ticket withdraws "
                                "its scope and names no new one"),
    "scope_ruling_missing": ("rule", "the ticket has no owner scope ruling, so "
                                     "no path is ruled: the diff is refused, "
                                     "never judged with no scope"),
    "scope_ticket_missing": ("rule", "the head's texts name no ticket of the "
                                     "project and its branch names no lane of "
                                     "it: no scope can be ruled, so the pull "
                                     "request is refused, never skipped"),
    "scope_register_unread": ("read", "the ruling register cannot be read, so no "
                                      "scope is ruled: refused, never 'none'"),
    "scope_refused": ("rule", "the ticket's own scope rule refused at dispatch"),
    "receipt_missing": ("rule", "an acceptance receipt the bar requires is "
                                "absent or does not validate"),
    "grant_expired": ("rule", "the approval relied on a grant that has expired"),
    "grant_consumed": ("rule", "the exception grant was spent by another act"),
    "grant_unread": ("read", "the exception grant could not be read or spent, "
                             "so no exception is taken"),
    "skip_ci": ("rule", "the head asks CI to skip, and a skipped run is not a "
                        "green one"),
    "done_marker": ("rule", "the head carries `#done`: a transition marker is "
                            "not a merge decision"),
    "smart_commit": ("rule", "the head carries smart-commit syntax that would "
                             "close or skip something"),
    "pipeline_edit": ("rule", "the diff edits the required pipeline or a script "
                              "a required job calls"),
    "forged_status": ("rule", "a check with the governor's name was posted by "
                              "another app or account"),
    "verdict_missing": ("rule", "an admission PR carries no sprint A/B verdict"),
    "verdict_failed": ("rule", "the sprint A/B verdict on this tree is not a "
                               "pass"),
    "verdict_stale": ("rule", "the head moved after the verdict was read"),
    "source_not_registered": ("rule", "the source is not the registered sprint "
                                      "branch"),
    "merge_tree_differs": ("rule", "the merge result's tree is not the tested "
                                   "tree"),
    "outside_train_merge": ("write", "a PR merged outside the train is missing "
                                      "from the batch record"),
    "regenerated_in_governor": ("write", "the regeneration command ran inside "
                                         "the governor process"),
    # -- settings (CFG-2, MRG-4) ----------------------------------------
    "setting_absent": ("rule", "a mandatory setting is absent"),
    "setting_not_wanted": ("rule", "a mandatory setting is stated as not wanted"),
    "setting_unknown": ("read", "a mandatory setting could not be read"),
    "setting_drifted": ("rule", "a mandatory setting differs from the one the "
                                "project was onboarded with"),
    "setting_optional": ("read", "an optional setting is stated as not wanted: "
                                 "reported with its observed state, not enforced"),
    "rate_limited": ("read", "the host answered 429; the read is retried after "
                             "its back-off"),
    # -- writes and the pre-push ----------------------------------------
    "merge_main_refused": ("write", "the harness never merges into `main`"),
    "merge_refused": ("write", "the host refused the merge"),
    "approval_refused": ("write", "the host refused the approval"),
    "approval_revoked": ("write", "the approval was withdrawn at this head"),
    "push_in_window": ("write", "a push landed between the evaluation and the "
                                "approval, so no approval stands"),
    "manifest_missing": ("read", "the pre-push manifest is absent"),
    "manifest_missing_job": ("rule", "a required CI job has no step in the "
                                     "pre-push manifest, so a push would skip "
                                     "the job that judges it (MRG-2)"),
    "environment_failure": ("read", "the tool version differs from the "
                                    "manifest's: an environment failure, not a "
                                    "code finding"),
    "lease_held": ("write", "a full run holds the suite lease; the push goes "
                            "through without taking it"),
    "check_refused": ("write", "the host refused the check"),
    "council_read": ("rule", "a council or disproof module reached the approval "
                             "path: councils never pass code (COU-4)"),
}

CODES = tuple(MEANINGS)
KINDS = ("read", "rule", "write")


class Reason(NamedTuple):
    """One refusal: the code, what it is about, and the detail the record keeps."""

    code: str
    subject: str = ""
    detail: str = ""

    @property
    def kind(self):
        return MEANINGS[self.code][0]

    @property
    def sentence(self):
        return MEANINGS[self.code][1]

    def as_dict(self):
        return {"code": self.code, "kind": self.kind, "subject": self.subject,
                "detail": self.detail}

    def text(self):
        tail = (": " + self.detail) if self.detail else ""
        return "%s (%s)%s" % (self.code, self.subject or "the head", tail)


def make(code, subject="", detail=""):
    """One reason; an unknown code raises here, before it reaches a record."""
    if code not in MEANINGS:
        raise ValueError("%r is not a bar reason; known: %s"
                         % (code, ", ".join(CODES)))
    subject = "" if subject is None else str(subject)
    detail = "" if detail is None else str(detail)
    return Reason(code, subject[:200], detail[:600])


def of(prefix):
    """Every code whose name starts with `prefix`, for a test that counts sides."""
    return tuple(code for code in CODES if code.startswith(prefix))


class BarRefused(RuntimeError):
    """The entry point refused its own input (argv, config), before any read."""

    def __init__(self, call, code, detail=None):
        self.call = call
        self.code = code
        self.detail = detail or ""
        super().__init__("%s refused (%s): %s" % (call, code, self.detail))


class ReasonLog:
    """The reasons of one evaluation, in the order they were found.

    `add` keeps the order and drops an exact duplicate, so one fact found twice
    (two runs of one head, both missing the job) is one entry per run and not a
    repeated line. Nothing here reads or writes a council row.
    """

    def __init__(self):
        self.reasons = []

    def add(self, code, subject="", detail=""):
        one = make(code, subject, detail)
        if one not in self.reasons:
            self.reasons.append(one)
        return one

    def extend(self, reasons):
        for one in reasons:
            self.add(one.code, one.subject, one.detail)
        return self

    def codes(self):
        return [one.code for one in self.reasons]

    def counts(self):
        out = {}
        for one in self.reasons:
            out[one.code] = out.get(one.code, 0) + 1
        return out

    def clear(self):
        self.reasons = []

    def __len__(self):
        return len(self.reasons)

    def __iter__(self):
        return iter(self.reasons)

    def as_list(self):
        return [one.as_dict() for one in self.reasons]
