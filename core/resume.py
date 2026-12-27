#!/usr/bin/env python3
"""resume — the resume pack and the one legal next action (LED-2, AUT-1).

The pack is read from the stores at the moment of the resume, and every part
says whether it was `read`, `unreadable` (with the code) or `not_given` — never
"none" (R3). Grants, holds and relay conflicts go through the register's own
checks, rows are never read beside it (R7); directives and holds carry their
full text and reason. The pack states the register revision the next request
has to carry. A row that cannot be read is named; the readable ones stay.

Time is injected (`at=`), and a grant past its expiry reads `expired` (R9).

The restore (4.3 S2 R11) is the one state the pack cannot read as ordinary:
`backup.restore` leaves a marker in the store it produces, so the pack says the
store was restored and whether `anchor.accept_restored` has set that aside. While
it has not, a fingerprint of the pre-restore state can be missing, so an `active`
grant is shown as `OUTCOME_UNKNOWN` — the store cannot tell whether it was spent
— and a `next` hands out nothing (see `state_commands`).
"""
import hashlib
import json
import os
import sqlite3
from pathlib import Path

import interfaces as ifc

INTERFACE = "Resume"
WORK_TICKET_STATES = ("CODING", "VERIFY", "REVIEW", "INTEGRATE")
RESTORE_ENTITY = "restore_drill"
ACCEPTANCE_ENTITY = "anchor_acceptance"
SET_ASIDE_ENTITY = "set_aside"
#: A pack issuance is a ledger act of its own (R11: "before the restore" is a
#: question of sequence, never of two clocks).
RESUME_ENTITY = "resume"
#: `state_schema.GRANT_STATES`, the state a grant used after a restore is held in
GRANT_UNKNOWN = "OUTCOME_UNKNOWN"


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


#: `restore_state` finds the marker's event through the CAS index: the store's
#: own `events_cas` is the one index on `events` that names an entity, and a scan
#: of 50,000 events is paid on every grant and every send (r6, point 5).
RESTORE_EVENT_SQL = ("SELECT seq, at FROM events INDEXED BY events_cas "
                     "WHERE entity_type=? AND entity_id=? "
                     "AND revision_after IS NOT NULL")
#: The same read without an id: only asked when the drill table is empty, and
#: still on the index (a store cannot lose a restore by losing its row).
RESTORE_ANY_SQL = ("SELECT seq, at, entity_id FROM events INDEXED BY events_cas "
                   "WHERE entity_type=? AND revision_after IS NOT NULL "
                   "ORDER BY seq DESC LIMIT 1")
#: The drill row is the marker's own record and its table is tiny: the latest
#: restore is its last row, and the event is then read by its entity id.
LATEST_DRILL_SQL = "SELECT id FROM restore_drills ORDER BY rowid DESC LIMIT 1"


def restore_state(conn):
    """Was this store restored, and has that restore been accepted? (LED-1)

    `backup.restore` writes its own `restore_drills` row *and* a `restore` event
    into the copy it produces, so a restored store says of itself that it was
    restored. `anchor.accept_restored` is the only act that sets a restored,
    shorter history aside, and it records an `acceptance:` decision on
    `anchor_acceptance`; an act recorded before the latest restore does not
    cover it, because a later restore is a later history.

    `"none"` is a store that was never restored; a store whose marker cannot be
    read refuses instead (never "none"). The read is indexed (r6, point 5).
    """
    try:
        row = conn.execute(LATEST_DRILL_SQL).fetchone()
        if row is None:
            # a restore event without its row still says the store was restored
            # (r7, point 5): the marker is never "none" while such an event is
            # there, so a store cannot hide a restore by losing the row
            event = conn.execute(RESTORE_ANY_SQL,
                                 (RESTORE_ENTITY,)).fetchone()
            if event is None:
                return {"state": "none"}
            marker = {"state": "unaccepted", "drill": event["entity_id"],
                      "restored_at": event["at"] or "",
                      "restored_seq": int(event["seq"])}
        else:
            drill_id = row["id"]
            event = conn.execute(RESTORE_EVENT_SQL,
                                 (RESTORE_ENTITY, drill_id)).fetchone()
            if event is None:
                raise ResumeRefused(
                    "restore", ifc.SCHEMA_REFUSED,
                    f"the drill {drill_id!r} is recorded and its event is gone: "
                    f"the restore marker cannot be read")
            marker = {"state": "unaccepted", "drill": drill_id,
                      "restored_at": event["at"] or "",
                      "restored_seq": int(event["seq"])}
        act = conn.execute(
            "SELECT payload, seq, at FROM events WHERE entity_type=? AND "
            "kind='decision' AND id LIKE 'acceptance:%' AND seq > ? "
            "ORDER BY seq DESC LIMIT 1",
            (ACCEPTANCE_ENTITY, marker["restored_seq"])).fetchone()
    except ResumeRefused:
        raise
    except sqlite3.Error as exc:
        raise ResumeRefused(
            "restore", ifc.SCHEMA_REFUSED,
            f"the restore marker cannot be read: {type(exc).__name__}: {exc}"
        ) from None
    if act is None:
        return marker
    try:
        body = json.loads(act["payload"] or "{}")
    except ValueError:
        body = {}
    marker.update({"state": "accepted", "accepted_seq": int(act["seq"]),
                   "accepted_at": act["at"] or body.get("at") or "",
                   "accepted_by": body.get("actor") or ""})
    return marker


