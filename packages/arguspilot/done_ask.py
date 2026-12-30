#!/usr/bin/env python3
"""done_ask — the batched Done ask, and the closure wrapper (CLO-1, CLO-4, AUT-1).

Two acts, and one rule that holds both: **nothing is Done before the owner's own
tracker comment**.

1. **The ask.** One command asks for Done on a batch of tickets, and each ticket
   gets one comment of its own carrying the hash of its current closure record
   (P05). Every ticket is read *before* anything is written: a batch with one
   ticket that has no current record or no closing verdict writes nothing at all
   and says which ticket stopped it — a partial batch reported as a batch is the
   failure this step must not have. Each comment carries a key derived from the
   ticket and the record hash, so the same ask twice is one comment and a new
   record is a new ask.
2. **The close.** One ticket at a time, through P01's transition wrapper: a
   second ticket in the same request is `batch_refused` and writes nothing
   (CLO-4, twelve or two alike). The close then needs, in this order: a current
   record (`record_unissued`, `record_stale`), a verdict that still closes for
   the record and is still the sprint's latest (AB-1), no open finding without
   an owning ticket (CLO-3), the ticket in `INTEGRATE`, and a grant for the
   `done` scope — read by `require_grant`, consumed by `consume_grant`, never
   re-implemented here (AUT-1: one grant is one act). A source that is a merge
   of the ticket's own PR is `close_at_own_merge`: a merge never closes (CLO-1).
   Only then is the tracker written, by P01, and the ledger advanced inside one
   unit with the grant's consumption.

A lost reply is a state, not a refusal: the wrapper returns `IN_DOUBT`, nothing
is written to the ledger, and `observe` settles it later by the intent key.
`observe` is also where a **Done the governor did not send** is told apart from
ours: a Done whose intent key is not found is `unattributed` — never "ours" — and
a Done with no current record is flagged `done_without_record`.

The two close replays (`close_at_own_merge`, `AR1-17`) are recorded event rows:
the same rules, replayed, and the refused Done is never applied (`replay_close`).
Their fixtures are the synthetic seeds this lane makes (R-S2-6: the recorded
family has no fixture in the repository, and a family without one is
`not_measured`, never a pass).

Stdlib only, Python 3.10.
"""
import argparse
import json
import os
import sqlite3
import sys
import re
from pathlib import Path

_HERE = os.path.dirname(os.path.abspath(__file__))
_REPO = os.path.dirname(os.path.dirname(_HERE))
_CORE = os.path.join(_REPO, "core")
_BAR = os.path.join(_HERE, "bar")
for _path in (_CORE, _HERE, _BAR):
    if _path not in sys.path:
        sys.path.insert(0, _path)

import closure_record  # noqa: E402
import jira_adapter  # noqa: E402
import owner_lines  # noqa: E402
import owner_rule  # noqa: E402
import pr_words  # noqa: E402
import closure_store  # noqa: E402
import closure_verdict  # noqa: E402
import grant_register  # noqa: E402
import interfaces as ifc  # noqa: E402
import ledger as ledger_module  # noqa: E402
import remote_writes  # noqa: E402
import state_schema as schema  # noqa: E402
import transition_wrapper  # noqa: E402

INTERFACE = "DoneAsk"
#: The controls this module ships (CTL-1); core/control_registry.py scans it.
CONTROLS = ("ctl-s6-batch-refused", "ctl-s6-done-grant", "ctl-s6-done-record",
            "ctl-s6-close-at-own-merge")
#: The register's scope for one Done; a grant of it authorises one act.
SCOPE = "done"
KEY_PREFIX = "bvh:"
#: The owner's own comment, the register's one form -- `gov/owner_channel.
#: source_of` mints it and `closure_scope` reads it (r31). A Done counts only
#: from this form: a merge, a branch, a commit, a pull request or any other
#: source is not an answer, whatever its first word says.
COMMENT_SOURCE = re.compile(
    r"(?:jira|bitbucket|github):comment:[1-9][0-9]{0,19}\Z", re.ASCII)
#: The states a close can end in. Doubt is a state; only these two refuse.
CONFIRMED, IN_DOUBT, NOT_CONFIRMED, PARTIAL = ("CONFIRMED", "IN_DOUBT",
                                               "NOT_CONFIRMED", "PARTIAL")

BATCH_REFUSED = "batch_refused"
RECORD_UNISSUED = "record_unissued"
RECORD_STALE = "record_stale"
VERDICT_NOT_USABLE = "verdict_not_usable"
FINDINGS_UNREADABLE = "findings_unreadable"
RESIDUAL_NOT_GIVEN = "residual_not_given"
RESIDUAL_UNREADABLE = "residual_unreadable"
RESIDUAL_UNOWNED = "residual_unowned"
CLOSE_AT_OWN_MERGE = "close_at_own_merge"
DONE_WITHOUT_PR = "done_without_pr"
ASK_NOT_DELIVERED = "ask_not_delivered"
TICKET_NOT_READY = "ticket_not_ready"

ANSWER_NOT_GIVEN = "answer_not_given"
ANSWER_WRONG_TICKET = "answer_wrong_ticket"
ANSWER_OLD_RECORD = "answer_old_record"
OWNER_SPOKE_AGAIN = "owner_spoke_again"
LANDED_NOT_MERGED = "landed_not_merged"
INTENT_NOT_OPEN = "intent_not_open"
# P07's own code (closure_invalidate.FINDING_MISSING), travelling unchanged
# through the close and the ask: the finding rule has one version, in P07.
FINDING_MISSING = "finding_missing"
ALREADY_CLOSED = "ALREADY_CLOSED"

CODES = (BATCH_REFUSED, RECORD_UNISSUED, RECORD_STALE, VERDICT_NOT_USABLE,
         FINDINGS_UNREADABLE, FINDING_MISSING, RESIDUAL_NOT_GIVEN,
         RESIDUAL_UNREADABLE, RESIDUAL_UNOWNED, CLOSE_AT_OWN_MERGE,
         DONE_WITHOUT_PR, ASK_NOT_DELIVERED, TICKET_NOT_READY,
         ANSWER_NOT_GIVEN, ANSWER_WRONG_TICKET, ANSWER_OLD_RECORD,
         OWNER_SPOKE_AGAIN, LANDED_NOT_MERGED, INTENT_NOT_OPEN)
REFUSALS = set(ifc.CODES) | set(CODES) | set(transition_wrapper.REFUSALS)
#: Codes the stores and the register raise, which travel unchanged.
STORE_CODES = set(closure_store.CODES) | set(closure_verdict.CODES)


class _Doubt(Exception):
    """This close's own attempt is still open: come back, it is not a refusal."""

    def __init__(self, intent_id):
        self.intent_id = intent_id
        super().__init__(intent_id)


class DoneRefused(RuntimeError):
    """A named refusal: a code a consumer switches on, the call, the detail."""

    def __init__(self, call, code, detail=None, counts=None):
        if code not in REFUSALS:
            raise ValueError("%r is not a documented refusal code of %s"
                             % (code, INTERFACE))
        self.call = str(call)
        self.code = code
        self.detail = detail
        self.counts = dict(counts or {})
        parts = ["%s.%s refused: %s" % (INTERFACE, self.call, code)]
        if self.counts:
            parts.append("found %d, read %d, failed %d"
                         % tuple(self.counts.get(name, 0)
                                 for name in ("found", "read", "failed")))
        if detail:
            parts.append(str(detail))
        super().__init__(": ".join(parts))


def _text(call, name, value, required=False):
    if value is None:
        if required:
            raise DoneRefused(call, ifc.ARGUMENT_MISSING, "%s is required"
                              % name)
        return None
    if not isinstance(value, str):
        raise DoneRefused(call, ifc.ARGUMENT_MISSING,
                          "%s must be a str, not %s"
                          % (name, type(value).__name__))
    if required and not value.strip():
        raise DoneRefused(call, ifc.ARGUMENT_MISSING, "no %s given" % name)
    return value


def _comment_source(source_id):
    """Is this source the owner's own comment -- `<host>:comment:<id>`? (r31)

    One form, the register's (gov/owner_channel.source_of mints it and
    closure_scope reads it). Anything else is refused however it is spelled: the
    old rule read only the first word, so `github:merge:PR-12` passed as "not a
    merge" and a Done was applied from the code host's own merge.
    """
    return COMMENT_SOURCE.fullmatch(str(source_id or "").strip()) is not None


def _takes(source, name):
    """Does the residual source take this keyword?"""
    try:
        parameters = __import__("inspect").signature(source).parameters
    except (TypeError, ValueError):
        return False
    if name in parameters:
        return True
    return any(one.kind is __import__("inspect").Parameter.VAR_KEYWORD
               for one in parameters.values())


