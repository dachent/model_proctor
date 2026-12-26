#!/usr/bin/env python3
"""closing — per landed ticket, one step per tick toward Done (CLO-1).

Nothing shipped closed a ticket: `ClosureRecord.issue`, `DoneGate.ask` and
`DoneGate.close` had no caller. This module is that caller, and it takes **one
step per tick** for every ticket whose PR has landed, so a kill between any two
steps loses nothing: the next tick reads the ledger and goes on, and every step
is idempotent by its own key (the record's hash, the ask's key, the grant).

The steps, in order, each a named state on the tick's report:

  1. `receipts_absent` / `receipts_waiting` — the per-item receipts J-a's
     `gov/item_receipts.py` writes. Until `origin/step/CHECKS` carries it the
     import is absent and the state says so (owed by J-a, step CHECKS); when it
     is there, `items_for` names the items without a passed receipt.
  2. `rule_waiting` — the owner's acceptance ruling for **this** ticket from the
     register (the words of an owner-authored definitional ruling that are one
     of the ticket's items). None: the ticket waits for the owner.
  3. `verdict_waiting` — the ticket's sprint has no usable A/B verdict and no
     waiver. The tick never makes one (`sprint_ab.store` writes it).
  4. `record_issued` — `ClosureRecord.issue` with the store's residual source.
  5. `asked` — `DoneGate.ask` once, and `dispatch.ask_done`'s read-back: the
     page carries the items, their proofs and receipts, and the one line
     `DONE <ticket> <record hash>`.
  6. `done` — the owner's line becomes a grant (`gov/owner_channel.py`, staged
     before this module), `DoneGate.close` spends it through the write gate, and
     the ledger's ticket state is read back as DONE.

A changed acceptance text, a moved commit or a new open finding after the ask
is `done_ask`'s own withdrawal (the close refuses `RECORD_STALE`); this module
does not keep a second copy of that rule. Every read is through the module that
owns it; this file writes no receipt, no ruling and no verdict.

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
import grant_register  # noqa: E402

INTERFACE = "Closing"
EVENT = "closing"
STATES = ("receipts_absent", "receipts_waiting", "rule_waiting",
          "verdict_waiting", "record_refused", "record_issued", "asked",
          "done", "named")


class ClosingRefused(RuntimeError):
    """One named refusal of one ticket's step; the tick records its code."""

    def __init__(self, call, code, detail=None):
        self.call = str(call)
        self.code = code
        self.detail = detail
        super().__init__("%s.%s refused: %s%s" % (INTERFACE, self.call, code,
                                                  ": " + detail if detail else ""))


def _receipts():
    """J-a's stage, lazily: absent is a state, never a stop (step CHECKS)."""
    try:
        import item_receipts
        return item_receipts
    except Exception:                          # noqa: BLE001 - absent, named
        return None


def _target(governor, ticket):
    """The config target whose ticket this is, or None."""
    for document in getattr(governor, "targets", ()) or ():
        if isinstance(document, dict) and \
                str(document.get("tracker_ticket")) == str(ticket):
            return document
    return None


def _landed(governor):
    """The tickets whose PR the code host states as merged, read once.

    The ticket's branch is `_bind_run`'s (the shipped binding); the PR is the
    code host's own listing for the target's base, and its state is the
    platform's answer. A PR that is not merged is not in the set.
    """
    conn = governor.store().connection()
    rows = conn.execute("SELECT key, branch FROM tickets WHERE branch IS NOT NULL "
                        "ORDER BY key").fetchall()
    branches = {str(row["key"]): str(row["branch"]) for row in rows}
    if not branches:
        return []
    out, seen = [], set()
    for document in getattr(governor, "targets", ()) or ():
        if not isinstance(document, dict):
            continue
        base_ref = str(document.get("base_ref") or "")
        if not base_ref:
            continue
        try:
            views = list(governor.code_host.list_prs(base_ref) or ())
        except Exception as exc:                   # noqa: BLE001 - named later
            out.append({"ticket": None, "state": "named",
                        "code": getattr(exc, "code", None) or ifc.ADAPTER_UNKNOWN,
                        "detail": "the base %r cannot be read: %s"
                                  % (base_ref, str(exc)[:160])})
            continue
        for view in views:
            branch = str(getattr(view, "head_ref", "") or "")
            ticket = next((key for key, name in branches.items()
                           if name == branch and key not in seen), None)
            if ticket is None:
                continue
            try:
                state = governor.code_host.pr_state(int(view.number))
            except Exception:                      # noqa: BLE001 - not merged
                continue
            if str(getattr(state, "state", "") or "").lower() != "merged":
                continue
            seen.add(ticket)
            out.append({"ticket": ticket, "branch": branch,
                        "number": int(view.number),
                        "merge_sha": getattr(state, "merge_sha", None)})
    return out


