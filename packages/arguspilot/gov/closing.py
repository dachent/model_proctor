#!/usr/bin/env python3
"""closing — per landed ticket, one step per tick toward Done (CLO-1).

Nothing shipped closed a ticket: `ClosureRecord.issue`, `DoneGate.ask` and
`DoneGate.close` had no caller. This module is that caller, one step per tick
for every ticket whose branch `item_receipts.landed()` says has landed, so a
kill between any two steps loses nothing.

  1. `receipts_waiting` — J-a's `gov/item_receipts.py`: `items_for` names the
     items without a passed receipt; `issue` writes them this tick.
  2. `ambiguous` / `unreadable` — `owner_rule.for_ticket` read the register:
     two definitional rulings fit this ticket, or the register cannot be read.
  3. `verdict_waiting` — the ticket's sprint has no usable A/B verdict and no
     waiver (`sprint_ab.store`, written outside the tick).
  4. `record_issued` — `ClosureRecord.issue`; the owner's rule is passed when
     one fits, `owner_rule.NONE` (the reader's proof that none does) otherwise.
  5. `asked` — `DoneGate.ask` once; `dispatch.ask_done`'s read-back is what
     allows it, never a second question.
  6. `done` — the owner's line's grant (`gov/owner_channel.py`, staged before
     this module), `DoneGate.close`, the ledger's ticket state read back DONE.

The owner's acceptance for an ordinary ticket is the `DONE` line itself: it
names the record's hash, and the record carries the acceptance text's hash; the
ask page prints the acceptance text in full. A definitional ruling that appears
after the ask makes the record stale (`done_ask`'s own `is_current`).

Stdlib only, Python 3.10.
"""
import sys
from pathlib import Path

_HERE = Path(__file__).resolve().parent
_REPO = Path(__file__).resolve().parents[2]
for _path in (str(_REPO / "core"), str(_HERE), str(_HERE.parent)):
    if str(_path) not in sys.path:
        sys.path.insert(0, str(_path))

import clock  # noqa: E402
import interfaces as ifc  # noqa: E402
import closure_record  # noqa: E402
import closure_verdict  # noqa: E402
import done_ask  # noqa: E402
import item_receipts  # noqa: E402
import owner_rule  # noqa: E402

INTERFACE = "Closing"
EVENT = "closing"
STATES = ("receipts_waiting", "ambiguous", "unreadable", "verdict_waiting",
          "record_refused", "record_issued", "asked", "done", "named")


class ClosingRefused(RuntimeError):
    """One named refusal of one ticket's step; the tick records its code."""

    def __init__(self, call, code, detail=None):
        self.call = str(call)
        self.code = code
        self.detail = detail
        super().__init__("%s.%s refused: %s%s" % (INTERFACE, self.call, code,
                                                  ": " + detail if detail else ""))


def _target(governor, ticket):
    for document in getattr(governor, "targets", ()) or ():
        if isinstance(document, dict) and \
                str(document.get("tracker_ticket")) == str(ticket):
            return document
    return None


def _tickets(governor):
    """The tickets with a branch; `item_receipts.landed` decides landed."""
    conn = governor.store().connection()
    try:
        rows = conn.execute("SELECT key FROM tickets WHERE branch IS NOT NULL "
                            "ORDER BY key").fetchall()
    except Exception:                          # noqa: BLE001 - no table, none
        return []
    return [str(row["key"]) for row in rows]


def _items(governor, ticket):
    body = governor.tracker.read_ticket(ticket).body
    parsed = closure_record.parse_acceptance(body)
    if not parsed.get("ok"):
        raise ClosingRefused("items",
                             parsed.get("code") or "acceptance_text_missing",
                             parsed.get("detail"))
    return list(parsed.get("items") or ()), body


def _rule_words(governor, ruling_id):
    """The owner's words, through the closure's own reader."""
    import definitional
    return definitional.Definitional(governor.register()).acceptance_text(
        ruling_id)