def _takes_git(source):
    """Does the residual source take the git read-back as its own argument?"""
    try:
        parameters = __import__("inspect").signature(source).parameters
    except (TypeError, ValueError):
        return False
    if "git" in parameters:
        return True
    return any(one.kind is __import__("inspect").Parameter.VAR_KEYWORD
               for one in parameters.values())


def _merged(merged_pr, landed_commit):
    """Did a merged pull request land `landed_commit`? Only explicit facts.

    The **closed set** (r33) is exactly what a host's `PrView` states for a
    merged pull request: a merged word -- GitHub's `merged`, Bitbucket's
    `MERGED`, as `pr_words.is_merged` reads them -- with the head or the merge
    commit equal to the landed commit. Nothing else is evidence:

    * a stated `merged: false` always refuses, whatever else the view states;
    * facts that contradict each other refuse (a `merged` flag against a
      closed/declined/other word, a state word outside the merged one);
    * a merge commit with no merged word refuses -- a commit alone is not the
      platform's word for a merge (J-b's head-equality and raw-body findings 1
      and 2 are rejected for this reason);
    * a dict in any other shape refuses: no shipped caller hands in a host's raw
      body, only the `PrView` it maps it to.
    """
    if merged_pr is None:
        return False
    if isinstance(merged_pr, dict):
        state = merged_pr.get("state")
        merge_sha = merged_pr.get("merge_sha")
        head = merge_sha or merged_pr.get("head_sha")
        stated = merged_pr.get("merged") if "merged" in merged_pr else None
    else:
        state = getattr(merged_pr, "state", None)
        merge_sha = getattr(merged_pr, "merge_sha", None)
        head = merge_sha or getattr(merged_pr, "head_sha", None)
        stated = getattr(merged_pr, "merged", None)
    if stated is not None and stated is not True:
        return False      # a stated non-true merged fact always refuses
    if not pr_words.is_merged(state):
        return False                    # a merge commit is not a merged word
    return head == landed_commit


def _store_path(conn):
    """The file the connection's `main` database lives in, or "" (a memory store)."""
    try:
        for row in conn.execute("PRAGMA database_list").fetchall():
            if row[1] == "main":
                return str(row[2] or "")
    except sqlite3.Error:
        return ""
    return ""


def _source_refusal(call, error):
    """A residual source's own refusal, mapped to the close's codes.

    P03 (`closure_residual.check`) names its two: a source it was not given
    (`sources_not_given`) and one that failed or was half read
    (`sources_incomplete`). Both refuse the close with the counts, and a close
    that cannot read the residual set never reads as "no residuals" (CTL-2).
    """
    if type(error).__name__ != "ResidualRefused":
        return None
    code = getattr(error, "code", None)
    counts = getattr(error, "counts", None)
    detail = getattr(error, "detail", None) or str(error)
    if code == "intent_not_open":
        # never swallowed: an id I named is not an open intent of this ticket,
        # which is my fault and must be seen (K1)
        return DoneRefused(call, INTENT_NOT_OPEN, detail, counts=counts)
    if code == "sources_not_given":
        return DoneRefused(call, RESIDUAL_NOT_GIVEN, detail, counts=counts)
    return DoneRefused(call, RESIDUAL_UNREADABLE,
                       "%s: %s" % (code or "refused", detail), counts=counts)


def _residual_answer(answer):
    """(rows, counts, ok, refusals) from any shape a residual source answers with."""
    refusals = ()
    if isinstance(answer, dict):
        rows = tuple(answer.get("rows") or ())
        counts = dict(answer.get("counts") or {"found": len(rows),
                                               "read": len(rows), "failed": 0})
        ok = bool(answer.get("ok", answer.get("code") is None))
        return rows, counts, ok, refusals
    if hasattr(answer, "residuals") and hasattr(answer, "refusals"):
        # P03's Result: the set, its per-residual refusals and the source counts
        rows = tuple(answer.residuals or ())
        counts = dict(getattr(answer, "counts", None) or {})
        ok = True
        refusals = tuple(detail for _code, detail in (answer.refusals or ()))
        return rows, counts, ok, refusals
    if hasattr(answer, "ok") and hasattr(answer, "rows"):
        rows = tuple(answer.rows)
        counts = dict(getattr(answer, "counts", None) or {})
        return rows, counts, bool(answer.ok), refusals
    return tuple(answer or ()), {}, True, refusals


def _finding_inventory(gate, ticket, request):
    """P07's inventory, with its refusal travelling as this module's code (R11).

    P07 owns the rule (which sources hold, which findings the lead closed, what
    is absent from the request); this function only reads its answer, so there
    is one version of the rule.
    """
    try:
        import closure_invalidate
    except ImportError as exc:
        raise DoneRefused(
            "findings", FINDINGS_UNREADABLE,
            "the finding inventory is P07's module and it is not in this tree "
            "(%s): an unread inventory is not an empty one" % type(exc).__name__) \
            from None
    try:
        return closure_invalidate.refuse(gate._conn, ticket, request,
                                         store=gate._records._store)
    except closure_invalidate.InvalidRefused as exc:
        code = exc.code
        if code not in REFUSALS:
            code = FINDINGS_UNREADABLE
        raise DoneRefused("findings", code,
                          "%s: %s" % (exc.code, exc.detail),
                          counts=exc.counts) from None


def _tickets(value, call, batch=False):
    """One ticket, or a batch where the act allows one (the ask does, a Done does not)."""
    if isinstance(value, str):
        _text(call, "ticket", value, required=True)
        return [value]
    if isinstance(value, (list, tuple)):
        keys = []
        for one in value:
            keys.append(_text(call, "ticket", one, required=True))
        if len(keys) > 1 and not batch:
            raise DoneRefused(
                call, BATCH_REFUSED,
                "%d tickets in one request: one Done is one ticket, each on the "
                "owner's own comment for that ticket, and a batch writes nothing "
                "(CLO-4)" % len(keys))
        if not keys:
            raise DoneRefused(call, ifc.ARGUMENT_MISSING, "no ticket given")
        return keys
    raise DoneRefused(call, ifc.ARGUMENT_MISSING,
                      "a ticket key or a list of them is required")


#: The gate's own question row: its type keeps `dispatch`'s completion
#: read-back reader (`done_ask`) from taking a question for a lane completion.
GATE_ENTITY = "done_ask_gate"


def ask_key(ticket, record_hash, occurrence=1):
    """One ask per ticket, record and occurrence: a withdrawn ask is not reused.

    A record that was asked, withdrawn and asked again carries the same hash, so
    its event ids and its comment key would be the same and the second question
    could never be written or answered. The occurrence is the episode, as
    `gov/pages.py` numbers one; the first ask is 1.
    """
    return "%ss6-ask:%s:%s:%d" % (KEY_PREFIX, ticket,
                                  (record_hash or "")[:12],
                                  max(1, int(occurrence or 1)))


def done_key(ticket, record_hash):
    """One Done per ticket and record; a retry of one is one write (LED-4)."""
    return "%ss6-done:%s:%s" % (KEY_PREFIX, ticket,
                                (record_hash or "")[:12])


def grant_scope(ticket, record_hash, occurrence=1):
    """One grant, one Done: the scope names the ticket, the record and the ask.

    A grant for another ticket, an older record, or an ask that was withdrawn
    and asked again is simply not this close's grant, so it is refused without
    being spent (AUT-1, C4). The occurrence is the question's own number.
    """
    return "%s:%s:%s:%d" % (SCOPE, ticket, (record_hash or "")[:12],
                            max(1, int(occurrence or 1)))


def done_line(ticket, record_hash):
    """The one line the owner answers with: `DONE <KEY> <record hash>`.

    Exact, one line, in the owner's own comment: any other text is no approval,
    and `No, do not close` least of all. The hash binds the answer to the record
    it was asked about, so a new record needs a new line.
    """
    return "DONE %s %s" % (ticket, record_hash or "")


def ask_body(ticket, record, verdict, items, findings=()):
    """One ask: every item with its text and receipt, the commit, the verdict.

    Posted as the adapter's `comment` note (its first token is the object's
    kind), and the last two lines are the exact line to answer with and what
    else is not an answer (C1, C5). `findings` are P07's inventory lines: what
    still holds the ticket, and what the lead closed with a reason (R11).
    """
    lines = ["landed commit: %s" % (record.landed_commit if record else "-"),
             "verdict: %s" % (verdict.verdict if verdict else "-")]
    if record is not None and record.waiver_ids:
        lines.append("waivers: %s" % ", ".join(record.waiver_ids))
    lines.append("acceptance items:")
    for one in items or ():
        lines.append("- %s — receipt %s" % (one.get("text"),
                                           one.get("receipt_id")))
    if findings:
        lines.append("findings:")
        lines.extend(findings)
    lines.extend([
        "",
        "Answer in one comment on this ticket, from the owner account, in a "
        "normal comment -- not one restricted to a group or role, which this "
        "governor's credential cannot read: its whole text is the next line and "
        "nothing else; a quote, a code block, a list mark or one other word is "
        "not an answer, and a comment of yours after it is the answer instead:",
        done_line(ticket, record.record_hash if record else "")])
    # r27 (2): the caller's text alone -- the adapter puts its own
    # `comment: <ticket>` marker on once, and takes it off once when reading.
    return "\n" + "\n".join(lines)


