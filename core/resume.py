#!/usr/bin/env python3
"""resume — the resume pack and the one legal next action (LED-2, AUT-1).

The pack is read from the stores at the moment of the resume: grants,
directives, commitments, holds, leases, open remote writes and unresolved
items, each with its source and revision, and one hash over the rendered text.
A row that cannot be read is named in the pack; it never disappears.

`plan_next` returns exactly one legal action, or a named reason why there is
none. During an owner hold the gated work waits and the lead-owned work goes on
(AUT-1), so `next` returns a lead-owned item and names the hold.
"""
import hashlib
import json

import interfaces as ifc
import ledger as ledger_module

INTERFACE = "Resume"
OPEN_INTENT_STATES = ("INTENDED", "WRITTEN", "OUTCOME_UNKNOWN")


class ResumeRefused(RuntimeError):
    def __init__(self, call, code, detail=None):
        if code not in ifc.CODES:
            raise ValueError(f"{code!r} is not a documented refusal code")
        self.call = str(call)
        self.code = code
        self.detail = detail
        super().__init__(f"{INTERFACE}.{call} refused: {code}"
                         + (f": {detail}" if detail else ""))


class Entry:
    """One line of the pack: what it is, where it came from, its revision."""

    __slots__ = ("kind", "id", "source", "revision", "state", "detail")

    def __init__(self, kind, id, source, revision, state=None, detail=None):
        self.kind = kind
        self.id = str(id)
        self.source = source
        self.revision = int(revision or 0)
        self.state = state
        self.detail = detail

    def as_dict(self):
        return {"kind": self.kind, "id": self.id, "source": self.source,
                "revision": self.revision, "state": self.state,
                "detail": self.detail}

    def line(self):
        parts = [self.kind, self.id, self.source, f"rev={self.revision}"]
        if self.state is not None:
            parts.append(f"state={self.state}")
        if self.detail:
            parts.append(str(self.detail))
        return " | ".join(parts)


class Pack:
    def __init__(self, entries, unreadable):
        self.entries = tuple(entries)
        self.unreadable = tuple(unreadable)
        self.text = _render(self.entries, self.unreadable)
        self.sha256 = hashlib.sha256(self.text.encode("utf-8")).hexdigest()

    def as_dict(self):
        return {"sha256": self.sha256, "entries": [one.as_dict()
                                                   for one in self.entries],
                "unreadable": list(self.unreadable)}


def _render(entries, unreadable):
    lines = [one.line() for one in entries]
    for missing in unreadable:
        lines.append("UNREADABLE | %s | %s" % (missing["kind"], missing["why"]))
    return "\n".join(lines) + ("\n" if lines else "")


def _revision(conn, entity_type, entity_id):
    row = conn.execute(
        "SELECT MAX(revision_after) FROM events WHERE entity_type=? AND "
        "entity_id=?", (entity_type, entity_id)).fetchone()
    return int(row[0]) if row is not None and row[0] is not None else 0


def _grants(conn):
    out = []
    rows = conn.execute("SELECT id, scope, state, expires_at, source_kind, "
                        "source_id FROM grants ORDER BY id").fetchall()
    for row in rows:
        out.append(Entry("grant", row["id"], f"{row['source_kind']}:"
                         f"{row['source_id']}", _revision(conn, "grant",
                                                          row["id"]),
                         row["state"], f"scope={row['scope']} "
                                       f"expires={row['expires_at']}"))
    return out


def _directives(conn):
    out = []
    for row in conn.execute("SELECT id, ruling_id, ticket_key, text, "
                            "created_at FROM directives ORDER BY id"):
        out.append(Entry("directive", row["id"],
                         f"ruling:{row['ruling_id']}",
                         _revision(conn, "directive", row["id"]),
                         row["ticket_key"],
                         "text_sha256=" + hashlib.sha256(
                             row["text"].encode("utf-8")).hexdigest()[:16]))
    return out