def _sprint(governor, ticket):
    """The ticket's sprint: the newest session of the target's lane, else ''."""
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


def _items(governor, ticket):
    """The ticket's acceptance items as the closure reads them."""
    body = governor.tracker.read_ticket(ticket).body
    parsed = closure_record.parse_acceptance(body)
    if not parsed.get("ok"):
        raise ClosingRefused("items", parsed.get("code") or "acceptance_text_missing",
                             parsed.get("detail"))
    return list(parsed.get("items") or ()), body


def _owner_ruling(governor, ticket, items):
    """The owner's own definitional ruling whose words are one of the items.

    The closure's `verbatim_rule` reads `definitional.acceptance_text` — the
    `definitional_rulings` table's `owner_verbatim`, not the register's plain
    `rulings` rows — so this reads the same table and the same reader.
    """
    conn = governor.store().connection()
    try:
        rows = conn.execute("SELECT id, owner_verbatim FROM definitional_rulings "
                            "ORDER BY rowid DESC").fetchall()
    except Exception as exc:                   # noqa: BLE001 - unreadable register
        raise ClosingRefused("rule", ifc.SCHEMA_REFUSED,
                             "the definitional rulings cannot be read: %s"
                             % (str(exc)[:160],)) from None
    words = [str(one) for one in items]
    import definitional
    reader = definitional.Definitional(governor.register())
    for row in rows:
        if str(row["owner_verbatim"] or "") not in words:
            continue
        try:
            reader.acceptance_text(str(row["id"]))
        except Exception:                      # noqa: BLE001 - not this reader's
            continue
        return str(row["id"])
    return None


def _landed_tree(governor, ticket, landed):
    """The landed tree for the ticket's base, as `at_receipts` recorded it."""
    target = _target(governor, ticket) or {}
    base_ref = str(target.get("base_ref") or "")
    repo = str(target.get("repo") or "")
    import at_receipts
    answer = at_receipts.landed(governor.store().connection(), repo, base_ref)
    if not answer or not str(answer.get("tree") or ""):
        raise ClosingRefused("tree", "landed_tree_missing",
                             "the base's landed tree is not recorded for %r/%r"
                             % (repo, base_ref))
    return str(answer.get("tree")), str(answer.get("head") or "")


def _record(governor, ticket, landed, ruling_id, sprint):
    """The ticket's closure record, or the named refusal that stops there."""
    tree, head = _landed_tree(governor, ticket, landed)
    commit = str(landed.get("merge_sha") or head or "")
    records = closure_record.ClosureRecord(governor.store(), governor.tracker,
                                           governor.register())
    residual = done_ask.residual_source()
    return records.issue(ticket, commit, tree, ruling_id, sprint=sprint,
                         residual=residual, at=clock.now(None))


def _gate(governor):
    """The Done gate on the governor's own stores and writer."""
    owner = _owner_account(governor)
    return done_ask.DoneGate(
        governor.store(), governor.tracker, governor.register(),
        writer=governor.writer(), owner_account=owner,
        records=closure_record.ClosureRecord(governor.store(), governor.tracker,
                                             governor.register()))


def _owner_account(governor):
    """The project's tracker owner, as `owner_channel` reads it."""
    try:
        import owner_channel
        tracker_owner, _code, _kind, _host = owner_channel.accounts(governor)
        return tracker_owner or None
    except Exception:                          # noqa: BLE001 - no name, no owner
        return None


def _grant(governor, ticket, record_hash):
    """The owner's grant for this record, if one was recorded, else None."""
    register = governor.register()
    scope = done_ask.grant_scope(ticket, record_hash)
    try:
        return register.require_grant(scope)
    except ifc.InterfaceRefused:
        return None
    except Exception:                          # noqa: BLE001 - no grant
        return None


def _close(governor, ticket, record, ruling_id):
    """Spend the owner's grant: one close, the write gate, the status read back."""
    grant = _grant(governor, ticket, record.record_hash)
    if grant is None:
        return None
    source = getattr(grant, "source_id", None) or ""
    if not str(source).strip():
        raise ClosingRefused("close", ifc.ARGUMENT_MISSING,
                             "the owner's grant names no source comment")
    return _gate(governor).close([ticket], source, ruling_id=ruling_id,
                                 merged_pr=None)


