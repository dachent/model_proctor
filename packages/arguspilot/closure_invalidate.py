#!/usr/bin/env python3
"""closure_invalidate — P07: record invalidation and the finding inventory (R11).

Two things the governor does before it does anything else after a start, and the
finding rule the close and the ask obey:

1. **Every issued record is compared with what the ticket is now.** The record's
   acceptance text hash, its landed commit and its verdict are re-read (CLO-1
   R24) through `closure_record.is_current` and `closure_verdict`, and the ticket
   is read through the adapter. Unchanged: the record still closes, exactly as
   before. Changed: the record is cleared (`ClosureStore.clear_record`), the Done
   ask for that record is withdrawn through P06's `done_ask.DoneGate.withdraw`,
   and one page goes to the owner; a Done is then refused (`record_unissued`)
   until a new record proves it. A text changed while the governor was down is
   found by this same read, because nothing in the record carries "what the text
   was last time" — the record carries the hash, and the hash is compared with
   the text as it stands now (R24).

2. **Unreadable is doubt, never a change and never a clearance.** A text, a
   landed commit or a verdict that cannot be read leaves the record exactly as
   it is (nothing is cleared, nothing closes) and is named: clearing on a fact
   nobody read would withdraw an honest ask; closing on it would close on a
   record nobody checked.

3. **The finding inventory.** Every open finding of the runner or the governor
   for the ticket holds the close. A finding the lead closed with a reason does
   not hold it and is listed; a finding that holds but is absent from the close
   request refuses the close (`finding_missing`). An unreadable finding store
   refuses with its counts — a failed read is not "no findings" (CTL-2, D4).

**The order of a change, and why it is this order.** Withdraw, then page, then
clear. Each of the three is keyed on the ticket and the record hash, so a
restart after a kill between two of them writes the same three objects again —
one comment, one page, one clear — and finishing the run finishes the change.
The clear is last because it is the only step that removes the record a close
reads: everything that must be visible beside the record (the withdrawal and the
page) is out before the record goes. A withdrawal or page that cannot be
confirmed stops the change before the clear and is refused, not swallowed.

This module writes the record's clearing and its own page; it does not re-decide
whether a Done may be written (P06's close), whether a record may be issued
(P05) or what a record is (S6-A's store) — it uses those.

Stdlib only, Python 3.10.

CLI:
  python packages/arguspilot/closure_invalidate.py --scene scene.json
"""
import argparse
import json
import os
import sys
from typing import NamedTuple, Optional

_HERE = os.path.dirname(os.path.abspath(__file__))
_REPO = os.path.dirname(os.path.dirname(_HERE))
_CORE = os.path.join(_REPO, "core")
for _path in (_CORE, _HERE):
    if _path not in sys.path:
        sys.path.insert(0, _path)

import closure_record  # noqa: E402
import closure_store  # noqa: E402
import closure_verdict  # noqa: E402
import done_ask  # noqa: E402
import interfaces as ifc  # noqa: E402
import jira_adapter  # noqa: E402
import ledger as ledger_module  # noqa: E402
import remote_writes  # noqa: E402
import state_schema as schema  # noqa: E402

INTERFACE = "ClosureInvalidate"
#: The controls this module ships (CTL-1); core/control_registry.py scans it.
CONTROLS = ("ctl-s6-start-check", "ctl-s6-finding-hold", "ctl-s6-doubt")

# The outcome codes of one ticket's start check (a `Start.code`): a doubt names
# the fact that was not read, a change names itself in `Start.why`.
TEXT_UNREADABLE = "text_unreadable"
LANDED_UNREADABLE = "landed_unreadable"
VERDICT_UNREADABLE = "verdict_unreadable"
RULE_UNREADABLE = "rule_unreadable"
RECORD_UNREADABLE = "record_unreadable"
# The refusals: a change that cannot be finished writes no clear.
WITHDRAW_NOT_GIVEN = "withdraw_not_given"
ASK_NOT_WITHDRAWN = "ask_not_withdrawn"
PAGE_NOT_DELIVERED = "page_not_delivered"
CLEAR_REFUSED = "clear_refused"
FINDINGS_UNREADABLE = "findings_unreadable"
FINDING_MISSING = "finding_missing"
FINDING_REQUEST_INVALID = "finding_request_invalid"