def _sprint(governor, ticket):
    target = _target(governor, ticket)
    lane = (target or {}).get("lane")
    if not lane:
        return ""
    conn = governor.store().connection()
    try:
        row = conn.execute("SELECT sprint FROM sessions WHERE lane=? AND sprint "
                           "IS NOT NULL ORDER BY rowid DESC LIMIT 1",
                           (str(lane),)).fetchone()
    except Exception:                          # noqa: BLE001 - no session, no sprint
        return ""
    return str(row["sprint"] or "") if row is not None else ""


def _gate(governor):
    owner = _owner_account(governor)
    return done_ask.DoneGate(
        governor.store(), governor.tracker, governor.register(),
        writer=governor.writer(), owner_account=owner,
        records=closure_record.ClosureRecord(governor.store(), governor.tracker,
                                             governor.register()))


def _owner_account(governor):
    try:
        import owner_channel
        tracker_owner, _code, _kind, _host = owner_channel.accounts(governor)
        return tracker_owner or None
    except Exception:                          # noqa: BLE001 - no name, no owner
        return None


def _grant(governor, ticket, record_hash):
    try:
        return governor.register().require_grant(
            done_ask.grant_scope(ticket, record_hash))
    except Exception:                          # noqa: BLE001 - no grant
        return None


def _state(governor, ticket, landed, at):
    """One ticket's next step, in order; the first unfinished state is the answer."""
    items, body = _items(governor, ticket)
    ruling = owner_rule.for_ticket(governor, ticket, items)
    if ruling.get("state") == "unreadable":
        return {"ticket": ticket, "state": "unreadable",
                "code": ruling.get("code"),
                "missing": [ruling.get("detail")],
                "owed_by": "the register"}
    if ruling.get("state") == "ambiguous":
        return {"ticket": ticket, "state": "ambiguous", "code": "ambiguous",
                "missing": [ruling.get("detail")], "owed_by": "the owner",
                "ids": list(ruling.get("ids") or ())}
    if ruling.get("state") == "found":
        ruling_id = ruling["ruling_id"]
        words = _rule_words(governor, ruling_id)
    else:
        ruling_id = owner_rule.NONE
        words = ""
    try:
        answer, why = item_receipts.items_for(governor, ticket, rule=words)
    except Exception as exc:                   # noqa: BLE001 - named, not a guess
        return {"ticket": ticket, "state": "named",
                "code": getattr(exc, "code", None) or type(exc).__name__,
                "missing": [str(exc)[:300]], "owed_by": "the item receipts"}
    missing = [one for one in (answer or {}).get("items", ())
               if one.get("problem") or not one.get("receipt")]
    if why or missing:
        try:
            issued, why2 = item_receipts.issue(governor, ticket, at=at,
                                               rule=words)
        except Exception as exc:               # noqa: BLE001 - named, not a stop
            return {"ticket": ticket, "state": "receipts_waiting",
                    "code": getattr(exc, "code", None) or type(exc).__name__,
                    "missing": [str(exc)[:300]],
                    "owed_by": "the item receipts"}
        return {"ticket": ticket, "state": "receipts_waiting",
                "missing": [one.get("item") for one in missing] or [why],
                "owed_by": "the lane's item receipts",
                "issued": (issued or {}).get("issued")}
    sprint = _sprint(governor, ticket)
    if not sprint:
        return {"ticket": ticket, "state": "verdict_waiting",
                "missing": ["the ticket's sprint"], "owed_by": "the sprint"}
    try:
        verdict = closure_verdict.assess_sprint(governor.store().connection(),
                                                sprint)
    except closure_verdict.VerdictRefused as exc:
        return {"ticket": ticket, "state": "verdict_waiting",
                "missing": ["a usable A/B verdict"], "owed_by": "sprint_ab.store",
                "code": exc.code, "detail": str(exc.detail or "")[:300]}
    if not verdict.usable:
        return {"ticket": ticket, "state": "verdict_waiting",
                "missing": ["a usable A/B verdict"], "owed_by": "sprint_ab.store",
                "detail": "the verdict does not close"}
    records = closure_record.ClosureRecord(governor.store(), governor.tracker,
                                           governor.register())
    try:
        issued = records.issue(ticket, str(landed.get("head") or ""),
                               str(landed.get("tree") or ""), ruling_id,
                               sprint=sprint,
                               residual=done_ask.residual_source(),
                               at=clock.now(at))
    except closure_record.RecordRefused as exc:
        return {"ticket": ticket, "state": "record_refused", "code": exc.code,
                "missing": [getattr(exc, "detail", "") or exc.code],
                "owed_by": "the record's own inputs"}
    record = _gate(governor).record(ticket) or issued.record
    grant = _grant(governor, ticket, record.record_hash)
    if grant is not None:
        try:
            _gate(governor).close(
                [ticket], str(getattr(grant, "source_id", "") or ""),
                ruling_id=ruling_id,
                residual_options={"landed_commit": record.landed_commit})
        except done_ask.DoneRefused as exc:
            return {"ticket": ticket, "state": "record_refused", "code": exc.code,
                    "missing": [str(exc.detail or "")[:300]],
                    "owed_by": "the close's own facts"}
        state = governor.store().current_state(governor.store().connection(),
                                               "ticket", ticket)
        return {"ticket": ticket, "state": "done" if state == "DONE" else "asked",
                "record": record.record_hash, "grant": grant.grant_id,
                "status": state,
                "missing": [] if state == "DONE" else ["the Done transition"]}
    asked = _gate(governor).ask(
        [ticket], ruling_id=ruling_id,
        residual_options={"landed_commit": record.landed_commit})
    return {"ticket": ticket, "state": "asked", "record": record.record_hash,
            "ask": getattr(asked, "state", None),
            "missing": ["the owner's DONE line"], "owed_by": "the owner"}