def unaccepted_restore(conn):
    """The drill id of a restore this store holds unaccepted, or None (LED-1).

    The one question a caller outside this module asks before it trusts anything
    the restored history says: a gate that lets a verb through does so because
    this answered None (r7, point 4). A marker that cannot be read refuses.
    """
    marker = restore_state(conn)
    if marker.get("state") != "unaccepted":
        return None
    return marker.get("drill")


def set_aside(conn):
    """What an act has settled, and the sequence of the act: {what: seq}.

    The acts are ledger events (`RemoteWriter.set_aside` writes one), so a
    settle outlives the process and a later reconcile need not read it again.
    Only an act **later than the latest restore** counts: a later restore is a
    later history, and an act spent on an older one vouches for nothing. The
    sequence is what lets a later finding override an earlier act (r7, c1).
    """
    marker = restore_state(conn)
    cut = int(marker.get("restored_seq") or 0)
    out = {}
    try:
        rows = conn.execute(
            "SELECT seq, payload FROM events WHERE entity_type=? AND seq > ? "
            "ORDER BY seq", (SET_ASIDE_ENTITY, cut)).fetchall()
    except sqlite3.Error as exc:
        raise ResumeRefused(
            "aside", ifc.SCHEMA_REFUSED,
            f"the set-aside acts cannot be read: {type(exc).__name__}: {exc}"
        ) from None
    for row in rows:
        try:
            what = (json.loads(row["payload"] or "{}").get("what") or "").strip()
        except ValueError:
            continue
        if what:
            out[what] = int(row["seq"])
    return out


def since_restore(conn, after_seq):
    """What every reconcile after `after_seq` read and found (4.3 S2 R11).

    Findings add up: a second reconcile that asks about no ticket cannot make an
    object another one found disappear, nor hide a listing that failed. `read`
    is the tickets whose listing was obtained (an empty one counts, per
    `remote_writes.LISTING_UNREAD`), and `found` is the findings themselves —
    a key somebody still has to settle, or a listing that was not read. What the
    store holds a row for is filtered by the caller, because only it can answer
    that.
    """
    read, found, reconciles = [], [], 0
    try:
        rows = conn.execute(
            "SELECT seq, payload FROM events WHERE entity_type='spool_request' "
            "AND json_extract(payload, '$.verb')='reconcile' AND seq > ? "
            "ORDER BY seq", (int(after_seq),)).fetchall()
    except sqlite3.Error as exc:
        raise ResumeRefused(
            "unaccounted", ifc.SCHEMA_REFUSED,
            f"the reconciles cannot be read: {type(exc).__name__}: {exc}"
        ) from None
    for row in rows:
        reconciles += 1
        try:
            answer = (json.loads(row["payload"] or "{}").get("answer") or {})
        except ValueError:
            continue
        for one in answer.get("read") or ():
            if str(one) not in read:
                read.append(str(one))
        for one in answer.get("found") or ():
            if not isinstance(one, dict):
                continue
            seen = (one.get("key"), one.get("why"), one.get("ticket"))
            known = [(Two.get("key"), Two.get("why"), Two.get("ticket"))
                     for Two in found]
            entry = dict(one, seq=int(row["seq"]))
            if seen not in known:
                found.append(entry)
            else:
                at = known.index(seen)
                found[at] = dict(entry,
                                 seq=max(int(found[at].get("seq") or 0),
                                         int(row["seq"])))
    return {"reconciles": reconciles, "read": read, "found": found}


def _restore_entries(marker):
    if not marker or marker.get("state") in (None, "none"):
        return []
    if marker.get("state") == "accepted":
        detail = "at=%s accepted_by=%s accepted_at=%s" % (
            marker.get("restored_at"), marker.get("accepted_by"),
            marker.get("accepted_at"))
    else:
        detail = ("at=%s no acceptance after it: no work is handed out"
                  % marker.get("restored_at"))
    return [Entry("restore", marker.get("drill") or "restore", "backup", 0,
                  marker.get("state"), detail)]