DOUBT_CODES = (TEXT_UNREADABLE, LANDED_UNREADABLE, VERDICT_UNREADABLE,
               RULE_UNREADABLE, RECORD_UNREADABLE)
CODES = DOUBT_CODES + (WITHDRAW_NOT_GIVEN, ASK_NOT_WITHDRAWN, PAGE_NOT_DELIVERED,
                       CLEAR_REFUSED, FINDINGS_UNREADABLE, FINDING_MISSING,
                       FINDING_REQUEST_INVALID)
REFUSALS = set(ifc.CODES) | set(CODES) | set(closure_store.CODES)

#: The one finding source that does not hold a close (R11): a council finding is
#: listed, not holding -- the lead's own reason closes it. Exactly that word: no
#: trimming, no case folding (r33), so `"COUNCIL"` and `" council "` are sources
#: this module has never heard of and hold. Every other source holds (CLO-3 R11
#: names the runner's and governor's findings -- review, disproof, CI warning).
LISTED_SOURCES = ("council",)


def _holds(source):
    """Does an open finding from this source hold the close? All but council."""
    return not (isinstance(source, str) and source in LISTED_SOURCES)


def _owned_elsewhere(conn, finding, ticket):
    """Is this finding's owning ticket open here? Then it does not hold (r35).

    An owned finding of any source but council stays OPEN and simply does not
    hold while its owner is open; when the owner is DONE it holds again. The
    owner is asked through P03's one function; an unreadable store counts as no
    owner, so the finding holds (the safe side).
    """
    owner = getattr(finding, "owner_ticket", None)
    if not (isinstance(owner, str) and owner.strip()):
        return False
    try:
        import closure_residual
        return closure_residual.owned_by(conn, owner, ticket)
    except Exception:                          # noqa: BLE001 - unreadable holds
        return False

CURRENT = "current"
CHANGED = "changed"
NO_RECORD = "no_record"
DOUBT = "doubt"


class InvalidRefused(RuntimeError):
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
            raise InvalidRefused(call, ifc.ARGUMENT_MISSING,
                                 "%s is required" % name)
        return None
    if not isinstance(value, str):
        raise InvalidRefused(call, ifc.ARGUMENT_MISSING,
                             "%s is a string, not %s"
                             % (name, type(value).__name__))
    if required and not value.strip():
        raise InvalidRefused(call, ifc.ARGUMENT_MISSING, "no %s given" % name)
    return value


class Start(NamedTuple):
    """What one ticket's start check read, and what it did about it."""

    ticket: str
    state: str
    why: str = ""
    code: Optional[str] = None
    record_hash: Optional[str] = None
    legs: tuple = ()
    counts: dict = {}

    @property
    def closes(self):
        """The record still stands, on facts read now: a close may read it."""
        return self.state == CURRENT

    def as_dict(self):
        return {"ticket": self.ticket, "state": self.state, "why": self.why,
                "code": self.code, "record_hash": self.record_hash,
                "legs": list(self.legs), "counts": dict(self.counts),
                "closes": self.closes}


def _counts(found, failed):
    return {"found": found, "read": found - failed, "failed": failed}


def _landed(value):
    """(commit, why) from what the caller read: a hash, a PR view, or a read.

    A merge read through the code host answers with the head it merged; a
    mapping or an object carrying `merge_sha` or `head_sha` is that answer. A
    callable is the read itself (S6-A's seam): it is entered here, and a failure
    is doubt, never a change.
    """
    if value is None:
        return None, "no merged change was read for the ticket"
    if callable(value):
        try:
            value = value()
        except ifc.InterfaceRefused as exc:
            return None, "%s: %s" % (exc.code, exc.detail or "")
        except Exception as exc:                                # noqa: BLE001
            return None, "%s: %s" % (type(exc).__name__, exc)
        return _landed(value)
    if isinstance(value, str):
        if not value.strip():
            return None, "the merged change names no commit"
        return value.strip(), ""
    if isinstance(value, dict):
        for name in ("merge_sha", "head_sha"):
            one = value.get(name)
            if isinstance(one, str) and one.strip():
                return one.strip(), ""
        return None, "the merged change names no commit (no merge_sha, no head_sha)"
    for name in ("merge_sha", "head_sha"):
        one = getattr(value, name, None)
        if isinstance(one, str) and one.strip():
            return one.strip(), ""
    return None, "the merged change names no commit (no merge_sha, no head_sha)"