def stage(governor, report=None, at=None):
    """The tick's one call: one step per landed ticket, each a named state."""
    at = at or governor.now()
    rows = []
    for ticket in _tickets(governor):
        landed, why = item_receipts.landed(governor, ticket, at=at)
        if why is not None:
            continue                       # not landed: not in the set
        body = _state(governor, ticket, landed, at)
        rows.append(body)
        _record_state(governor, body, at)
    overall = "ok"
    for name in ("named", "unreadable", "ambiguous", "receipts_waiting",
                 "verdict_waiting", "record_refused"):
        if any(one.get("state") == name for one in rows):
            overall = name
            break
    else:
        if rows and all(one.get("state") == "done" for one in rows):
            overall = "done"
        elif rows:
            overall = "asked"
    if report is not None:
        report.closing = {"state": overall, "tickets": rows, "at": at}
    return {"state": overall, "tickets": rows, "at": at}


def _record_state(governor, body, at):
    """One `closing` event per ticket per change; the newest is the status row."""
    conn = governor.store().connection()
    entity = str(body.get("ticket"))
    row = conn.execute("SELECT payload FROM events WHERE entity_type=? AND "
                       "entity_id=? ORDER BY seq DESC LIMIT 1",
                       (EVENT, entity)).fetchone()
    if row is not None:
        try:
            last = __import__("json").loads(row["payload"] or "{}")
        except ValueError:
            last = {}
        if isinstance(last, dict) and all(last.get(key) == body.get(key)
                                          for key in ("state", "code", "missing")):
            return None
    store = governor.store()
    revision = store.current_revision(conn, EVENT, entity)
    store.append(conn, ifc.Event(
        event_id="%s:%s:%s" % (EVENT, entity, revision + 1), kind="decision",
        entity_type=EVENT, entity_id=entity, at=at,
        payload=dict(body, at=at)), revision)
    return body