class Ask:
    """What one ask command delivered, per ticket, and what stopped it."""

    __slots__ = ("ask_id", "rows", "state", "code", "detail")

    def __init__(self, ask_id=None, rows=(), state=CONFIRMED, code=None,
                 detail=None):
        self.ask_id = ask_id
        self.rows = tuple(rows)
        self.state = state
        self.code = code
        self.detail = detail

    @property
    def delivered(self):
        return self.state == CONFIRMED

    def as_dict(self):
        return {"ask_id": self.ask_id, "state": self.state,
                "code": self.code, "detail": self.detail,
                "tickets": [dict(one) for one in self.rows]}


class Closed:
    """What one close did: the state it read, the grant it spent, its record."""

    __slots__ = ("ticket", "state", "observed", "why", "record_hash",
                 "grant_id", "source_id", "intent_key", "evidence", "revision")

    def __init__(self, **values):
        for name in self.__slots__:
            setattr(self, name, values.get(name))

    @property
    def confirmed(self):
        return self.state == CONFIRMED

    def as_dict(self):
        return {name: getattr(self, name) for name in self.__slots__}


class Observed:
    """What the tracker says now, whose act it was, and what it flags."""

    __slots__ = ("ticket", "state", "attribution", "flagged", "record_hash",
                 "why")

    def __init__(self, **values):
        for name in self.__slots__:
            setattr(self, name, values.get(name))

    def as_dict(self):
        return {name: getattr(self, name) for name in self.__slots__}