def _later_request_entries(conn, spool_root):
    """Answer files whose request row the store no longer holds (a restore).

    The spool is not in the restore, so a request answered between the backup and
    the restore has an answer file and no row. The file is the only record of it:
    it is named here, and `state_commands` does not apply it a second time.
    """
    root = Path(spool_root)
    try:
        with os.scandir(root) as scan:
            folders = sorted(scan, key=lambda one: one.name)
    except FileNotFoundError:
        return []
    except OSError as exc:
        raise ResumeRefused(
            "build", ifc.SPOOL_UNREADABLE,
            f"the spool cannot be listed: {type(exc).__name__}: {exc}"
        ) from None
    out = []
    for folder in folders:
        if not folder.is_dir(follow_symlinks=False):
            continue
        try:
            names = sorted(os.listdir(folder.path))
        except OSError as exc:
            raise ResumeRefused(
                "build", ifc.SPOOL_UNREADABLE,
                f"the spool folder {folder.name!r} cannot be listed: {exc}"
            ) from None
        for name in names:
            if not (name.startswith("ans-") and name.endswith(".json")):
                continue
            request_id = name[len("ans-"):-len(".json")]
            row = conn.execute(
                "SELECT 1 FROM spool_requests WHERE sid=? AND request_id=?",
                (folder.name, request_id)).fetchone()
            if row is None:
                out.append(Entry(
                    "later_request", "%s/%s" % (folder.name, request_id),
                    "spool", 0, "answered",
                    "the store holds no row for it: answered after the backup"))
    return out


def _grant_entries(register, conn, at, held=None):
    """Grants by id, each read through the register (R7); expired stays shown.

    `register.grant(id)` verifies the row against its events and does not filter
    by expiry, so an expired grant is shown with its state (N6c), and a row whose
    event is gone is named instead of vanishing (N6a).

    `held` is the reason a live grant cannot be trusted (a restore, an
    unaccounted remote object): it is then shown as `OUTCOME_UNKNOWN`, never as
    `active`, because the store cannot tell whether it was already spent.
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
        state = "expired" if _expired(one.expires_at, at) else one.state
        detail = f"scope={one.scope} expires={one.expires_at}"
        if held and state == "active":
            state = GRANT_UNKNOWN
            detail += "; the store cannot tell whether it was spent: " + held
        entries.append(Entry(
            "grant", one.grant_id, f"{one.source_kind}:{one.source_id}",
            _revision(conn, "grant", one.grant_id), state, detail))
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


def build(conn, *, register=None, leases=None, at=None, session_sid=None,
          spool_root=None, ledger=None):
    """The pack, read again from the stores; unreadable parts are named (R3).

    `ledger` is the store the pack is issued into: given it, the issuance is a
    ledger act (`resume:<sid>`), which is how a text older than a restore is told
    apart by sequence and not by two clocks.
    """
    at = _utc(at)
    entries, unreadable = [], []
    try:
        marker = restore_state(conn)
    except ResumeRefused as exc:
        marker = {"state": "unreadable"}
        unreadable.append({"kind": "restore",
                           "why": f"{exc.code}: {exc.detail or ''}"})
    entries.extend(_restore_entries(marker))
    # what makes a live grant untrustworthy: the acceptance holds them in the
    # register itself; before it, nothing is held and the pack must say so
    held = None
    if marker.get("state") == "unaccepted":
        held = "a restore has not been accepted yet"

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
        collect("grants", _grant_entries, register, conn, at, held)
        collect("holds", _hold_entries, register, at)
        collect("relay_conflicts", _conflict_entries, register, conn)
    collect("directives", _directive_entries, conn)
    collect("commitments", _commitment_entries, conn, register)
    if spool_root is not None:
        collect("spool", _later_request_entries, conn, spool_root)
    elif marker.get("state") not in (None, "none"):
        unreadable.append({"kind": "spool", "why": "not_given"})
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
        if ledger is None:
            # an issuance is a ledger act; without the store the note that orders
            # it against a restore cannot exist, so the text is not issued
            raise ResumeRefused(
                "build", ifc.ARGUMENT_MISSING,
                "a resume text is issued into the ledger (`ledger=`): without it "
                "the issuance has no note to order against a restore")
    # the header is the standing revision; each commitment carries its own (D)
    pack = Pack(entries, unreadable, register_revision=revision, at=at)
    if session_sid:
        conn.execute("UPDATE sessions SET resume_issued_hash=?, "
                     "resume_issued_at=? WHERE sid=?",
                     (pack.sha256, at, session_sid))
        if ledger is not None:
            # the issuance is a ledger act, so "issued before the restore" is a
            # question of sequence, never of two clocks (R11, h1). It is a
            # `note` on the session: the pack states a fact, it moves no state.
            with ledger.unit(conn):
                previous = ledger.current_revision(conn, "session",
                                                   str(session_sid))
                ledger.append(conn, ifc.Event(
                    event_id="resume:%s:%d" % (session_sid, previous + 1),
                    kind="note", entity_type="session",
                    entity_id=str(session_sid), at=at,
                    payload={"action": "resume", "sha256": pack.sha256}),
                    previous)
    return pack