def _commitments(conn):
    """Tickets the ledger says are not done: the open commitments."""
    out = []
    rows = conn.execute("SELECT DISTINCT entity_id FROM events WHERE "
                        "entity_type='ticket' ORDER BY entity_id").fetchall()
    for row in rows:
        state = _last_state(conn, "ticket", row["entity_id"])
        if state is None or state == "DONE":
            continue
        out.append(Entry("commitment", row["entity_id"], "ledger",
                         _revision(conn, "ticket", row["entity_id"]), state))
    return out


def _last_state(conn, entity_type, entity_id):
    row = conn.execute(
        "SELECT state_to FROM events WHERE entity_type=? AND entity_id=? AND "
        "state_to IS NOT NULL ORDER BY seq DESC LIMIT 1",
        (entity_type, entity_id)).fetchone()
    return row[0] if row is not None else None


def _holds(register):
    out = []
    for one in register.holds():
        out.append(Entry("hold", one.hold_id, f"owner:{one.source_id}",
                         register.revision(None), one.state,
                         f"scope={one.scope} predicates="
                         f"{len(one.predicates)}"))
    return out


def _leases(leases):
    """Held leases. A lease carries no ledger event yet (P05's call site is
    held), so its revision is 0 and the entry says so rather than inventing one.
    """
    out = []
    for one in leases.held():
        out.append(Entry("lease", one.lease_id, f"lease:{one.kind}", 0,
                         one.state,
                         f"scope={one.scope} ends={one.ends_at} "
                         f"revision=none"))
    return out


def _remote_writes(conn):
    out = []
    marks = ",".join("?" * len(OPEN_INTENT_STATES))
    for row in conn.execute(
            "SELECT intent_id, key, kind, state, target FROM "
            "remote_write_intents WHERE state IN (%s) ORDER BY created_at"
            % marks, OPEN_INTENT_STATES):
        out.append(Entry("remote_write", row["key"], f"intent:{row['kind']}",
                         _revision(conn, "remote_write", row["intent_id"]),
                         row["state"], f"target={row['target']}"))
    return out


def _incidents(conn):
    out = []
    for row in conn.execute("SELECT id, lane, target, status, opened_at FROM "
                            "incidents WHERE status='open' ORDER BY id"):
        out.append(Entry("incident", row["id"], "incidents",
                         _revision(conn, "incident", row["id"]),
                         row["status"], f"lane={row['lane']} "
                                        f"target={row['target']}"))
    return out


def build(conn, *, register=None, leases=None, at=None):
    """The pack, read again from the stores; unreadable rows are named."""
    entries, unreadable = [], []

    def collect(kind, reader, *args):
        try:
            entries.extend(reader(*args))
        except Exception as exc:
            unreadable.append({"kind": kind,
                               "why": f"{type(exc).__name__}: {exc}"})

    collect("grants", _grants, conn)
    collect("directives", _directives, conn)
    collect("commitments", _commitments, conn)
    if register is not None:
        collect("holds", _holds, register)
    if leases is not None:
        collect("leases", _leases, leases)
    collect("remote_writes", _remote_writes, conn)
    collect("incidents", _incidents, conn)
    return Pack(entries, unreadable)


def lead_owned(item):
    """An item the hold does not gate: the lead's own work."""
    if not isinstance(item, dict):
        return False
    return item.get("owner") == "lead" or item.get("gated") is False


def plan_next(conn, *, holds=(), leases=(), items=(), at=None):
    """Exactly one legal action, or a named reason there is none (AUT-1)."""
    active = [one for one in holds
              if getattr(one, "state", None) in ("active", "held", "pending")]
    if active:
        lead = [one for one in items if lead_owned(one)]
        if lead:
            return {"action": dict(lead[0]), "reason": None, "gated": False,
                    "hold": active[0].hold_id}
        return {"action": None, "gated": True,
                "reason": "hold_active:no_lead_owned_item",
                "hold": active[0].hold_id}
    gated = [one for one in items if not lead_owned(one)]
    if gated:
        return {"action": dict(gated[0]), "reason": None, "gated": True,
                "hold": None}
    lead = [one for one in items if lead_owned(one)]
    if lead:
        return {"action": dict(lead[0]), "reason": None, "gated": False,
                "hold": None}
    return {"action": None, "reason": "no_ready_item", "gated": False,
            "hold": None}