class DoneGate:
    """The ask, the close and the observation, on one ledger and one tracker."""

    def __init__(self, ledger, adapter, register, writer=None, *,
                 owner_account=None, records=None, wrapper=None):
        if ledger is None or not hasattr(ledger, "connection"):
            raise DoneRefused("start", ifc.ARGUMENT_MISSING,
                              "a Done gate is built on the ledger")
        if adapter is None or not hasattr(adapter, "read_ticket"):
            raise DoneRefused("start", ifc.ARGUMENT_MISSING,
                              "a tracker adapter is required")
        if register is None or not hasattr(register, "require_grant"):
            raise DoneRefused("start", ifc.ARGUMENT_MISSING,
                              "the ruling register is required: a Done is an "
                              "approval's act (AUT-1)")
        self._ledger = ledger
        self._conn = ledger.connection()
        self._adapter = adapter
        self._register = register
        self._writer = writer
        self._records = records or closure_record.ClosureRecord(
            ledger, adapter, register)
        self._wrapper = wrapper
        if self._wrapper is None:
            if writer is None:
                raise DoneRefused("start", ifc.ARGUMENT_MISSING,
                                  "a RemoteWriter and the owner's account are "
                                  "required: the Done is a keyed write")
            self._wrapper = transition_wrapper.TransitionWrapper(
                writer, adapter, owner_account=owner_account,
                register=register)

    # -- reads -------------------------------------------------------------
    def record(self, ticket):
        """The ticket's current record, or None; an unreadable one refuses."""
        return self._records.current(ticket)

    def _closing_verdict(self, record, call):
        """The record's verdict, read now through the one reader (AB-1)."""
        if not record.verdict_id:
            raise DoneRefused(
                call, VERDICT_NOT_USABLE,
                "record %r names no verdict: no Done without a comparable A/B "
                "verdict or the owner's per-item waivers (AB-1)"
                % (record.record_hash,))
        try:
            answer = closure_verdict.assess(self._conn, record.verdict_id)
        except closure_verdict.VerdictRefused as exc:
            raise DoneRefused(
                call, VERDICT_NOT_USABLE,
                "%s: %s" % (exc.code, exc.detail)) from None
        if not answer.usable:
            raise DoneRefused(
                call, VERDICT_NOT_USABLE,
                "verdict %r does not close: %s"
                % (record.verdict_id,
                   "; ".join(detail for _code, detail in answer.reasons)
                   or "no verdict"), counts=answer.counts)
        latest = closure_verdict.latest_verdict(self._conn, answer.sprint)
        if latest is None or latest["id"] != record.verdict_id:
            raise DoneRefused(
                call, RECORD_STALE,
                "the record carries verdict %r; the sprint's latest is %r, so "
                "the record was issued for a verdict that has moved (CLO-1 R11)"
                % (record.verdict_id, latest["id"] if latest else None))
        return answer

    # -- the owner's answer ------------------------------------------------
    def _answer(self, ticket, source_id, record_hash):
        """The act is the owner's one exact line, read by P01's parser.

        `owner_lines` reads the lines a comment may carry (it drops fences,
        quotes and list/code markup, so a quotation approvals nothing) and
        `done_for` picks the DONE line for this ticket and this record's hash.
        Any other text is no approval; a line for another ticket, a line
        carrying another record's hash and a quoted or absent line are named
        apart. A new record needs a new line, because the hash is part of it.
        """
        comment_id = str(source_id).rsplit(":", 1)[-1]
        comments = self._adapter.read_comments(ticket)
        matches = [one for one in comments if one.comment_id == comment_id]
        if not matches:
            raise DoneRefused(
                "close", ANSWER_NOT_GIVEN,
                "%s is not on %s: there is no owner answer to read (AUT-2)"
                % (source_id, ticket))
        acts = owner_lines.acts_in(matches[0])
        dones = [one for one in acts if one.kind == "DONE"]
        if not dones:
            raise DoneRefused(
                "close", ANSWER_NOT_GIVEN,
                "the comment %s carries no `DONE %s %s` line of its own: any "
                "other text is no approval" % (source_id, ticket, record_hash))
        if not [one for one in dones if one.ticket == ticket]:
            raise DoneRefused(
                "close", ANSWER_WRONG_TICKET,
                "the answer on %s names another ticket: one Done is one "
                "ticket's line" % (ticket,))
        if owner_lines.done_for(acts, ticket, record_hash) is None:
            raise DoneRefused(
                "close", ANSWER_OLD_RECORD,
                "the answer names another record's hash, so it is an answer to "
                "an earlier ask: a new record needs a new line (CLO-1 R11)")
        # the same line again for the open question is the same yes (READ7-C F1):
        # the newest identical line is the act, and only a *different* later word
        # of the owner stops the close (READ7-B's rule)
        newest = self._newest_yes(comments, matches[0], ticket, record_hash)
        self._after(newest, comments, ticket, record_hash)
        return self._finish_answer(newest, ticket, record_hash)

    def _newest_yes(self, comments, act_comment, ticket, record_hash):
        """The owner's newest comment that is the same DONE line for this record."""
        newest = act_comment
        for one in comments:
            if one.author_id != act_comment.author_id:
                continue
            acts = owner_lines.acts_in(one)
            if acts and owner_lines.done_for(list(acts), ticket,
                                             record_hash) is not None:
                newest = one
        return newest

    def _finish_answer(self, act_comment, ticket, record_hash):
        try:
            import ask as ask_module
            question = self._question(ticket, record_hash)
            ask_module.record_answer(
                ask_module.stores_for(self._ledger, self._register),
                question_id=question, subject=question, text=record_hash,
                ask_id=question)
        except Exception as exc:                    # noqa: BLE001
            code = getattr(exc, "code", None) or "store_unreadable"
            if code not in ("duplicate_event", "event_duplicate", "duplicate"):
                raise DoneRefused("close", code,
                                  "the owner's answer could not be recorded: %s"
                                  % (exc,)) from None
        return act_comment

    def _question(self, ticket, record_hash):
        """The open ask's own key for this record, occurrence included."""
        try:
            rows = self._conn.execute(
                "SELECT payload FROM events WHERE entity_type='done_ask_gate' "
                "AND entity_id=? ORDER BY seq DESC", (str(ticket),)).fetchall()
        except Exception:                      # noqa: BLE001 - no store
            return ask_key(ticket, record_hash)
        for row in rows:
            try:
                body = json.loads(row["payload"] or "{}")
            except ValueError:
                continue
            if not isinstance(body, dict):
                continue
            if str(body.get("record_hash") or "") != str(record_hash):
                continue
            if str(body.get("state") or "open") != "open":
                continue
            return str(body.get("question")
                       or ask_key(ticket, record_hash,
                                  int(body.get("occurrence") or 1)))
        return ask_key(ticket, record_hash)

    def _after(self, act_comment, comments, ticket, record_hash):
        """A later owner comment refuses: the owner's **newest** word rules (C1).

        Read from the same listing, by the comment's position: a *different*
        word of the owner after the act (a no, a HOLD, a question, a corrected
        line, an edit) is the owner's newest word and stops the close, which must
        name that later comment as its source. The same DONE line again is the
        same yes (`_newest_yes`): the same line re-posted is not a new word, and
        the close lands on the newest one. The transition wrapper holds the same
        rule; this is the close's own reading of it, so the refusal comes before
        anything is written.
        """
        later = []
        seen = False
        for one in comments:
            if one.comment_id == act_comment.comment_id:
                seen = True
                continue
            if seen and one.author_id == act_comment.author_id:
                later.append(one.comment_id)
        if later:
            raise DoneRefused(
                "close", OWNER_SPOKE_AGAIN,
                "the owner wrote again on %s after %s (%s): the newest word is "
                "read, so the close names that comment's own line"
                % (ticket, act_comment.comment_id, later[-1]))

    def _findings(self, ticket, call):
        reading = self._records._store.findings(self._conn, ticket)
        if not reading.ok:
            raise DoneRefused(
                call, FINDINGS_UNREADABLE,
                "the findings of %r cannot be read (%s): a failed read is not "
                "no findings" % (ticket, reading.code), counts=reading.counts)
        # r33 (3): the owner is asked again here, not only when the record was
        # issued -- an owning ticket that has gone DONE since owns nothing
        import closure_residual
        unowned = [one for one in reading.rows
                   if one.open and one.source != "council"
                   and not closure_residual.owned_by(
                       self._conn, one.owner_ticket, ticket)]
        if unowned:
            raise DoneRefused(
                call, RESIDUAL_UNOWNED,
                "open finding(s) with no open owning ticket hold %r: %s (an "
                "owner is another ticket this project's store holds and is not "
                "DONE; a ticket of another project or tracker is not an owner "
                "here)" % (ticket, [one.finding_id for one in unowned]),
                counts=reading.counts)

    # -- the residual set --------------------------------------------------
    @staticmethod
    def residual_source():
        """P03's `check`, when its module is here; None says it is not (CTL-2)."""
        try:
            import closure_residual
        except ImportError:
            return None
        return getattr(closure_residual, "check", None)

    def _residuals(self, ticket, residual, git, call, extra=None,
                   own_intents=()):
        """The ticket's residual set, from its own source; the ticket owns none.

        `residual` is a callable the caller hands in (the shape P03's `check`
        has, plus the options); by default it is P03's `check` itself, called
        with the store's path and the options in `extra` (`repo`, `host`,
        `claims`, `evidence`), the git read-back handed in as `read_branch` and
        this close's own intents as `own_intents` — they come back as
        `settling`, never as residuals of somebody else's (C3). The closing
        ticket owns nothing: a residual whose owner is this ticket refuses (B1),
        and a source that failed or was not given refuses with its counts —
        never "no residuals" (CTL-2).
        """
        extra = dict(extra or {})
        own_intents = tuple(own_intents or ())
        if callable(residual):
            source = residual
            try:
                if _takes_git(source) and _takes(source, "own_intents"):
                    answer = source(self._conn, ticket, git=git,
                                    own_intents=own_intents)
                elif _takes_git(source):
                    answer = source(self._conn, ticket, git=git)
                else:
                    answer = source(self._conn, ticket)
            except ifc.InterfaceRefused as exc:
                raise DoneRefused(call, RESIDUAL_UNREADABLE,
                                  "the residual source refused: %s: %s"
                                  % (exc.code, exc.detail)) from None
            except Exception as exc:                      # noqa: BLE001
                mapped = _source_refusal(call, exc)
                if mapped is not None:
                    raise mapped from None
                raise
        else:
            source = self.residual_source()
            if source is None:
                raise DoneRefused(
                    call, RESIDUAL_NOT_GIVEN,
                    "the residual set is read from the store's own residual "
                    "source (P03's check); without it a close would rest on the "
                    "closer's list (CLO-3)")
            path = _store_path(self._conn) or str(getattr(self._ledger, "path",
                                                          "") or "")
            kwargs = {"repo": extra.get("repo"), "host": extra.get("host"),
                      "claims": tuple(extra.get("claims") or ()),
                      "evidence": tuple(extra.get("evidence") or ()),
                      "read_branch": git}
            for name, value in (("landed_commit", extra.get("landed_commit")),
                                ("read_runs", extra.get("read_runs")),
                                ("run_repo", extra.get("run_repo")),
                                ("own_intents", own_intents)):
                if _takes(source, name):
                    kwargs[name] = value
            try:
                answer = source(self._conn, ticket, path, **kwargs)
            except Exception as exc:                      # noqa: BLE001
                mapped = _source_refusal(call, exc)
                if mapped is not None:
                    raise mapped from None
                raise
        rows, counts, ok, refusals = _residual_answer(answer)
        if refusals:
            raise DoneRefused(call, RESIDUAL_UNOWNED, "; ".join(refusals[:3]),
                              counts=counts)
        if not ok:
            raise DoneRefused(
                call, RESIDUAL_UNREADABLE,
                "the residual set of %r could not be read; a failed read is "
                "not an empty set" % (ticket,), counts=counts)
        unowned = []
        for row in rows:
            if hasattr(row, "as_dict"):
                row = row.as_dict()
            if isinstance(row, dict):
                owner = row.get("owner_ticket") or row.get("owner")
                what = row.get("what") or row.get("summary") or row.get("id")
                owned = bool(row.get("owned", True))
            else:
                owner = getattr(row, "owner_ticket", None) or getattr(
                    row, "owner", None)
                what = getattr(row, "what", None) or getattr(row, "summary", None)
                owned = bool(getattr(row, "owned", True))
            if not owned or not owner or str(owner).strip() == ticket:
                unowned.append(str(what or "?"))
        if unowned:
            raise DoneRefused(
                call, RESIDUAL_UNOWNED,
                "residual(s) with no open owning ticket other than %r refuse "
                "the close: %s" % (ticket, unowned[:3]), counts=counts)
        return {"rows": len(rows), "counts": counts}

    def _items_now(self, ticket, record, body, call):
        """Every item of the record, against the ticket's text read at this moment.

        The record binds each item by the hash of its own text. The ticket's text
        is read again now and parsed into items the way the record was issued
        from it — the owner's verbatim rule is an item of its own that need not
        stand in the ticket's text — and each item is compared by its hash: an
        item whose text is another, one the record carries and the ticket no
        longer does, and one the ticket has added are each a record that is not
        this ticket's any more. An ask on such a record would put words to the
        owner it never read, so it refuses and posts nothing.
        """
        parsed = closure_record.parse_acceptance(body, allow_whole_text=True)
        if not parsed["ok"]:
            raise DoneRefused(
                call, RECORD_STALE,
                "ticket %r: the ticket's text cannot be read as items (%s: %s), "
                "so the record's items cannot be checked against it"
                % (ticket, parsed["code"], parsed["detail"]))
        now = [closure_store.item_text_hash(one) for one in parsed["items"]]
        recorded = [(one.get("item"), one.get("text_hash"))
                    for one in (record.items or ())]
        at = 0
        for index, (item_id, digest) in enumerate(recorded):
            if at < len(now) and now[at] == digest:
                at += 1
                continue
            if item_id == closure_record.VERBATIM_ITEM:
                continue        # the owner's words need not be in the ticket
            if at >= len(now):
                raise DoneRefused(
                    call, RECORD_STALE,
                    "ticket %r: item %r (position %d of the record) is missing "
                    "from the ticket's text now: the record is not this ticket's "
                    "any more" % (ticket, item_id, index + 1))
            raise DoneRefused(
                call, RECORD_STALE,
                "ticket %r: item %r is not the text the record was issued for: "
                "the ticket's item at that position hashes to %s and the record "
                "to %s" % (ticket, item_id, now[at][:12], (digest or "")[:12]))
        if at < len(now):
            raise DoneRefused(
                call, RECORD_STALE,
                "ticket %r: the ticket's text holds %d item(s) the record was "
                "not issued for (the first at position %d): an item was added"
                % (ticket, len(now) - at, at + 1))

    # -- the ask -----------------------------------------------------------
    def ask(self, tickets, *, ask_id=None, ruling_id=None, residual=None,
            residual_options=None, git=None, merged_pr=None,
            findings_request=None, text=None):
        """One ask command for the batch: the checks first, then the posts.

        Every check the close makes, except the owner's act (C5): a current
        record, a verdict that still closes, the ticket's text as the record was
        issued for — **item by item**, each item's own text hashed and compared
        with the ticket read at that moment — the findings, the residual set and
        the ledger's state, and a grant of this ticket's own scope. One ticket
        that fails stops the batch before anything is posted; a batch posted one
        by one names what landed and what did not, and the next call posts only
        the rest — each ticket's ask, "each once", never "all or none".
        `findings_request` is P07's inventory: the finding ids the ask is made
        with, listed in it, and a holding finding it omits refuses the ask.
        """
        keys = _tickets(tickets, "ask", batch=True)
        # L4: this ticket's earlier asks are settled first, like a close's own
        # attempt — a killed ask must not block the next one
        for ticket in keys:
            self._settle_asks(ticket)
        plan = []
        for ticket in keys:
            record = self.record(ticket)
            if record is None:
                raise DoneRefused(
                    "ask", RECORD_UNISSUED,
                    "ticket %r has no current closure record, so there is "
                    "nothing to ask Done on (CLO-1)" % (ticket,))
            verdict = self._closing_verdict(record, "ask")
            body = self._adapter.read_ticket(ticket).body
            self._items_now(ticket, record, body, "ask")
            if ruling_id is not None:
                rule = ("" if ruling_id is owner_rule.NONE
                        else self._records.verbatim_rule(ruling_id)[0])
                current, why = closure_record.is_current(record, body, verdict,
                                                         rule, conn=self._conn)
                if not current:
                    raise DoneRefused(
                        "ask", RECORD_STALE,
                        "ticket %r: %s: the ask would name a record that is not "
                        "current" % (ticket, why))
            if merged_pr is not None and not _merged(merged_pr,
                                                     record.landed_commit):
                raise DoneRefused(
                    "ask", LANDED_NOT_MERGED,
                    "ticket %r: the merged pull request is not the record's "
                    "landed commit (AR1-17)" % (ticket,))
            self._findings(ticket, "ask")
            found = None
            if findings_request is not None:
                found = _finding_inventory(self, ticket, findings_request)
            self._residuals(ticket, residual, git, "ask", dict(residual_options or {}, landed_commit=record.landed_commit))
            state = self._ledger.current_state(self._conn, "ticket", ticket)
            if state != "INTEGRATE":
                raise DoneRefused(
                    "ask", TICKET_NOT_READY,
                    "ticket %r is %r in the ledger: an ask for a Done it cannot "
                    "make closes nothing" % (ticket, state))
            occurrence = self._occurrence(ticket, record.record_hash)
            plan.append({"ticket": ticket, "record_hash": record.record_hash,
                         "occurrence": occurrence,
                         "intent_key": ask_key(ticket, record.record_hash,
                                               occurrence),
                         "body": text if text is not None else ask_body(
                             ticket, record, verdict, record.items or (),
                             found.lines() if found else ())})
        if self._writer is None:
            raise DoneRefused("ask", ifc.ARGUMENT_MISSING,
                              "an ask is a keyed write: no writer")
        rows = []
        for one in plan:
            # the body is the adapter's `comment` note; the key is appended by
            # the adapter and hashed by the writer from the same text
            body = one["body"]
            out = self._writer.send(
                self._adapter,
                lambda gated, intent, key=one["ticket"], body=body:
                gated.comment(key, body, intent),
                kind="comment", target=one["ticket"], body=body,
                key=one["intent_key"], ticket_key=one["ticket"])
            state = out.intent.state
            comment_id = (out.result.remote_id if out.result else None)
            rows.append({"ticket": one["ticket"],
                         "record_hash": one["record_hash"],
                         "intent_key": one["intent_key"],
                         "comment_id": comment_id,
                         "state": state, "why": out.why})
            if state == CONFIRMED:
                # the ask's own row: owner_channel reads the answer after this
                # comment, never from a second question (the lead's OPS-B 12)
                self._record_ask(one, comment_id)
        states = [one["state"] for one in rows]
        if all(state == "CONFIRMED" for state in states):
            final = CONFIRMED
        elif any(state == "CONFIRMED" for state in states):
            final = PARTIAL
        else:
            final = IN_DOUBT
        result = Ask(ask_id=ask_id or "ask-%s" % rows[0]["record_hash"][:12]
                     if rows else None, rows=rows, state=final)
        if final == PARTIAL:
            result.code = ASK_NOT_DELIVERED
            result.detail = ("%d of %d asks landed; the rest are not delivered"
                             % (sum(1 for s in states if s == "CONFIRMED"),
                                len(states)))
        return result

    def _occurrence(self, ticket, record_hash):
        """The open ask's occurrence, or the next one after a withdrawal.

        A repeated ask for a record whose question is still open is the same
        question (the same key, one comment). A question that was withdrawn is
        not: the next ask is a new occurrence, a new key and a new comment.
        """
        try:
            rows = self._conn.execute(
                "SELECT payload FROM events WHERE entity_type='done_ask_gate' "
                "AND entity_id=? ORDER BY seq", (str(ticket),)).fetchall()
        except Exception:                      # noqa: BLE001 - no store, first
            return 1
        highest = 0
        latest = None
        for row in rows:
            try:
                body = json.loads(row["payload"] or "{}")
            except ValueError:
                continue
            if not isinstance(body, dict) or str(body.get("record_hash") or "")                     != str(record_hash):
                continue
            highest = max(highest, int(body.get("occurrence") or 1))
            latest = str(body.get("state") or "open")
        if highest == 0:
            return 1
        return highest if latest == "open" else highest + 1

    def _record_ask(self, one, comment_id):
        """One `done_ask` row per asked record: the comment id is its floor."""
        ticket = str(one["ticket"])
        question = str(one["intent_key"])
        revision = self._ledger.current_revision(self._conn, GATE_ENTITY,
                                                 ticket)
        try:
            self._ledger.append(self._conn, ifc.Event(
                event_id="%s:%s:%s:%d" % (GATE_ENTITY, ticket,
                                          one["record_hash"][:12],
                                          int(one.get("occurrence") or 1)),
                kind="decision", entity_type=GATE_ENTITY, entity_id=ticket,
                at=self._record_now(), ticket_key=ticket,
                payload={"state": "open", "ticket": ticket,
                         "record_hash": str(one["record_hash"]),
                         "occurrence": int(one.get("occurrence") or 1),
                         "question": question,
                         "comment_id": str(comment_id or ""),
                         "asked_by": "DoneGate.ask",
                         "at": self._record_now()}), revision)
        except ifc.InterfaceRefused as exc:
            if getattr(exc, "code", None) not in ("duplicate_event",):
                raise

    def _record_now(self):
        """The closure library's one clock, so the row and the record agree."""
        try:
            return self._records._now()
        except Exception:                      # noqa: BLE001 - no clock, no text
            return ""

    def withdraw(self, ask, reason):
        """Withdraw an ask: one comment per ticket of it, keyed to the ask."""
        _text("withdraw", "reason", reason, required=True)
        if ask is None or not ask.rows:
            raise DoneRefused("withdraw", ifc.ARGUMENT_MISSING,
                              "the ask to withdraw is required")
        if self._writer is None:
            raise DoneRefused("withdraw", ifc.ARGUMENT_MISSING,
                              "a withdrawal is a keyed write: no writer")
        rows = []
        for one in ask.rows:
            key = "%swithdraw:%s:%s" % (KEY_PREFIX, one["ticket"],
                                        one["record_hash"][:12])
            body = (
                "\nthe Done ask for %s is withdrawn: %s\nrecord: %s"
                % (one["ticket"], reason, one["record_hash"]))
            out = self._writer.send(
                self._adapter,
                lambda gated, intent, ticket=one["ticket"], body=body:
                gated.comment(ticket, body, intent),
                kind="comment", target=one["ticket"], body=body, key=key,
                ticket_key=one["ticket"])
            rows.append({"ticket": one["ticket"], "state": out.intent.state,
                         "comment_id": (out.result.remote_id
                                        if out.result else None)})
        return {"ask_id": ask.ask_id, "tickets": rows,
                "state": CONFIRMED if all(one["state"] == "CONFIRMED"
                                          for one in rows) else IN_DOUBT}

    # -- the close ---------------------------------------------------------
    def close(self, tickets, source_id, *, ruling_id, intent_key=None,
              evidence=None, residual=None, residual_options=None, git=None,
              merged_pr=None, at="", findings_request=None):
        """One Done, for one ticket, on the owner's own comment.

        First settle, then judge (C3): this close's own key is
        `done_key(ticket, record hash)`; a stored attempt under it is settled by
        what stands on the ticket before anything is refused, so a kill or a lost
        reply ends when the same command is called again, and a finished close
        answers `already closed by this record`. The grant is this ticket's and
        this record's (C4) and is spent before the tracker is called; the same
        close key may go on with its own spent grant, nobody else. The owner's
        act is read again immediately before the write (C1): the line must still
        be there, unedited, and a later comment of the owner that is not itself
        that line is `owner_spoke_again`.
        """
        keys = _tickets(tickets, "close")
        ticket = keys[0]
        source = _text("close", "source_id", source_id, required=True)
        if ruling_id is not owner_rule.NONE:
            _text("close", "ruling_id", ruling_id, required=True)
        if not _comment_source(source):
            raise DoneRefused(
                "close", CLOSE_AT_OWN_MERGE,
                "%r is not the owner's comment on the ticket "
                "(`<host>:comment:<id>`): a merge never closes a ticket, and "
                "neither does any source but the owner's own comment (CLO-1)"
                % (source,))
        record = self.record(ticket)
        if record is None:
            raise DoneRefused(
                "close", RECORD_UNISSUED,
                "ticket %r has no current closure record: nothing proves what "
                "its Done would close on (CLO-1)" % (ticket,))
        key = intent_key or done_key(ticket, record.record_hash)
        if self._ledger.current_state(self._conn, "ticket", ticket) == "DONE":
            return Closed(ticket=ticket, state=ALREADY_CLOSED,
                          record_hash=record.record_hash, intent_key=key,
                          source_id=source,
                          why="already closed by this record")
        verdict = self._closing_verdict(record, "close")
        rule = ("" if ruling_id is owner_rule.NONE
                else self._records.verbatim_rule(ruling_id)[0])
        body = self._adapter.read_ticket(ticket).body
        current, why = closure_record.is_current(record, body, verdict, rule,
                                                  conn=self._conn)
        if not current:
            raise DoneRefused("close", RECORD_STALE,
                              "%s: the record is not current" % why)
        # L1/L3: this close's own attempt is settled first. A write that landed
        # is finished without reading the owner's comment again; doubt is doubt;
        # a write that never landed is sent again under its own spent approval.
        settled, own_id = self._settle_own(key)
        if settled == "confirmed":
            return self._record_done(ticket, record, ruling_id, residual, git,
                                     residual_options, source, key, at=at)
        act = self._answer(ticket, source, record.record_hash)
        # the same line again is the same yes, and the close lands on the newest
        # one: the wrapper's own reading and the transition's source name it
        newest = str(getattr(act, "comment_id", "") or "")
        if newest and newest != str(source).rsplit(":", 1)[-1]:
            source = "%s:%s" % (str(source).rsplit(":", 1)[0], newest)
        if merged_pr is None:
            raise DoneRefused(
                "close", LANDED_NOT_MERGED,
                "the landed commit must come from a merged pull request, read "
                "through the caller's own read; none was given (AR1-17)")
        if not _merged(merged_pr, record.landed_commit):
            raise DoneRefused(
                "close", LANDED_NOT_MERGED,
                "the merged pull request names %r, not the record's landed "
                "commit %r (AR1-17)"
                % (getattr(merged_pr, "merge_sha", None), record.landed_commit))
        self._findings(ticket, "close")
        if findings_request is not None:
            # R11: the close request carries its findings; one that holds the
            # ticket and is absent from it refuses, before anything is written
            _finding_inventory(self, ticket, findings_request)
        # first settle, then judge (C3): this close's own attempt is settled by
        # what stands on the ticket, so it is never a residual of its own
        try:
            self._residuals_or_doubt(ticket, record, residual, git,
                                     residual_options, own_id)
        except _Doubt:
            return Closed(ticket=ticket, state=IN_DOUBT,
                          record_hash=record.record_hash, intent_key=key,
                          source_id=source,
                          why="this close's own attempt is still open: come "
                              "back after the settle window")
        state = self._ledger.current_state(self._conn, "ticket", ticket)
        if state != "INTEGRATE":
            raise DoneRefused(
                "close", TICKET_NOT_READY,
                "ticket %r is %r in the ledger; a Done is the step out of "
                "INTEGRATE, and nothing is written from anywhere else"
                % (ticket, state))
        grant = self._spend_grant(ticket, record.record_hash, key)
        try:
            outcome = self._wrapper.transition(
                ticket, "DONE", source_id=source, intent_key=key,
                ticket_key=ticket, evidence=evidence,
                record_hash=record.record_hash)
        except transition_wrapper.WrapperRefused as exc:
            # the wrapper's own code travels unchanged: the approval is missing
            # or another author's, or the ticket does not carry the comment
            raise DoneRefused("close", exc.code, exc.detail) from None
        if not outcome.confirmed:
            # L1: a settle that ended NOT_FOUND leaves the attempt WRITTEN; the
            # writer's next send under the same key sends it again — once, with
            # the same target and status text, under the same spent approval
            try:
                stored = self._writer.intent(
                    key[len(remote_writes.KEY_PREFIX):])
            except Exception:                                  # noqa: BLE001
                stored = None
            if stored is not None and stored.state in ("WRITTEN", "NOT_FOUND"):
                try:
                    outcome = self._wrapper.transition(
                        ticket, "DONE", source_id=source, intent_key=key,
                        ticket_key=ticket, evidence=evidence,
                        record_hash=record.record_hash)
                except transition_wrapper.WrapperRefused as exc:
                    raise DoneRefused("close", exc.code, exc.detail) from None
        if not outcome.confirmed:
            return Closed(ticket=ticket, state=IN_DOUBT if outcome.state
                          == transition_wrapper.IN_DOUBT else NOT_CONFIRMED,
                          observed=outcome.observed, why=outcome.why,
                          record_hash=record.record_hash, grant_id=grant.grant_id,
                          source_id=source, intent_key=key,
                          evidence=outcome.evidence)
        with self._ledger.unit(self._conn):
            # C6: the facts the write rested on are read again where the state
            # is recorded; one that moved is a finding, opened in this unit
            moved = self._recheck(ticket, record, ruling_id)
            self._residuals(ticket, residual, git, "close",
                            dict(residual_options or {},
                                 landed_commit=record.landed_commit),
                            own_intents=())
            expected = self._ledger.current_revision(self._conn, "ticket",
                                                     ticket)
            made = self._ledger.advance_ticket(self._conn, ticket, "DONE",
                                              expected, at=at or "")
            finding_id = None
            if moved:
                finding_id = "close-moved:%s:%s" % (ticket,
                                                    record.record_hash[:12])
                self._records._store.record_finding(
                    self._conn, finding_id, ticket, "governor",
                    "closed after the write with a fact that moved: %s"
                    % "; ".join(moved))
        paged = None
        if finding_id is not None and self._writer is not None:
            # one page for the owner: the move is theirs to see (C6)
            body = (
                "\nthe ticket closed while a fact it closed on moved "
                "(%s); finding %s is open for it"
                % ("; ".join(moved), finding_id))
            key = "%spage:%s:%s" % (remote_writes.KEY_PREFIX, ticket,
                                    record.record_hash[:12])
            try:
                out = self._writer.send(
                    self._adapter,
                    lambda gated, intent: gated.comment(ticket, body, intent),
                    kind="page", target=ticket, body=body, key=key,
                    ticket_key=ticket)
                paged = out.intent.state == "CONFIRMED"
            except ifc.InterfaceRefused:
                paged = False
        return Closed(ticket=ticket, state=CONFIRMED,
                      observed=outcome.observed, why=outcome.why,
                      record_hash=record.record_hash, grant_id=grant.grant_id,
                      source_id=source, intent_key=key,
                      evidence=outcome.evidence,
                      revision=getattr(made, "revision_after", None))

    def _residuals_or_doubt(self, ticket, record, residual, git,
                            residual_options, own_id):
        """The residual set, with this close's own open attempt never a residual.

        P03 takes an intent it still sees as open as `settling`; one it has
        already settled refuses `intent_not_open`, and the close then reads the
        set without it — and if the set still names our own attempt, the answer
        is IN_DOUBT (come back), never `residual_unowned` (L1).
        """
        options = dict(residual_options or {},
                       landed_commit=record.landed_commit)
        access = (own_id,) if own_id else ()
        try:
            return self._residuals(ticket, residual, git, "close", options,
                                   own_intents=access)
        except DoneRefused as exc:
            named_ours = bool(own_id) and own_id in (exc.detail or "")
            if exc.code != INTENT_NOT_OPEN and not (
                    exc.code == RESIDUAL_UNOWNED and named_ours):
                raise
            try:
                return self._residuals(ticket, residual, git, "close", options,
                                       own_intents=())
            except DoneRefused as again:
                if own_id and own_id in (again.detail or ""):
                    raise _Doubt(own_id) from None
                raise

    def _settle_asks(self, ticket):
        """Settle this ticket's open asks: a killed ask blocks nothing (L4)."""
        prefix = "s6-ask:%s:" % ticket
        settled = []
        for one in self._writer.intents():
            if one.state not in remote_writes.OPEN_STATES:
                continue
            if one.ticket_key != ticket or one.kind != "comment":
                continue
            if not one.intent_id.startswith(prefix):
                continue
            try:
                with self._writer.holding(60) as lease:
                    out = self._writer.settle(self._adapter, one, lease)
                state = out.intent.state
            except (remote_writes.RemoteWriteRefused, ifc.InterfaceRefused):
                state = "doubt"
            settled.append((one.intent_id, state))
        return settled

    def _settle_own(self, close_key):
        """Settle this close's own stored attempt, if one is open (C3, L1, L3).

        Three answers, and the close acts on each: `CONFIRMED` is the write that
        landed and is finished first (a later edit of the owner's comment cannot
        undo a Done that is out, L3); `doubt` is the lost reply, answered
        IN_DOUBT; `NOT_FOUND` is a write that never landed, and the close sends
        the same stored attempt again under its own spent approval — once, on the
        same key (L1). A settle that cannot take the lease is doubt too.
        """
        intent_id = (close_key[len(remote_writes.KEY_PREFIX):]
                     if close_key.startswith(remote_writes.KEY_PREFIX)
                     else close_key)
        stored = self._writer.intent(intent_id)
        if stored is None:
            return None, None
        if stored.state == "CONFIRMED":
            # the write landed; a later edit of the owner's words cannot undo it
            return "confirmed", stored.intent_id
        if stored.state not in remote_writes.OPEN_STATES:
            return None, None
        try:
            with self._writer.holding(60) as lease:
                out = self._writer.settle(self._adapter, stored, lease)
        except (remote_writes.RemoteWriteRefused, ifc.InterfaceRefused):
            return "open", stored.intent_id
        state = out.intent.state
        if state == "CONFIRMED":
            return "confirmed", stored.intent_id
        return "open", stored.intent_id

    def _record_done(self, ticket, record, ruling_id, residual, git,
                     residual_options, source, key, at=""):
        """Record the Done the tracker already holds, in one unit (C3, C6)."""
        with self._ledger.unit(self._conn):
            moved = self._recheck(ticket, record, ruling_id)
            self._residuals(ticket, residual, git, "close",
                            dict(residual_options or {},
                                 landed_commit=record.landed_commit),
                            own_intents=())
            if self._ledger.current_state(self._conn, "ticket", ticket) \
                    != "DONE":
                expected = self._ledger.current_revision(self._conn, "ticket",
                                                         ticket)
                made = self._ledger.advance_ticket(self._conn, ticket, "DONE",
                                                  expected, at=at or "")
                if moved:
                    self._records._store.record_finding(
                        self._conn, "close-moved:%s:%s"
                        % (ticket, record.record_hash[:12]), ticket,
                        "governor", "closed after the write with a fact that "
                                    "moved: %s" % "; ".join(moved))
        return Closed(ticket=ticket, state=CONFIRMED,
                      observed="DONE", why="settled by the stored attempt",
                      record_hash=record.record_hash, source_id=source,
                      intent_key=key)

    def _spend_grant(self, ticket, record_hash, close_key):
        """The grant for this ticket and this record, spent before the write (C4).

        The same close key may go on with its own spent grant; a grant spent by
        another action, or one for another ticket or record, is not this close's
        and refuses without being used up.
        """
        scope = grant_scope(ticket, record_hash)
        action = "done:%s:%s" % (ticket, record_hash[:12])
        try:
            grant = self._register.require_grant(scope)
        except ifc.InterfaceRefused as exc:
            # this close's own spent grant may go on; another's may not (C4)
            row = self._register.connection().execute(
                "SELECT id, action_id FROM grants WHERE scope=? AND "
                "consumed_at IS NOT NULL", (scope,)).fetchone()
            if exc.code == ifc.GRANT_CONSUMED and row is not None \
                    and row["action_id"] == action:
                return self._register.grant(row["id"])
            raise DoneRefused("close", exc.code, exc.detail) from None
        try:
            grant = self._register.consume_grant(
                grant.grant_id, action_id=action,
                event_id="grant:%s:%s:1" % (grant.grant_id, close_key))
        except ifc.InterfaceRefused as exc:
            raise DoneRefused("close", exc.code, exc.detail) from None
        return grant

    def _recheck(self, ticket, record, ruling_id):
        """C6: what moved while the tracker was called, named for the finding."""
        moved = []
        current = self.record(ticket)
        if current is None or current.record_hash != record.record_hash:
            moved.append("the closure record")
        else:
            try:
                verdict = closure_verdict.assess(self._conn, record.verdict_id)
            except closure_verdict.VerdictRefused:
                verdict = None
            if verdict is not None and verdict.sprint:
                latest = closure_verdict.latest_verdict(self._conn,
                                                        verdict.sprint)
                if latest is None or latest["id"] != record.verdict_id:
                    moved.append("the verdict (the sprint's latest is %r)"
                                 % (latest["id"] if latest else None))
            rule = ("" if ruling_id is owner_rule.NONE
                    else self._records.verbatim_rule(ruling_id)[0])
            body = self._adapter.read_ticket(ticket).body
            ok, why = closure_record.is_current(record, body, verdict, rule,
                                                conn=self._conn)
            if not ok:
                moved.append("the record's facts (%s)" % why)
        for one in self._records._store.open_findings(self._conn, ticket):
            if one.open:
                moved.append("a finding %r" % one.finding_id)
        return moved

    # -- what the tracker says now ----------------------------------------
    def observe(self, ticket, intent_key=None, *, at=""):
        """The tracker's state, whose act it was, and what it flags."""
        _text("observe", "ticket", ticket, required=True)
        view = self._adapter.read_ticket(ticket)
        reader = getattr(self._adapter, "platform_word", None)
        done_word = str(reader("DONE")) if callable(reader) else "DONE"
        if view.state != done_word:
            return Observed(ticket=ticket, state=view.state, attribution=None,
                            flagged=None, record_hash=None,
                            why="not Done yet")
        record = self.record(ticket)
        flagged = None
        if record is None:
            flagged = "done_without_record"
        attribution = "unattributed"
        why = ("no intent key of ours: the Done is the owner's act, and this "
               "harness did not send it")
        if intent_key:
            try:
                found = self._adapter.lookup_by_key(intent_key)
            except ifc.InterfaceRefused as exc:
                if exc.code == ifc.KEY_LOOKUP_MISSING:
                    attribution = "unattributed"
                    why = ("our intent carries no object on the tracker, so "
                           "the Done is not ours (LED-4): it is the owner's, "
                           "and it is reported as such")
                else:
                    attribution = "unknown"
                    why = ("the key lookup said %s: whether this Done is ours "
                           "is not known" % exc.code)
            else:
                if found is not None:
                    attribution = "ours"
                    why = ("the key %r is on the tracker" % intent_key)
        return Observed(ticket=ticket, state=view.state,
                        attribution=attribution, flagged=flagged,
                        record_hash=record.record_hash if record else None,
                        why=why)