def _facts(conn, ticket, adapter, ruling_id, records, store):
    """The record and the three facts compared with it: (values, doubt-why)."""
    try:
        record = store.current(conn, ticket)
    except closure_store.ClosureRefused as exc:
        return {"record": None}, (RECORD_UNREADABLE, "%s: %s"
                                  % (exc.code, exc.detail or ""))
    except ifc.InterfaceRefused as exc:
        return {"record": None}, (RECORD_UNREADABLE, "%s: %s"
                                  % (exc.code, exc.detail or ""))
    if record is None:
        return {"record": None}, None
    gathered = {"record": record}
    try:
        rule, _source = records.verbatim_rule(ruling_id)
    except (closure_record.RecordRefused, ifc.InterfaceRefused) as exc:
        return gathered, (RULE_UNREADABLE, "%s: %s"
                          % (getattr(exc, "code", "?"),
                             getattr(exc, "detail", "") or ""))
    gathered["rule"] = rule
    try:
        view = adapter.read_ticket(ticket)
    except ifc.InterfaceRefused as exc:
        return gathered, (TEXT_UNREADABLE, "%s: %s" % (exc.code, exc.detail or ""))
    except Exception as exc:                                    # noqa: BLE001
        return gathered, (TEXT_UNREADABLE, "%s: %s"
                          % (type(exc).__name__, exc))
    body = getattr(view, "body", None)
    if not isinstance(body, str) or not body.strip():
        return gathered, (TEXT_UNREADABLE,
                          "the ticket carries no readable description")
    gathered["body"] = body
    verdict = None
    if record.verdict_id:
        try:
            verdict = closure_verdict.assess(conn, record.verdict_id)
        except closure_verdict.VerdictRefused as exc:
            return gathered, (VERDICT_UNREADABLE, "%s: %s"
                              % (exc.code, exc.detail))
        except ifc.InterfaceRefused as exc:
            return gathered, (VERDICT_UNREADABLE, "%s: %s"
                              % (exc.code, exc.detail or ""))
    gathered["verdict"] = verdict
    return gathered, None


def _moved(conn, record, body, verdict, rule, landed):
    """The facts that no longer match the record: a list of what moved."""
    moved = []
    current, why = closure_record.is_current(record, body, verdict, rule,
                                              conn=conn)
    if not current:
        moved.append(why)
    if record.verdict_id and verdict is not None and verdict.sprint:
        latest = closure_verdict.latest_verdict(conn, verdict.sprint)
        if latest is None or latest["id"] != record.verdict_id:
            moved.append("the verdict moved (the sprint's latest is %r)"
                         % (latest["id"] if latest else None))
    if landed != record.landed_commit:
        moved.append("the landed commit moved (%r is not %r)"
                     % (landed, record.landed_commit))
    return moved


def _ask(record):
    """The ask this record was asked with (one ask per ticket and record, P06)."""
    return done_ask.Ask(
        ask_id="ask-%s" % (record.record_hash or "")[:12],
        rows=({"ticket": record.ticket_key,
               "record_hash": record.record_hash},),
        state=done_ask.CONFIRMED)


#: The text the tracker carries for a change. One record, one body: the store
#: settles a retry by what the key holds, so a second attempt at the same
#: record must send the same words. What actually moved is in the clear event
#: and in the report, where it can be as detailed as it likes.
CHANGE_TEXT = "the facts this record was issued for have moved"


