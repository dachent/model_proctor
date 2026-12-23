#!/usr/bin/env python3
"""resume — the resume pack and the one legal next action (LED-2, AUT-1).

The pack is read from the stores at the moment of the resume, and every part
says whether it was `read`, `unreadable` (with the code) or `not_given` — never
"none" (R3). Grants, holds and relay conflicts go through the register's own
checks, rows are never read beside it (R7); directives and holds carry their
full text and reason. The pack states the register revision the next request
has to carry. A row that cannot be read is named; the readable ones stay.

Time is injected (`at=`), and a grant past its expiry reads `expired` (R9).
"""
import hashlib
import json

import interfaces as ifc

INTERFACE = "Resume"
WORK_TICKET_STATES = ("CODING", "VERIFY", "REVIEW", "INTEGRATE")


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
    def __init__(self, entries, unreadable, register_revision=0, at=""):
        self.entries = tuple(entries)
        self.unreadable = tuple(unreadable)
        self.register_revision = int(register_revision)
        self.at = at
        self.text = _render(self.entries, self.unreadable,
                            self.register_revision)
        self.sha256 = hashlib.sha256(self.text.encode("utf-8")).hexdigest()

    def as_dict(self):
        return {"sha256": self.sha256, "at": self.at,
                "register_revision": self.register_revision,
                "entries": [one.as_dict() for one in self.entries],
                "unreadable": list(self.unreadable)}


def _render(entries, unreadable, register_revision):
    lines = ["REGISTER | revision=%d" % register_revision]
    lines.extend(one.line() for one in entries)
    for missing in unreadable:
        lines.append("UNREADABLE | %s | %s" % (missing["kind"], missing["why"]))
    return "\n".join(lines) + "\n"


def _utc(at=None):
    import grant_register
    return str(at) if at is not None else grant_register.utc_now()


def _revision(conn, entity_type, entity_id):
    row = conn.execute(
        "SELECT MAX(revision_after) FROM events WHERE entity_type=? AND "
        "entity_id=?", (entity_type, entity_id)).fetchone()
    return int(row[0]) if row is not None and row[0] is not None else 0


def _expired(expires_at, at):
    return bool(expires_at) and str(expires_at) <= str(at)


def _grant_entries(register, conn, at):
    """Grants by id, each read through the register (R7); expired stays shown.

    `register.grant(id)` verifies the row against its events and does not filter
    by expiry, so an expired grant is shown with its state (N6c), and a row whose
    event is gone is named instead of vanishing (N6a).
    """
    ids = [row[0] for row in conn.execute("SELECT id FROM grants ORDER BY id")]
    for row in conn.execute("SELECT entity_id FROM events WHERE "
                            "entity_type='grant' ORDER BY entity_id"):
        if row[0] not in ids:
            ids.append(row[0])
    entries, unreadable = [], []
    if not ids:
        return entries, unreadable
    for grant_id in ids:
        try:
            one = register.grant(grant_id)
        except Exception as exc:
            unreadable.append({"kind": "grants", "grant": grant_id,
                               "why": "%s: %s" % (
                                   getattr(exc, "code", None)
                                   or type(exc).__name__, exc)})
            continue
        entries.append(Entry(
            "grant", one.grant_id, f"{one.source_kind}:{one.source_id}",
            _revision(conn, "grant", one.grant_id),
            "expired" if _expired(one.expires_at, at) else one.state,
            f"scope={one.scope} expires={one.expires_at}"))
    return entries, unreadable


def _hold_entries(register, at):
    entries = []
    for one in register.holds():
        rendered = []
        for predicate in one.predicates:
            fields = []
            for name in getattr(predicate, "__dataclass_fields__", ()):
                if name in ("predicate", "kind"):
                    continue
                value = getattr(predicate, name, None)
                if value is not None:
                    fields.append("%s=%s" % (name, value))
            kind = (getattr(predicate, "predicate_type", None)
                    or getattr(predicate, "predicate", None)
                    or getattr(predicate, "kind", None) or "?")
            rendered.append("%s(%s)" % (kind, " ".join(fields)))
        entries.append(Entry("hold", one.hold_id, f"owner:{one.source_id}",
                             register.revision(None), one.state,
                             f"scope={one.scope} reason={one.reason!r} "
                             f"predicates={','.join(rendered) or 'none'}"))
    return entries


def _conflict_entries(register, conn):
    entries = []
    for one in register.conflicts(open_only=False):
        key = one.get("id") or one.get("conflict_id") or "?"
        entries.append(Entry("relay_conflict", key, "register",
                             _revision(conn, "relay_conflict", key),
                             one.get("state"),
                             " ".join("%s=%r" % (name, one.get(name))
                                      for name in sorted(one)
                                      if one.get(name) is not None)))
    return entries