# ---------------------------------------------------------------------------
# The two close replays: the same rules over recorded rows (R-S2-6).
# ---------------------------------------------------------------------------

def replay_close(rows):
    """Replay recorded close events; return what was refused and what landed.

    A Done counts only from the owner's own comment -- `<host>:comment:<id>`
    (r31): any other source is `close_at_own_merge` -- a merge, a branch, a
    commit, or a Done that carries no source of its own while the ticket's own PR
    was just merged (the same event with the merge left implicit). A Done with no
    open pull request at all is `done_without_pr` (AR1-17). Neither refusal lands;
    only the owner's own comment on a ticket with an open PR does.
    """
    state = {}
    opened = {}
    merged = {}
    applied = []
    refused = []
    for row in rows:
        kind = row.get("type")
        ticket = row.get("ticket")
        if kind in ("pr.open", "pr.opened"):
            opened.setdefault(ticket, []).append(row.get("pr"))
            continue
        if kind in ("pr.merge", "pr.merged"):
            merged.setdefault(ticket, []).append(row)
            continue
        if kind not in ("ticket.done", "ticket.DONE", "done"):
            continue
        source = str(row.get("source") or "").strip()
        own = [one for one in merged.get(ticket, ())
               if one.get("pr") is not None and one.get("pr") == row.get("pr")]
        if not _comment_source(source) or (own and not source):
            refused.append({"code": CLOSE_AT_OWN_MERGE, "ticket": ticket,
                            "row": row,
                            "why": "only the owner's own comment closes: the "
                                   "ticket's merge and every other source do "
                                   "not"})
            continue
        if not opened.get(ticket):
            refused.append({"code": DONE_WITHOUT_PR, "ticket": ticket,
                            "row": row,
                            "why": "a Done with no open pull request (AR1-17)"})
            continue
        state[ticket] = "DONE"
        applied.append({"ticket": ticket, "row": row})
    return {"applied": applied, "refused": refused, "state": dict(state)}