def _page(ticket, record, writer, adapter):
    """One page, keyed on the ticket and the record: the owner sees the change."""
    body = jira_adapter.comment_note(
        ticket,
        "\nthe closure record of %s is no longer current and has been cleared: "
        "%s.\nrecord: %s\nA Done is refused until a new record proves the "
        "ticket's acceptance text, its landed commit and its verdict again."
        % (ticket, CHANGE_TEXT, record.record_hash))
    key = "%ss6-invalidate:%s:%s" % (remote_writes.KEY_PREFIX, ticket,
                                     (record.record_hash or "")[:12])
    return writer.send(
        adapter,
        lambda gated, intent: gated.comment(ticket, body, intent),
        kind="page", target=ticket, body=body, key=key, ticket_key=ticket)


def _ask_sent(writer, ticket, record_hash):
    """Was a Done ask for this record ever sent? A store that cannot say refuses."""
    key = done_ask.ask_key(ticket, record_hash)
    try:
        stored = writer.intent_by_key(key)
    except Exception as exc:                                    # noqa: BLE001
        raise InvalidRefused(
            "check", ASK_NOT_WITHDRAWN,
            "whether an ask for %s was sent cannot be read (%s): the record is "
            "not cleared while an ask may stand"
            % (ticket, getattr(exc, "code", type(exc).__name__))) from None
    return stored is not None


def check(conn, ticket, adapter, *, ruling_id, records, landed=None, gate=None,
          writer=None, store=None, at="", invalidated_by="governor"):
    """Compare one ticket's record with the facts as they stand now.

    Returns a `Start`: `current` (the record still closes), `no_record`,
    `doubt` (a fact was not read: nothing is cleared, nothing closes) or
    `changed` (the record was cleared, the ask withdrawn and one page sent).
    `gate` is P06's `DoneGate` and `writer` the `RemoteWriter` its adapter is
    gated by: both are required for a change and are refused, not skipped, when
    the change needs them.
    """
    ticket = _text("check", "ticket", ticket, required=True)
    _text("check", "ruling_id", ruling_id, required=True)
    if records is None or not hasattr(records, "verbatim_rule"):
        raise InvalidRefused("check", ifc.ARGUMENT_MISSING,
                             "P05's record reader is required: the rule the "
                             "record was issued with is the ticket's own")
    if adapter is None or not hasattr(adapter, "read_ticket"):
        raise InvalidRefused("check", ifc.ARGUMENT_MISSING,
                             "a tracker adapter is required: the ticket's text "
                             "is the tracker's")
    store = store or closure_store.ClosureStore(conn)
    facts, doubt = _facts(conn, ticket, adapter, ruling_id, records, store)
    record = facts.get("record")
    if doubt is not None:
        return Start(ticket=ticket, state=DOUBT, why=doubt[1], code=doubt[0],
                     record_hash=record.record_hash if record else None,
                     counts=_counts(5, 1))
    if record is None:
        return Start(ticket=ticket, state=NO_RECORD,
                     why="the ticket has no current record", counts=_counts(5, 0))
    landed_now, landed_why = _landed(landed)
    if landed_now is None:
        return Start(ticket=ticket, state=DOUBT, why=landed_why,
                     code=LANDED_UNREADABLE, record_hash=record.record_hash,
                     counts=_counts(5, 1))
    moved = _moved(conn, record, facts["body"], facts["verdict"],
                   facts["rule"], landed_now)
    if not moved:
        return Start(ticket=ticket, state=CURRENT,
                     why="the record's facts are the ticket's",
                     record_hash=record.record_hash, counts=_counts(5, 0))
    reason = ("record %s: %s" % ((record.record_hash or "")[:12],
                                 "; ".join(moved)))
    if gate is None or not hasattr(gate, "withdraw"):
        raise InvalidRefused(
            "check", WITHDRAW_NOT_GIVEN,
            "the record of %s is not current (%s) and the Done ask for it must "
            "be withdrawn: P06's gate was not given, so nothing was cleared "
            "and nothing closes" % (ticket, reason))
    if writer is None or not hasattr(writer, "send"):
        raise InvalidRefused(
            "check", WITHDRAW_NOT_GIVEN,
            "the record of %s is not current and the page and the withdrawal "
            "are keyed writes: no writer was given" % (ticket,))
    legs = []
    if _ask_sent(writer, ticket, record.record_hash):
        try:
            answer = gate.withdraw(_ask(record), CHANGE_TEXT)
        except (remote_writes.RemoteWriteRefused, ifc.InterfaceRefused,
                done_ask.DoneRefused) as exc:
            raise InvalidRefused(
                "check", ASK_NOT_WITHDRAWN,
                "the withdrawal of the ask for %s refused (%s): the record is "
                "not cleared while its ask may stand"
                % (ticket, getattr(exc, "code", type(exc).__name__))) from None
        if answer.get("state") != done_ask.CONFIRMED:
            raise InvalidRefused(
                "check", ASK_NOT_WITHDRAWN,
                "the withdrawal of the ask for %s is %r, not confirmed: the record "
                "is not cleared while its ask may stand"
                % (ticket, answer.get("state")))
        legs.append("withdrawn")
    else:
        # no ask was ever sent for this record: the owner gets the page, and no
        # withdrawal speaks of a question that was never asked
        legs.append("no_ask")
    try:
        paged = _page(ticket, record, writer, adapter)
    except (remote_writes.RemoteWriteRefused, ifc.InterfaceRefused) as exc:
        raise InvalidRefused(
            "check", PAGE_NOT_DELIVERED,
            "the page about %s refused (%s): the record is not cleared while "
            "the owner has not been told"
            % (ticket, getattr(exc, "code", type(exc).__name__))) from None
    if paged.intent.state != "CONFIRMED":
        raise InvalidRefused(
            "check", PAGE_NOT_DELIVERED,
            "the page about %s is %r, not confirmed: the record is not cleared "
            "while the owner has not been told" % (ticket, paged.intent.state))
    legs.append("paged")
    try:
        store.clear_record(conn, ticket, reason,
                           store.revision(conn, ticket),
                           cleared_by=invalidated_by, at=at)
    except closure_store.ClosureRefused as exc:
        raise InvalidRefused(
            "check", CLEAR_REFUSED,
            "%s: the record of %s is not cleared (%s)"
            % (exc.code, ticket, exc.detail or ""),
            counts=exc.counts) from None
    legs.append("cleared")
    return Start(ticket=ticket, state=CHANGED, why=reason,
                 record_hash=record.record_hash, legs=tuple(legs),
                 counts=_counts(5, 0))