def _directive_entries(conn):
    """Directives carry their full text (R7); the table is their only store."""
    out = []
    for row in conn.execute("SELECT id, ruling_id, ticket_key, text, "
                            "created_at FROM directives ORDER BY id"):
        out.append(Entry("directive", row["id"],
                         f"ruling:{row['ruling_id']}",
                         _revision(conn, "directive", row["id"]),
                         row["ticket_key"], "text=%r" % (row["text"],)))
    return out


def _commitment_entries(conn, register=None):
    """Each commitment shows register.revision(ticket) (D): the number a request
    naming that ticket must carry."""
    out = []
    for row in conn.execute("SELECT DISTINCT entity_id FROM events WHERE "
                            "entity_type='ticket' ORDER BY entity_id"):
        state = _last_state(conn, "ticket", row["entity_id"])
        if state is None or state == "DONE":
            continue
        number = (register.revision(row["entity_id"]) if register is not None
                  else _revision(conn, "ticket", row["entity_id"]))
        out.append(Entry("commitment", row["entity_id"], "ledger", number,
                         state))
    return out


def _ticket_revision(conn, ticket_key):
    return _revision(conn, "ticket", ticket_key)


def _last_state(conn, entity_type, entity_id):
    row = conn.execute(
        "SELECT state_to FROM events WHERE entity_type=? AND entity_id=? AND "
        "state_to IS NOT NULL ORDER BY seq DESC LIMIT 1",
        (entity_type, entity_id)).fetchone()
    return row[0] if row is not None else None


def _lease_entries(leases):
    out = []
    for one in leases.held():
        out.append(Entry("lease", one.lease_id, f"lease:{one.kind}", 0,
                         one.state,
                         f"scope={one.scope} ends={one.ends_at} "
                         f"revision=none"))
    return out


def _remote_write_entries(conn):
    out = []
    for row in conn.execute(
            "SELECT intent_id, key, kind, state, target FROM "
            "remote_write_intents WHERE state IN "
            "('INTENDED', 'WRITTEN', 'OUTCOME_UNKNOWN') ORDER BY created_at"):
        out.append(Entry("remote_write", row["key"], f"intent:{row['kind']}",
                         _revision(conn, "remote_write", row["intent_id"]),
                         row["state"], f"target={row['target']}"))
    return out


def _incident_entries(conn):
    import incidents_store
    out = []
    for row in incidents_store.open_incidents(conn):
        out.append(Entry("incident", row["id"], "incidents",
                         _revision(conn, "incident", row["id"]),
                         row["status"], f"lane={row['lane']} "
                                        f"target={row['target']}"))
    return out


def build(conn, *, register=None, leases=None, at=None, session_sid=None):
    """The pack, read again from the stores; unreadable parts are named (R3)."""
    at = _utc(at)
    entries, unreadable = [], []

    def collect(kind, reader, *args):
        try:
            got = reader(*args)
        except Exception as exc:
            unreadable.append({
                "kind": kind,
                "why": f"{getattr(exc, 'code', None) or type(exc).__name__}: "
                       f"{exc}"})
            return
        if isinstance(got, tuple):
            entries.extend(got[0])
            unreadable.extend(got[1])
        else:
            entries.extend(got)

    if register is None:
        unreadable.append({"kind": "register", "why": "not_given"})
    else:
        collect("grants", _grant_entries, register, conn, at)
        collect("holds", _hold_entries, register, at)
        collect("relay_conflicts", _conflict_entries, register, conn)
    collect("directives", _directive_entries, conn)
    collect("commitments", _commitment_entries, conn, register)
    if leases is None:
        unreadable.append({"kind": "leases", "why": "not_given"})
    else:
        collect("leases", _lease_entries, leases)
    collect("remote_writes", _remote_write_entries, conn)
    collect("incidents", _incident_entries, conn)
    revision = register.revision(None) if register is not None else 0
    if session_sid:
        known = conn.execute("SELECT 1 FROM sessions WHERE sid=?",
                             (session_sid,)).fetchone()
        if known is None:
            raise ResumeRefused("build", ifc.ARGUMENT_MISSING,
                                f"no session {session_sid!r} to issue a resume "
                                f"to")
    # the header is the standing revision; each commitment carries its own (D)
    pack = Pack(entries, unreadable, register_revision=revision, at=at)
    if session_sid:
        conn.execute("UPDATE sessions SET resume_issued_hash=?, "
                     "resume_issued_at=? WHERE sid=?",
                     (pack.sha256, at, session_sid))
    return pack