def _ask(governor, ticket, record, ruling_id):
    """The Done ask once; the record and the read-back make it safe to repeat."""
    gate = _gate(governor)
    return gate.ask([ticket], ruling_id=ruling_id,
                    residual_options={"landed_commit": record.landed_commit})


def _state(governor, ticket, landed, at):
    """One ticket's next step, in order; the first unfinished state is the answer."""
    receipts = _receipts()
    if receipts is None:
        return {"ticket": ticket, "state": "receipts_absent",
                "missing": ["the per-item receipts"], "owed_by": "J-a (step CHECKS)",
                "detail": "gov/item_receipts.py is not on this branch: the "
                          "per-item receipts cannot be read or written yet"}
    try:
        items, _body = _items(governor, ticket)
    except ClosingRefused as exc:
        return {"ticket": ticket, "state": "named", "code": exc.code,
                "missing": [exc.detail], "owed_by": "the ticket's acceptance text"}
    answer, why = receipts.items_for(governor, ticket)
    missing = [one for one in (answer or {}).get("items", ())
               if one.get("problem") or not one.get("receipt")]
    if why or missing:
        return {"ticket": ticket, "state": "receipts_waiting",
                "missing": [one.get("item") for one in missing] or [why],
                "owed_by": "the lane's item receipts"}
    ruling_id = _owner_ruling(governor, ticket, items)
    if ruling_id is None:
        return {"ticket": ticket, "state": "rule_waiting",
                "missing": ["the owner's acceptance ruling"],
                "owed_by": "the owner (a RULE line, see E2E-B-q.md)"}
    sprint = _sprint(governor, ticket)
    if not sprint:
        return {"ticket": ticket, "state": "verdict_waiting",
                "missing": ["the ticket's sprint"], "owed_by": "the sprint"}
    try:
        answer = closure_verdict.assess_sprint(governor.store().connection(),
                                              sprint)
    except closure_verdict.VerdictRefused as exc:
        return {"ticket": ticket, "state": "verdict_waiting",
                "missing": ["a usable A/B verdict"], "owed_by": "sprint_ab.store",
                "code": exc.code, "detail": str(exc.detail or "")[:300]}
    if not answer.usable:
        return {"ticket": ticket, "state": "verdict_waiting",
                "missing": ["a usable A/B verdict"], "owed_by": "sprint_ab.store",
                "detail": "the verdict does not close"}
    try:
        record = _record(governor, ticket, landed, ruling_id, sprint)
    except closure_record.RecordRefused as exc:
        return {"ticket": ticket, "state": "record_refused", "code": exc.code,
                "missing": [getattr(exc, "detail", "") or exc.code],
                "owed_by": "the record's own inputs"}
    current = _gate(governor).record(ticket)
    record = current or record.record
    grant = _grant(governor, ticket, record.record_hash)
    if grant is not None:
        closed = _close(governor, ticket, record, ruling_id)
        state = governor.store().current_state(
            governor.store().connection(), "ticket", ticket)
        return {"ticket": ticket, "state": "done" if state == "DONE" else "asked",
                "record": record.record_hash, "grant": grant.grant_id,
                "status": state,
                "missing": [] if state == "DONE" else ["the Done transition"]}
    asked = _ask(governor, ticket, record, ruling_id)
    return {"ticket": ticket, "state": "asked", "record": record.record_hash,
            "ask": getattr(asked, "state", None),
            "missing": ["the owner's DONE line"],
            "owed_by": "the owner"}


def stage(governor, report=None, at=None):
    """The tick's one call: one step per landed ticket, each a named state."""
    at = at or governor.now()
    rows = []
    for landed in _landed(governor):
        if landed.get("state") == "named":
            rows.append(landed)
            continue
        body = _state(governor, landed["ticket"], landed, at)
        rows.append(body)
        _record_state(governor, body, at)
    states = {one.get("state") for one in rows}
    if "named" in states:
        overall = "named"
    elif "receipts_absent" in states:
        overall = "receipts_absent"
    elif "receipts_waiting" in states:
        overall = "receipts_waiting"
    elif "rule_waiting" in states:
        overall = "rule_waiting"
    elif "verdict_waiting" in states:
        overall = "verdict_waiting"
    elif "record_refused" in states:
        overall = "record_refused"
    elif "done" in states and len(states) == 1:
        overall = "done"
    else:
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