def sweep(conn, tickets, adapter, **options):
    """`check` over every ticket; one ticket's refusal does not stop the rest."""
    if isinstance(tickets, str):
        tickets = [tickets]
    if not isinstance(tickets, (list, tuple)):
        raise InvalidRefused("sweep", ifc.REQUEST_INVALID,
                             "tickets is a list of keys, not %s"
                             % type(tickets).__name__)
    out = []
    for ticket in tickets:
        try:
            out.append(check(conn, ticket, adapter, **options))
        except (InvalidRefused, ifc.InterfaceRefused,
                closure_record.RecordRefused) as exc:
            out.append(Start(ticket=str(ticket), state=DOUBT,
                             why=str(exc), code=getattr(exc, "code", "?")))
    return tuple(out)


# ---------------------------------------------------------------------------
# The finding inventory (R11, CLO-3).
# ---------------------------------------------------------------------------
class Inventory(NamedTuple):
    """The ticket's findings: what holds the close, what is listed, what is out."""

    ticket: str
    rows: tuple
    holding: tuple
    closed: tuple
    listed: tuple
    absent: tuple
    counts: dict

    def as_dict(self):
        return {"ticket": self.ticket,
                "counts": dict(self.counts),
                "holding": [one.finding_id for one in self.holding],
                "closed": [one.finding_id for one in self.closed],
                "listed": [one.finding_id for one in self.listed],
                "absent": [one.finding_id for one in self.absent],
                "rows": [one.as_dict() for one in self.rows]}

    def lines(self):
        """The ask's own lines: what holds, and what the lead closed with a reason."""
        out = []
        for one in self.holding:
            out.append("- %s (%s, open)" % (one.finding_id, one.source))
        for one in self.closed:
            out.append("- %s (%s, closed: %s)"
                       % (one.finding_id, one.source, one.close_reason))
        return out