# ---------------------------------------------------------------------------
# The shipped check (CTL-1): one scene, a real store, the real path.
# ---------------------------------------------------------------------------

LANE = "s6/p06-scene"
SCENE_REPO = "example/repo"
POLICY = {"scan": "secret-engine/v1", "fail_closed": True}
SCENE_NOW = "2026-12-24T10:00:00"
SCENE_TICKET = closure_record.SCENE_TICKET
SCENE_OWNER = "owner-account-1"
SCENE_COMMENT = "1001"
SCENE_TREE = closure_record.SCENE_TREE
SCENE_COMMIT = closure_record.SCENE_COMMIT


def scene_world(scene, path=None):
    """A real store from P05's scene builder, plus the gate, writer and grant."""
    import tempfile

    import jira_adapter
    import lease_store as leases_module
    import outbound_gate
    import selftest_gate

    if path is None:
        root = tempfile.mkdtemp(prefix="bvh-s6-p06-scene-")
        path = Path(root) / "control.db"
    if not isinstance(scene, dict):
        raise DoneRefused("scene", ifc.REQUEST_INVALID,
                          "a scene is an object, not %r" % type(scene).__name__)
    scene = dict(scene)
    for name, kind in (("grant", dict), ("comments", list), ("batch", list),
                       ("residual", list), ("rows", list), ("evidence", dict)):
        value = scene.get(name)
        if value is not None and not isinstance(value, kind):
            raise DoneRefused(
                "scene", ifc.REQUEST_INVALID,
                "the scene's %s is %s, not %r"
                % (name, "an object" if kind is dict else "a list",
                   type(value).__name__))
    comments = [{"id": SCENE_COMMENT, "author": {"accountId": SCENE_OWNER},
                 "created": "2026-12-20T09:00:00", "body": "yes, close it"}]
    comments.extend(scene.get("comments") or ())
    scene.setdefault("comments", comments)
    saved = os.environ.get(selftest_gate.ENV)
    os.environ[selftest_gate.ENV] = jira_adapter.selftest_token()
    try:
        base = closure_record.scene_world(scene, path)
        transport = base["adapter"]._transport
        transport.scene["comments"] = comments
        gate = outbound_gate.OutboundGate(conn=base["conn"], lane=LANE,
                                         policy=POLICY)
        adapter = gate.gated_tracker(base["adapter"])
    finally:
        if saved is None:
            os.environ.pop(selftest_gate.ENV, None)
        else:
            os.environ[selftest_gate.ENV] = saved
    path = Path(base["path"])
    leases = leases_module.LeaseStore(
        path, clock=lambda: remote_writes._iso(__import__("time").time()))
    writer = remote_writes.RemoteWriter(
        path, lane=LANE, policy=POLICY, repo=SCENE_REPO, settle_seconds=30,
        sleep=lambda _seconds: None, lease_store=leases)
    register = base["register"]
    grant = scene.get("grant")
    if grant:
        # the scope names the ticket and the record's hash; the scene's record is
        # issued later, so the grant is created after it, in `run_scene`
        pass
    records = closure_record.ClosureRecord(
        base["ledger"], adapter, register, store=base["store"])
    gate_object = DoneGate(base["ledger"], adapter, register, writer,
                          owner_account=SCENE_OWNER, records=records)
    return dict(base, path=path, adapter=adapter, writer=writer, gate=gate,
                register=register, done=gate_object, transport=transport)