def _request(value):
    """The close request's finding ids: a list of ids, or one id."""
    if value is None:
        return None
    if isinstance(value, str):
        value = [value]
    if not isinstance(value, (list, tuple, set, frozenset)):
        raise InvalidRefused(
            "findings", FINDING_REQUEST_INVALID,
            "the close request names finding ids as a list, not %s"
            % type(value).__name__)
    ids = []
    for one in value:
        if not isinstance(one, str) or not one.strip():
            raise InvalidRefused(
                "findings", FINDING_REQUEST_INVALID,
                "a finding id in the close request is a non-empty string, not %r"
                % (one,))
        ids.append(one)
    return ids


def inventory(conn, ticket, request=None, store=None):
    """Every finding of the ticket, split into what holds and what is listed."""
    ticket = _text("findings", "ticket", ticket, required=True).strip()
    ids = _request(request)
    store = store or closure_store.ClosureStore(conn)
    reading = store.findings(conn, ticket)
    if not reading.ok:
        raise InvalidRefused(
            "findings", FINDINGS_UNREADABLE,
            "the findings of %s cannot be read (%s): a failed read is not no "
            "findings" % (ticket, reading.code), counts=reading.counts)
    rows = tuple(reading.rows)
    # r35: a finding of any source but `council` does not hold while its owning
    # ticket is open here; when the owner is DONE (or there is none) it holds.
    holding = tuple(one for one in rows
                    if one.open and _holds(one.source)
                    and not _owned_elsewhere(conn, one, ticket))
    closed = tuple(one for one in rows if not one.open)
    named = set(ids or ())
    absent = tuple(one for one in holding if one.finding_id not in named)
    return Inventory(ticket=ticket, rows=rows, holding=holding, closed=closed,
                     listed=tuple(holding + closed), absent=absent,
                     counts=dict(reading.counts))


def refuse(conn, ticket, request=None, store=None):
    """The close's own gate: a holding finding the request omits refuses it.

    A request that names nothing omits every holding finding, so a close that
    passes an empty list is refused as readily as one that passes no list at
    all: the receipt of the findings is the close's, and this one is the
    store's.
    """
    found = inventory(conn, ticket, request, store=store)
    if found.absent:
        raise InvalidRefused(
            "close", FINDING_MISSING,
            "%s: open finding(s) of the runner or the governor are not in the "
            "close request: %s" % (ticket, [one.finding_id
                                            for one in found.absent]),
            counts=found.counts)
    return found


# ---------------------------------------------------------------------------
# The shipped check (CTL-1): one scene, its own store, no live call.
# ---------------------------------------------------------------------------
SCENE_NOW = "2026-12-24T10:00:00"
SCENE_TICKET = "PROJ-7"
SCENE_RULE = "every ticket shows its own acceptance text verbatim"
SCENE_COMMIT = "3" * 40
SCENE_TREE = "7" * 40
SCENE_SOURCE = "jira:comment:1001"


def _wrapped(adapter, body=None, refuse=None):
    """The scene's tracker: the real adapter, with one field or one failure."""

    class Wrapped:
        def __getattr__(self, name):
            return getattr(adapter, name)

        def read_ticket(self, key):
            if refuse is not None:
                raise ifc.InterfaceRefused(INTERFACE, "read_ticket",
                                           ifc.ADAPTER_UNKNOWN, refuse)
            view = adapter.read_ticket(key)
            if body is None:
                return view
            return ifc.TicketView(key=view.key, state=view.state,
                                  revision=view.revision, title=view.title,
                                  body=body, dependencies=view.dependencies,
                                  plan_locator=view.plan_locator,
                                  plan_digest=view.plan_digest)

    return Wrapped()


def run_scene(scene):
    """Build one real store from a scene and run the check the scene names."""
    import tempfile

    from pathlib import Path

    if not isinstance(scene, dict):
        raise InvalidRefused("scene", ifc.REQUEST_INVALID,
                             "a scene is an object, not %r"
                             % type(scene).__name__)
    case = scene.get("case")
    if case not in ("check", "changed", "unreadable", "finding", "finding-met"):
        raise InvalidRefused("scene", ifc.REQUEST_INVALID,
                             "%r is not a scene case" % (case,))
    directory = Path(tempfile.mkdtemp(prefix="bvh-s6-p07-scene-"))
    body = "## Acceptance\n- " + SCENE_RULE
    world = closure_record.scene_world(dict(scene.get("world") or {
        "description": body,
        "tickets": {SCENE_TICKET: {"state": "INTEGRATE"}},
        "receipts": [{"id": "R-1", "acceptance_item": SCENE_RULE}],
        "verdict": {"id": "V-1", "verdict": "PASS", "paths": ["pkg/a.py"],
                    "a_tree": "a" * 40, "b_tree": "b" * 40},
        "residual": []}), directory / "control.db")
    conn = world["conn"]
    store = world["store"]
    records = world["record"]
    try:
        ruling_id = world["ruling_id"]
        issued = records.issue(
            SCENE_TICKET, SCENE_COMMIT, SCENE_TREE, ruling_id, sprint="s2",
            residual=closure_record.scene_residual([]), at=SCENE_NOW)
        adapter = world["adapter"]
        if case == "changed":
            adapter = _wrapped(adapter, body=body + "\n- and one more item")
        if case == "unreadable":
            adapter = _wrapped(adapter, refuse="the description did not answer")
        if case in ("finding", "finding-met"):
            store.record_finding(conn, "F-1", SCENE_TICKET, "governor",
                                 "the suite is green", owner_ticket="PROJ-9")
        if case == "finding":
            found = refuse(conn, SCENE_TICKET, [], store=store)
            return {"case": case, "holding": [one.finding_id
                                             for one in found.holding]}
        if case == "finding-met":
            found = refuse(conn, SCENE_TICKET, ["F-1"], store=store)
            return {"case": case, "holding": [one.finding_id
                                             for one in found.holding]}
        start = check(conn, SCENE_TICKET, adapter, ruling_id=ruling_id,
                      records=records, store=store, landed=SCENE_COMMIT,
                      at=SCENE_NOW)
        return {"case": case, "state": start.state, "code": start.code,
                "why": start.why, "record": issued.record.record_hash}
    finally:
        conn.close()


def _scene_main(path):
    try:
        scene = json.loads(open(path, encoding="utf-8").read())
    except (OSError, ValueError) as exc:
        print(json.dumps({"ok": False, "code": "scene_unreadable",
                          "detail": "%s: %s" % (type(exc).__name__, exc)}))
        return 2
    try:
        body = run_scene(scene)
    except InvalidRefused as exc:
        print(json.dumps({"ok": False, "code": exc.code, "detail": exc.detail}))
        return 1
    except Exception as exc:                                # noqa: BLE001
        print(json.dumps({"ok": False, "code": "scene_refused",
                          "detail": type(exc).__name__}))
        return 2
    print(json.dumps(body, indent=2, sort_keys=True))
    return 1 if body.get("code") else 0


def main(argv=None):
    parser = argparse.ArgumentParser(
        description="Compare a closure record with the ticket as it is now.")
    parser.add_argument("--scene",
                        help="the shipped check's own scene")
    parser.add_argument("--db", help="a control.db to read the findings from")
    parser.add_argument("--ticket", help="the ticket whose findings are read")
    parser.add_argument("--findings", action="store_true",
                        help="run the finding gate (the close's own rule)")
    parser.add_argument("--request", action="append", default=[],
                        help="a finding the close request names (repeatable)")
    args = parser.parse_args(sys.argv[1:] if argv is None else list(argv))
    if args.scene:
        return _scene_main(args.scene)
    if not (args.db and args.ticket and args.findings):
        parser.error("name --scene, or --db, --ticket and --findings")
    import closure_store
    ledger = None
    try:
        ledger = closure_store.open_ledger(args.db)
        found = refuse(ledger.connection(), args.ticket, args.request,
                       store=closure_store.ClosureStore(ledger))
    except InvalidRefused as exc:
        print(json.dumps({"ok": False, "code": exc.code, "detail": exc.detail,
                          "counts": exc.counts}, indent=2, sort_keys=True))
        return 1
    except ifc.InterfaceRefused as exc:
        print(json.dumps({"ok": False, "code": exc.code, "detail": exc.detail}))
        return 2
    finally:
        if ledger is not None:
            ledger.close()
    print(json.dumps(dict(found.as_dict(), ok=True), indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    sys.exit(main())