def _scene_issue(world, scene):
    """Issue the record the close and the ask need, through P05's own path."""
    return world["done"]._records.issue(
        scene.get("ticket") or SCENE_TICKET,
        scene.get("landed_commit") or SCENE_COMMIT,
        scene.get("landed_tree") or SCENE_TREE,
        world["ruling_id"], sprint="s2",
        residual=closure_record.scene_residual(scene.get("residual") or ()),
        at=SCENE_NOW)


def run_scene(scene):
    """Run one scene through the shipped path; return what it answered."""
    world = scene_world(scene)
    try:
        case = scene.get("case") or "close"
        if case == "issue":
            return {"case": case, "issued": _scene_issue(world, scene).as_dict()}
        if case == "replay":
            return dict(case=case, **replay_close(scene.get("rows") or ()))
        issued = None
        if case != "ask" and scene.get("record", True):
            issued = _scene_issue(world, scene)
        if case == "ask":
            if scene.get("record", True):
                _scene_issue(world, scene)
            tickets = scene.get("batch") or [scene.get("ticket")
                                            or SCENE_TICKET]
            return {"case": case, "ask": world["done"].ask(
                tickets, ruling_id=world["ruling_id"],
                residual=closure_record.scene_residual(
                    scene.get("residual") or ())).as_dict()}
        if case == "close":
            ticket = (scene.get("batch") or [scene.get("ticket")
                                            or SCENE_TICKET])[0]
            answer = scene.get("answer")
            if answer is None and issued is not None:
                answer = done_line(ticket, issued.record.record_hash)
            if answered := (answer is not None):
                comments = world["transport"].scene.setdefault("comments", [])
                row = {"id": SCENE_COMMENT,
                       "author": {"accountId": scene.get("answer_by")
                                  or SCENE_OWNER},
                       "created": "2026-12-20T09:00:00", "body": answer}
                if scene.get("answer_comment"):
                    row["id"] = scene["answer_comment"]
                comments[:] = [one for one in comments
                               if str(one.get("id")) != str(row["id"])]
                comments.append(row)
            if scene.get("grant") and issued is not None:
                grant_id = (scene.get("grant") or {}).get("id") or "G-DONE"
                world["register"].record_grant(ifc.Grant(
                    grant_id=grant_id,
                    scope=grant_scope(ticket, issued.record.record_hash),
                    state="pending",
                    source_id=(scene.get("grant") or {}).get("source")
                    or "jira:comment:%s" % SCENE_COMMENT,
                    source_kind="owner_comment"))
                world["register"].activate_grant(grant_id)
            closed = world["done"].close(
                scene.get("batch") or [scene.get("ticket") or SCENE_TICKET],
                scene.get("source") or "jira:comment:%s" % SCENE_COMMENT,
                ruling_id=world["ruling_id"],
                intent_key=scene.get("intent"),
                evidence=scene.get("evidence"),
                residual=closure_record.scene_residual(
                    scene.get("residual") or ()),
                git=scene.get("git"), at=SCENE_NOW,
                merged_pr=scene.get("merged_pr") or ifc.PrView(
                    repo=SCENE_REPO, number=1, head_ref="step/scene",
                    head_sha=scene.get("landed_commit") or SCENE_COMMIT,
                    base_ref="integration/s2", base_sha="0" * 40,
                    author_id="agent-account-1", state="merged",
                    mergeable=True,
                    merge_sha=scene.get("landed_commit") or SCENE_COMMIT))
            return {"case": case, "closed": closed.as_dict()}
        if case == "observe":
            return {"case": case, "observed": world["done"].observe(
                scene.get("ticket") or SCENE_TICKET,
                scene.get("intent")).as_dict()}
        raise DoneRefused("scene", ifc.ARGUMENT_MISSING,
                          "%r is not a scene case" % (case,))
    finally:
        try:
            world["writer"].close()
        except Exception:
            pass
        try:
            world["conn"].close()
        except Exception:
            pass


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--scene", help="a JSON scene the offline check runs")
    parser.add_argument("--db", help="a control.db to read a record from")
    parser.add_argument("--ticket")
    args = parser.parse_args(sys.argv[1:] if argv is None else list(argv))
    if bool(args.scene) == bool(args.db):
        parser.error("name exactly one of --scene and --db")
    if args.db:
        if not args.ticket:
            parser.error("--db needs --ticket")
        ledger = None
        try:
            ledger = ledger_module.Ledger.open(args.db)
            store = closure_store.ClosureStore(ledger)
            record = store.current(ledger.connection(), args.ticket)
        except (closure_store.ClosureRefused, ifc.InterfaceRefused,
                schema.SchemaRefused) as exc:
            print(json.dumps({"ok": False, "code": exc.code,
                              "detail": exc.detail}, indent=2, sort_keys=True))
            return 2
        finally:
            if ledger is not None:
                ledger.close()
        print(json.dumps({"ok": record is not None,
                          "ticket": args.ticket,
                          "record_hash": record.record_hash if record else None},
                         indent=2, sort_keys=True))
        return 0 if record is not None else 1
    try:
        scene = json.loads(Path(args.scene).read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        print(json.dumps({"code": "scene_unreadable",
                          "detail": "%s: %s" % (type(exc).__name__, exc)}))
        return 2
    try:
        result = run_scene(scene)
    except DoneRefused as exc:
        print(json.dumps({"code": exc.code, "detail": exc.detail,
                          "counts": exc.counts}))
        return 1
    except ifc.InterfaceRefused as exc:
        print(json.dumps({"code": exc.code, "detail": exc.detail}))
        return 1
    except closure_record.RecordRefused as exc:
        print(json.dumps({"code": exc.code, "detail": exc.detail,
                          "counts": exc.counts}))
        return 1
    except Exception as exc:                                  # noqa: BLE001
        # a wrong shape is a refusal with a code, never a traceback
        print(json.dumps({"code": "scene_invalid",
                          "detail": "%s: %s" % (type(exc).__name__, exc)}))
        return 2
    print(json.dumps(result, sort_keys=True))
    return 0


if __name__ == "__main__":
    sys.exit(main())
