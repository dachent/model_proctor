#!/usr/bin/env python3
"""ledger — the one ledger on `control.db` (LED-1): events, revisions, the chain.

`Ledger` is the frozen interface (`core/interfaces.py::Ledger`) and nothing more:

  * `connection()` hands out the migrated connection this ledger owns. Every
    store is opened through `state_schema.open_control`, never a bare
    connection, so the pragmas (WAL, `synchronous=FULL`, foreign keys,
    recursive triggers, busy timeout), the version check and the object-by-object
    schema comparison are the shipped ones. A store that is unreadable, of
    another version or of another shape refuses there — it never reads as empty.
  * `append(conn, event, expected_revision)` runs **inside the caller's
    transaction**: it never commits and never opens one. P03, P04, P07 and P12
    compose it with their own writes, so a crash between the two is neither a
    lost event nor a half row.
  * `events(entity_type, entity_id)` is a read; `[]` is a legitimate answer.

Three rules the store and this module share, so a lost race cannot write a wrong
row even when the read before it was stale:

1. **One revision rule (F2).** The entity's current revision is the highest
   `revision_after` recorded for `(entity_type, entity_id)`, 0 when there is
   none. `expected_revision` is compared with it, and the stored event carries
   `revision_before = current`, `revision_after = current + 1` — on every event,
   a state change or not. A caller never supplies either number; one it does
   supply is overwritten. `events_cas`, a unique index on
   `(entity_type, entity_id, revision_after)`, is the backstop: a second event
   claiming the same next revision is refused by SQLite itself.
2. **The log is append-only.** `events_no_update`, `events_no_delete` and the
   generated key guards refuse `UPDATE`, `DELETE`, `INSERT OR REPLACE`,
   `INSERT OR IGNORE` and an UPSERT on `events` (LED-1 R6). A row that must
   change is a new event.
3. **A creation happens once per entity.** `events_creation_once` refuses a
   second creation. The refusal is logged as an `events` row under the
   *request* — entity `request`, `ticket_key` NULL — never under the ticket:
   a refused creation in a ticket's history reads as work in every view.

The chain is computed, never supplied: `prev_hash` is the previous event's
`chain_hash` by `seq`, and `chain_hash` is the sha256 of a canonical JSON text
over named fields (never `repr` or `ast.dump`), so the same tree hashes the same
on Python 3.10 and 3.14. `verify_chain` recomputes every link; the anchor post
compares the recomputed head with the head the tracker holds.

The row writers below cover the tables this package owns (`docs/steps/S2.md`,
P02). Each takes the caller's connection, CASes through `append` and mirrors the
entity's own `revision` column in the same transaction, so a view can read the
row and the event and never sees them disagree.

Stdlib only, Python 3.10.
"""
import hashlib
import json
import os
import sqlite3
import sys
from typing import List, NamedTuple, Optional

_HERE = os.path.dirname(os.path.abspath(__file__))
if _HERE not in sys.path:
    sys.path.insert(0, _HERE)

import interfaces as ifc  # noqa: E402
import state_schema as schema  # noqa: E402

EMPTY_HEAD = "0" * 64
# 4.3a item 7 and LED-1: the remote object carries this key.
KEY_PREFIX = "bvh:"

# The G0 manifest: the blob at the pinned repo, ref and SHA (AUT-2 R21).
MANIFEST_PATH = "docs/g0/manifest.json"
MANIFEST_SCOPE_COUNT = 12
MANIFEST_RULING_COUNT = 9

# The fields the chain hash covers. A new column is a chain change, so the list
# is explicit and the test pins the rendering.
CHAIN_FIELDS = ("id", "seq", "at", "kind", "entity_type", "entity_id", "actor",
                "actor_role", "ticket_key", "run_id", "state_from", "state_to",
                "revision_before", "revision_after", "evidence_hash", "sha256",
                "register_revision", "payload", "prev_hash")

INSERT_COLUMNS = ("id", "seq", "at", "kind", "entity_type", "entity_id",
                  "actor", "actor_role", "ticket_key", "run_id", "state_from",
                  "state_to", "revision_before", "revision_after",
                  "evidence_hash", "sha256", "register_revision", "payload",
                  "prev_hash", "chain_hash")

_SEQ_RETRIES = 5


class ManifestImport(NamedTuple):
    """What the pinned blob held, and what the store recorded of it."""

    manifest_id: str
    repo: str
    ref: str
    sha: str
    scope_count: int
    ruling_count: int
    scopes: dict
    rulings: tuple
    pusher_recorded: bool


class Waiver(NamedTuple):
    """One owner waiver of one item of one recorded verdict (AB-1)."""

    waiver_id: str
    verdict_id: str
    item: str
    owner_source_id: str
    text: str
    transferable: int


def canonical_text(values):
    """The canonical rendering the chain hash covers (no `repr`)."""
    return json.dumps({name: values.get(name) for name in CHAIN_FIELDS},
                      sort_keys=True, separators=(",", ":"), ensure_ascii=True)


def chain_hash(prev_hash, values):
    """The hash of one event, given the previous link."""
    body = canonical_text(dict(values, prev_hash=prev_hash))
    return hashlib.sha256(body.encode("utf-8")).hexdigest()


def text_hash(data):
    """A tracked text's canonical hash: CRLF and CR are LF, so a checkout agrees."""
    if isinstance(data, str):
        data = data.encode("utf-8")
    normalised = data.replace(b"\r\n", b"\n").replace(b"\r", b"\n")
    return hashlib.sha256(normalised).hexdigest()


def _payload_text(payload):
    return json.dumps(payload or {}, sort_keys=True, separators=(",", ":"),
                      ensure_ascii=True)


def _refuse(call, code, detail=None):
    raise ifc.InterfaceRefused("Ledger", call, code, detail)


class Ledger:
    """LED-1 on `control.db`: one event per revision of an entity, appends only."""

    def __init__(self, path=None, conn=None):
        if conn is not None:
            self._conn = conn
            self.path = None
        elif path is not None:
            self._conn = schema.open_control(path, create=False)
            self.path = str(path)
        else:
            raise ValueError("a Ledger needs a path or a connection")

    # -- opening -----------------------------------------------------------
    @classmethod
    def create(cls, path, at=None):
        """Create the store at `path` (it must not hold a schema yet)."""
        return cls(conn=schema.open_control(path, create=True, at=at))

    @classmethod
    def open(cls, path):
        """Open an existing store; an unreadable or foreign file refuses."""
        return cls(conn=schema.open_control(path, create=False))

    def close(self):
        try:
            self._conn.close()
        except sqlite3.Error:
            pass

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, trace):
        self.close()

    # -- the frozen surface ------------------------------------------------
    def connection(self):
        return self._conn

    def append(self, conn, event, expected_revision):
        if not isinstance(event, ifc.Event):
            _refuse("append", ifc.ARGUMENT_MISSING, "an Event is required")
        for name in ("event_id", "entity_type", "entity_id"):
            if not getattr(event, name):
                _refuse("append", ifc.ARGUMENT_MISSING,
                        f"an event has its {name}")
        if event.kind not in schema.EVENT_KINDS:
            _refuse("append", ifc.ILLEGAL_TRANSITION,
                    f"{event.kind!r} is not an event kind; known: "
                    f"{list(schema.EVENT_KINDS)}")
        if event.state_from is not None and event.state_to is None:
            _refuse("append", ifc.ILLEGAL_TRANSITION,
                    "a state left with nowhere to go")
        if event.state_from is not None and event.state_to is not None:
            kind = (event.entity_type if event.entity_type in schema.TRANSITIONS
                    else "ticket")
            try:
                schema.check_transition(kind, event.state_from, event.state_to)
            except schema.StateRefused as exc:
                _refuse("append", ifc.ILLEGAL_TRANSITION, str(exc))
        if conn is None:
            _refuse("append", ifc.ARGUMENT_MISSING, "no connection")
        return self._insert(conn, event, expected_revision)

    def events(self, entity_type, entity_id):
        if not entity_type or not entity_id:
            _refuse("events", ifc.ARGUMENT_MISSING,
                    "events names its entity type and id")
        rows = self._conn.execute(
            "SELECT * FROM events WHERE entity_type=? AND entity_id=? "
            "ORDER BY seq", (entity_type, entity_id)).fetchall()
        return [_event(row) for row in rows]

    # -- the revision rule -------------------------------------------------
    def current_revision(self, conn, entity_type, entity_id):
        row = conn.execute(
            "SELECT MAX(revision_after) FROM events "
            "WHERE entity_type=? AND entity_id=?",
            (entity_type, entity_id)).fetchone()
        return int(row[0]) if row[0] is not None else 0

    def _insert(self, conn, event, expected_revision, attempt=1):
        if conn.execute("SELECT 1 FROM events WHERE id=?",
                        (event.event_id,)).fetchone():
            _refuse("append", ifc.DUPLICATE_EVENT,
                    f"{event.event_id!r} is already in the log")
        current = self.current_revision(conn, event.entity_type, event.entity_id)
        if expected_revision != current:
            _refuse("append", ifc.STALE_REVISION,
                    f"expected {expected_revision}, current {current} for "
                    f"{event.entity_type} {event.entity_id}")
        tail = conn.execute("SELECT seq, chain_hash FROM events "
                            "ORDER BY seq DESC LIMIT 1").fetchone()
        seq = (int(tail[0]) + 1) if tail is not None else 1
        prev = tail[1] if tail is not None else None
        payload = _payload_text(event.payload)
        values = {"id": event.event_id, "seq": seq,
                  "at": str(event.at) if event.at is not None else "",
                  "kind": event.kind, "entity_type": event.entity_type,
                  "entity_id": event.entity_id, "actor": event.actor,
                  "actor_role": event.actor_role,
                  "ticket_key": event.ticket_key, "run_id": event.run_id,
                  "state_from": event.state_from, "state_to": event.state_to,
                  "revision_before": current, "revision_after": current + 1,
                  "evidence_hash": event.evidence_hash,
                  "sha256": event.sha256,
                  "register_revision": event.register_revision,
                  "payload": payload, "prev_hash": prev}
        values["chain_hash"] = chain_hash(prev, values)
        marks = ", ".join("?" for _ in INSERT_COLUMNS)
        try:
            conn.execute("INSERT INTO events(%s) VALUES(%s)"
                         % (", ".join(INSERT_COLUMNS), marks),
                         tuple(values[name] for name in INSERT_COLUMNS))
        except sqlite3.IntegrityError as exc:
            return self._insert_refused(conn, event, expected_revision, exc,
                                        values, attempt)
        return ifc.Event(
            event_id=event.event_id, kind=event.kind,
            entity_type=event.entity_type, entity_id=event.entity_id,
            at=values["at"], actor=event.actor, actor_role=event.actor_role,
            ticket_key=event.ticket_key, run_id=event.run_id,
            state_from=event.state_from, state_to=event.state_to,
            revision_before=current, revision_after=current + 1,
            evidence_hash=event.evidence_hash, sha256=event.sha256,
            register_revision=event.register_revision,
            payload=dict(event.payload or {}))

    def _insert_refused(self, conn, event, expected_revision, exc, values,
                        attempt):
        """Turn one constraint refusal into the typed answer it stands for."""
        message = str(exc)
        if "events_creation_twice" in message:
            self._log_refusal(conn, event, "events_creation_twice")
            _refuse("append", ifc.DUPLICATE_EVENT,
                    f"events_creation_twice: {event.entity_type} "
                    f"{event.entity_id} already has an event, so this is not its "
                    f"creation")
        if conn.execute("SELECT 1 FROM events WHERE id=?",
                        (event.event_id,)).fetchone():
            _refuse("append", ifc.DUPLICATE_EVENT,
                    f"{event.event_id!r} is already in the log")
        if conn.execute("SELECT 1 FROM events WHERE entity_type=? AND "
                        "entity_id=? AND revision_after=?",
                        (event.entity_type, event.entity_id,
                         values["revision_after"])).fetchone():
            _refuse("append", ifc.STALE_REVISION,
                    f"{event.entity_type} {event.entity_id} is already at "
                    f"revision {values['revision_after']}; the log moved under "
                    f"this append")
        if conn.execute("SELECT 1 FROM events WHERE seq=?",
                        (values["seq"],)).fetchone() and attempt < _SEQ_RETRIES:
            # only the tail moved: read it again and keep the same revision
            return self._insert(conn, event, expected_revision,
                                attempt=attempt + 1)
        # what reaches here is an argument the store's own type and CHECK rules
        # refused (a state pair, an id and a kind are checked before the write)
        _refuse("append", ifc.ARGUMENT_MISSING,
                f"the store refused this event: {message}")

    def _log_refusal(self, conn, event, code):
        """A refused creation is a row under the request, never under the ticket."""
        request_id = None
        if isinstance(event.payload, dict):
            request_id = event.payload.get("request_id")
        entity_id = request_id if isinstance(request_id, str) and request_id \
            else "unattributed"
        refused = ifc.Event(
            event_id="refusal-%s-%s" % (event.event_id, entity_id),
            kind="refusal", entity_type="request", entity_id=entity_id,
            at=str(event.at) if event.at is not None else "",
            payload={"code": code, "request_id": request_id,
                     "attempted_event_id": event.event_id,
                     "attempted_ticket": event.ticket_key,
                     "attempted_entity": "%s %s" % (event.entity_type,
                                                    event.entity_id)})
        try:
            self.append(conn, refused, self.current_revision(
                conn, "request", entity_id))
        except (ifc.InterfaceRefused, sqlite3.IntegrityError):
            # the log refuses even the refusal row: the caller's typed refusal
            # is what matters, and it is raised next
            pass

    # -- the chain ---------------------------------------------------------
    def chain_head(self, conn):
        row = conn.execute("SELECT seq, chain_hash FROM events "
                           "ORDER BY seq DESC LIMIT 1").fetchone()
        return (int(row[0]), row[1]) if row is not None else (0, EMPTY_HEAD)

    def recompute_chain(self, conn, upto_seq):
        """The head recomputed from the rows themselves, up to `upto_seq`."""
        head = EMPTY_HEAD
        for row in conn.execute("SELECT * FROM events WHERE seq <= ? "
                                "ORDER BY seq", (int(upto_seq),)):
            values = {name: row[name] for name in INSERT_COLUMNS}
            expected = chain_hash(row["prev_hash"], values)
            if row["chain_hash"] != expected:
                raise ifc.InterfaceRefused(
                    "Ledger", "recompute_chain", ifc.SCHEMA_REFUSED,
                    f"event {row['id']!r} does not recompute: stored "
                    f"{row['chain_hash']}, recomputed {expected}")
            if row["prev_hash"] != (head if row["seq"] > 1 else None) \
                    and row["seq"] != 1:
                raise ifc.InterfaceRefused(
                    "Ledger", "recompute_chain", ifc.SCHEMA_REFUSED,
                    f"event {row['id']!r} does not link to its predecessor")
            head = row["chain_hash"]
        return head

    def verify_chain(self, conn, upto_seq=None):
        seq = upto_seq if upto_seq is not None else self.chain_head(conn)[0]
        head = self.recompute_chain(conn, seq)
        stored = conn.execute("SELECT chain_hash FROM events WHERE seq=?",
                              (int(seq),)).fetchone() if seq else None
        if stored is not None and stored[0] != head:
            raise ifc.InterfaceRefused(
                "Ledger", "verify_chain", ifc.SCHEMA_REFUSED,
                f"the head at seq {seq} is {stored[0]}, recomputed {head}")
        return True

    # -- the rows this package owns ---------------------------------------
    def _row(self, conn, table, key_column, key):
        return conn.execute("SELECT * FROM %s WHERE %s=?" % (table, key_column),
                            (key,)).fetchone()

    def _event_id(self, *parts):
        return "-".join(str(part) for part in parts)

    def _mirror(self, conn, table, key_column, key, state, revision, at):
        conn.execute("UPDATE %s SET state=?, revision=?, updated_at=? "
                     "WHERE %s=?" % (table, key_column),
                     (state, revision, at, key))

    def create_ticket(self, conn, key, title, state="PLAN_DRAFT", mission_id=None,
                      at=""):
        if not key or not title:
            _refuse("create_ticket", ifc.ARGUMENT_MISSING, "a ticket has a key")
        if self._row(conn, "tickets", "key", key) is not None:
            _refuse("create_ticket", ifc.DUPLICATE_EVENT,
                    f"ticket {key!r} already exists; a creation happens once")
        conn.execute("INSERT INTO tickets(key, mission_id, title, state, revision, "
                     "opened_at, updated_at) VALUES(?, ?, ?, ?, 0, ?, ?)",
                     (key, mission_id, title, state, at, at))
        made = self.append(conn, ifc.Event(
            event_id=self._event_id(key, "create"), kind="state",
            entity_type="ticket", entity_id=key, at=at, state_to=state,
            ticket_key=key), 0)
        self._mirror(conn, "tickets", "key", key, state, made.revision_after, at)
        return made

    def advance_ticket(self, conn, key, state, expected_revision, at="",
                       actor=None, actor_role=None):
        row = self._row(conn, "tickets", "key", key)
        if row is None:
            _refuse("advance_ticket", ifc.ARGUMENT_MISSING,
                    f"no ticket {key!r}")
        try:
            schema.check_transition("ticket", row["state"], state)
        except schema.StateRefused as exc:
            _refuse("advance_ticket", ifc.ILLEGAL_TRANSITION, str(exc))
        made = self.append(conn, ifc.Event(
            event_id=self._event_id(key, state, expected_revision + 1),
            kind="state", entity_type="ticket", entity_id=key, at=at,
            actor=actor, actor_role=actor_role, ticket_key=key,
            state_from=row["state"], state_to=state), expected_revision)
        self._mirror(conn, "tickets", "key", key, state, made.revision_after, at)
        return made

    def create_mission(self, conn, mission_id, name, at=""):
        if not mission_id or not name:
            _refuse("create_mission", ifc.ARGUMENT_MISSING, "a mission has a name")
        conn.execute("INSERT INTO missions(id, name, state, revision, created_at, "
                     "updated_at) VALUES(?, ?, 'CREATED', 0, ?, ?)",
                     (mission_id, name, at, at))
        made = self.append(conn, ifc.Event(
            event_id=self._event_id(mission_id, "create"), kind="state",
            entity_type="mission", entity_id=mission_id, at=at,
            state_to="CREATED"), 0)
        self._mirror(conn, "missions", "id", mission_id, "CREATED",
                     made.revision_after, at)
        return made

    def advance_mission(self, conn, mission_id, state, expected_revision, at=""):
        row = self._row(conn, "missions", "id", mission_id)
        if row is None:
            _refuse("advance_mission", ifc.ARGUMENT_MISSING,
                    f"no mission {mission_id!r}")
        try:
            schema.check_transition("mission", row["state"], state)
        except schema.StateRefused as exc:
            _refuse("advance_mission", ifc.ILLEGAL_TRANSITION, str(exc))
        made = self.append(conn, ifc.Event(
            event_id=self._event_id(mission_id, state, expected_revision + 1),
            kind="state", entity_type="mission", entity_id=mission_id, at=at,
            state_from=row["state"], state_to=state), expected_revision)
        self._mirror(conn, "missions", "id", mission_id, state,
                     made.revision_after, at)
        return made

    def open_run(self, conn, run_id, ticket_key, attempt_no=1, at=""):
        if not run_id or not ticket_key:
            _refuse("open_run", ifc.ARGUMENT_MISSING, "a run names its ticket")
        conn.execute("INSERT INTO runs(id, ticket_key, attempt_no, state, "
                     "revision, created_at) VALUES(?, ?, ?, 'CREATED', 0, ?)",
                     (run_id, ticket_key, attempt_no, at))
        made = self.append(conn, ifc.Event(
            event_id=self._event_id(run_id, "open"), kind="state",
            entity_type="run", entity_id=run_id, at=at, ticket_key=ticket_key,
            state_to="CREATED"), 0)
        conn.execute("UPDATE runs SET revision=? WHERE id=?",
                     (made.revision_after, run_id))
        return made

    def advance_run(self, conn, run_id, state, expected_revision, at="",
                    reason=None):
        row = self._row(conn, "runs", "id", run_id)
        if row is None:
            _refuse("advance_run", ifc.ARGUMENT_MISSING, f"no run {run_id!r}")
        try:
            schema.check_transition("run", row["state"], state)
        except schema.StateRefused as exc:
            _refuse("advance_run", ifc.ILLEGAL_TRANSITION, str(exc))
        made = self.append(conn, ifc.Event(
            event_id=self._event_id(run_id, state), kind="state",
            entity_type="run", entity_id=run_id, at=at,
            ticket_key=row["ticket_key"], state_from=row["state"],
            state_to=state, payload={"reason": reason} if reason else {}),
            expected_revision)
        conn.execute("UPDATE runs SET state=?, revision=?, ended_at=? WHERE id=?",
                     (state, made.revision_after,
                      at if state in schema.TERMINAL["run"] else None, run_id))
        return made

    def record_attempt(self, conn, attempt_id, run_id, seq, state, at="",
                       reason=None):
        if not attempt_id or not run_id:
            _refuse("record_attempt", ifc.ARGUMENT_MISSING,
                    "an attempt names its run")
        if state not in schema.ATTEMPT_STATES:
            _refuse("record_attempt", ifc.ILLEGAL_TRANSITION,
                    f"{state!r} is not an attempt state")
        conn.execute("INSERT INTO attempts(id, run_id, seq, state, revision, "
                     "reason, at) VALUES(?, ?, ?, ?, 0, ?, ?)",
                     (attempt_id, run_id, seq, state, reason, at))
        return self.append(conn, ifc.Event(
            event_id=self._event_id(attempt_id, "open"), kind="state",
            entity_type="attempt", entity_id=attempt_id, at=at, run_id=run_id,
            state_to=state, payload={"reason": reason} if reason else {}), 0)

    def record_plan(self, conn, plan_id, ticket_key, locator, digest,
                    state="DRAFT", digest_source="read_back", at=""):
        if not plan_id or not ticket_key or not digest:
            _refuse("record_plan", ifc.ARGUMENT_MISSING,
                    "a plan names its ticket and digest")
        if state not in schema.PLAN_STATES:
            _refuse("record_plan", ifc.ILLEGAL_TRANSITION,
                    f"{state!r} is not a plan state")
        conn.execute("INSERT INTO plans(id, ticket_key, locator, digest, "
                     "digest_source, state, published_at, created_at) "
                     "VALUES(?, ?, ?, ?, ?, ?, ?, ?)",
                     (plan_id, ticket_key, locator, digest, digest_source, state,
                      at if state != "DRAFT" else None, at))
        return self.append(conn, ifc.Event(
            event_id=self._event_id(plan_id, "plan"),
            kind="state", entity_type="plan", entity_id=plan_id, at=at,
            ticket_key=ticket_key, state_to=state,
            evidence_hash=digest, payload={"locator": locator,
                                           "digest_source": digest_source}), 0)

    def plan_digest(self, conn, ticket_key):
        """The digest of the ticket's current plan, for `check_plan` (S5).

        A draft is not a plan a worker may code: only PUBLISHED or VERIFIED.
        """
        row = conn.execute(
            "SELECT digest FROM plans WHERE ticket_key=? AND state IN "
            "('PUBLISHED', 'VERIFIED') ORDER BY rowid DESC LIMIT 1",
            (ticket_key,)).fetchone()
        return row[0] if row is not None else None

    def record_plan_round(self, conn, round_id, plan_id, round_no, artifact_hash,
                          verdict, reviewer_count, at=""):
        if not round_id or not plan_id or not artifact_hash:
            _refuse("record_plan_round", ifc.ARGUMENT_MISSING,
                    "a round names its plan and artifact hash")
        if verdict not in schema.COUNCIL_VERDICTS:
            _refuse("record_plan_round", ifc.ILLEGAL_TRANSITION,
                    f"{verdict!r} is not a council verdict; known: "
                    f"{list(schema.COUNCIL_VERDICTS)}")
        conn.execute("INSERT INTO plan_rounds(id, plan_id, round_no, "
                     "artifact_hash, verdict, reviewer_count, created_at) "
                     "VALUES(?, ?, ?, ?, ?, ?, ?)",
                     (round_id, plan_id, round_no, artifact_hash, verdict,
                      reviewer_count, at))
        return self.append(conn, ifc.Event(
            event_id=self._event_id(round_id, "round"), kind="decision",
            entity_type="plan_round", entity_id=round_id, at=at,
            evidence_hash=artifact_hash,
            payload={"plan_id": plan_id, "verdict": verdict,
                     "round_no": round_no}), 0)

    # -- the G0 manifest (AUT-2) -------------------------------------------
    def import_manifest(self, conn, host, repo, ref, sha, pusher=None, at="",
                        manifest_path=MANIFEST_PATH, manifest_id=None):
        """Read the manifest at the pinned revision and record what it holds."""
        if not repo or not ref or not sha:
            _refuse("import_manifest", ifc.ARGUMENT_MISSING,
                    "a manifest names its repo, ref and sha")
        raw = host.read_blob(sha, manifest_path)
        try:
            manifest = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, ValueError) as exc:
            _refuse("import_manifest", ifc.SCHEMA_REFUSED,
                    f"the manifest at {sha} is not JSON: {exc}")
        scopes = manifest.get("scopes") if isinstance(manifest, dict) else None
        if not isinstance(scopes, list) or len(scopes) != MANIFEST_SCOPE_COUNT:
            _refuse("import_manifest", ifc.SCHEMA_REFUSED,
                    f"the blob holds {len(scopes) if isinstance(scopes, list) else 0} "
                    f"scopes, not {MANIFEST_SCOPE_COUNT}")
        rulings = {}
        for section in ("rulings", "defaults"):
            found = manifest.get(section) or {}
            if not isinstance(found, dict):
                _refuse("import_manifest", ifc.SCHEMA_REFUSED,
                        f"the manifest's {section} is not a mapping")
            rulings.update(found)
        if len(rulings) != MANIFEST_RULING_COUNT:
            _refuse("import_manifest", ifc.SCHEMA_REFUSED,
                    f"the blob holds {len(rulings)} rulings and defaults, not "
                    f"{MANIFEST_RULING_COUNT}")
        digests = {}
        for entry in scopes:
            if not isinstance(entry, dict) or not entry.get("id") \
                    or not entry.get("file") or not entry.get("sha256"):
                _refuse("import_manifest", ifc.SCHEMA_REFUSED,
                        f"a scope entry is incomplete: {entry!r}")
            text = host.read_blob(sha, entry["file"])
            got = text_hash(text)
            if got != entry["sha256"]:
                _refuse("import_manifest", ifc.SCHEMA_REFUSED,
                        f"scope {entry['id']} does not match its declared hash: "
                        f"{got} != {entry['sha256']}")
            digests[entry["id"]] = got
        if len(digests) != MANIFEST_SCOPE_COUNT:
            _refuse("import_manifest", ifc.SCHEMA_REFUSED,
                    f"{len(digests)} distinct scope ids, not "
                    f"{MANIFEST_SCOPE_COUNT}")
        manifest_id = manifest_id or "g0-" + sha[:12]
        conn.execute("INSERT INTO g0_manifest(id, repo, ref, sha, pusher, "
                     "scope_count, ruling_count, imported_at) "
                     "VALUES(?, ?, ?, ?, ?, ?, ?, ?)",
                     (manifest_id, repo, ref, sha, pusher, len(digests),
                      len(rulings), at))
        self.append(conn, ifc.Event(
            event_id=self._event_id(manifest_id, "import"), kind="import",
            entity_type="manifest", entity_id=manifest_id, at=at,
            payload={"repo": repo, "ref": ref, "sha": sha,
                     "scope_count": len(digests),
                     "ruling_count": len(rulings)}), 0)
        return ManifestImport(manifest_id, repo, ref, sha, len(digests),
                              len(rulings), digests, tuple(sorted(rulings)),
                              pusher is not None)

    # -- the A/B verdict and the waiver record (AB-1) ----------------------
    def record_ab_run(self, conn, run_id, arm, tree_sha, manifest_hash,
                      sprint=None, attempt_no=1, status="queued", at=""):
        if arm not in schema.ARMS:
            _refuse("record_ab_run", ifc.ILLEGAL_TRANSITION,
                    f"{arm!r} is not an arm")
        if status not in schema.AB_RUN_STATUSES:
            _refuse("record_ab_run", ifc.ILLEGAL_TRANSITION,
                    f"{status!r} is not a run status")
        conn.execute("INSERT INTO ab_runs(id, arm, sprint, attempt_no, tree_sha, "
                     "manifest_hash, started_at, status) "
                     "VALUES(?, ?, ?, ?, ?, ?, ?, ?)",
                     (run_id, arm, sprint, attempt_no, tree_sha, manifest_hash,
                      at, status))
        return self.append(conn, ifc.Event(
            event_id=self._event_id(run_id, "ab-run"), kind="ab",
            entity_type="ab_run", entity_id=run_id, at=at,
            evidence_hash=manifest_hash,
            payload={"arm": arm, "tree_sha": tree_sha, "status": status}), 0)

    def record_verdict(self, conn, verdict_id, sprint, a_run, a_tree_sha, verdict,
                       compared_paths, b_run=None, b_tree_sha=None,
                       a_repeat_run=None, planted_checked=0, noise_floor=None,
                       declared_changes=None, attempt_no=1, at=""):
        if verdict not in schema.VERDICTS:
            _refuse("record_verdict", ifc.ILLEGAL_TRANSITION,
                    f"{verdict!r} is not a verdict; known: "
                    f"{list(schema.VERDICTS)}")
        conn.execute(
            "INSERT INTO ab_verdicts(id, sprint, a_run, a_repeat_run, b_run, "
            "a_tree_sha, b_tree_sha, attempt_no, verdict, planted_checked, "
            "noise_floor, compared_paths, declared_changes, created_at) "
            "VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (verdict_id, sprint, a_run, a_repeat_run, b_run, a_tree_sha,
             b_tree_sha, attempt_no, verdict, planted_checked, noise_floor,
             json.dumps(list(compared_paths), separators=(",", ":")),
             json.dumps(declared_changes, separators=(",", ":"))
             if declared_changes is not None else None, at))
        return self.append(conn, ifc.Event(
            event_id=self._event_id(verdict_id, "verdict"), kind="ab",
            entity_type="ab_verdict", entity_id=verdict_id, at=at,
            evidence_hash=a_tree_sha,
            payload={"sprint": sprint, "verdict": verdict,
                     "a_run": a_run, "b_run": b_run}), 0)

    def record_ab_item(self, conn, item_id, verdict_id, path, result,
                       detail=None):
        if result not in schema.AB_ITEM_RESULTS:
            _refuse("record_ab_item", ifc.ILLEGAL_TRANSITION,
                    f"{result!r} is not an item result")
        conn.execute("INSERT INTO ab_items(id, verdict_id, path, result, detail) "
                     "VALUES(?, ?, ?, ?, ?)",
                     (item_id, verdict_id, path, result, detail))
        return self.append(conn, ifc.Event(
            event_id=self._event_id(item_id, "item"), kind="ab",
            entity_type="ab_item", entity_id=item_id, at="",
            payload={"verdict_id": verdict_id, "path": path,
                     "result": result}), 0)

    def waiver(self, conn, waiver_id, verdict_id, item, owner_source_id, text,
               at=""):
        """One owner waiver of one item of one verdict (AB-1); never transferable."""
        if not waiver_id or not verdict_id or not item:
            _refuse("waiver", ifc.ARGUMENT_MISSING,
                    "a waiver names its verdict and its item")
        if not owner_source_id or not text:
            _refuse("waiver", ifc.ARGUMENT_MISSING,
                    "a waiver carries the owner's source id and text")
        row = conn.execute("SELECT 1 FROM ab_items WHERE verdict_id=? AND path=?",
                           (verdict_id, item)).fetchone()
        if row is None:
            _refuse("waiver", ifc.ARGUMENT_MISSING,
                    f"verdict {verdict_id!r} has no item {item!r}; a waiver "
                    "covers an item of a verdict, never another verdict's")
        conn.execute("INSERT INTO waivers(id, verdict_id, item, owner_source_id, "
                     "text, created_at, transferable) VALUES(?, ?, ?, ?, ?, ?, 0)",
                     (waiver_id, verdict_id, item, owner_source_id, text, at))
        self.append(conn, ifc.Event(
            event_id=self._event_id(waiver_id, "waiver"), kind="ab",
            entity_type="waiver", entity_id=waiver_id, at=at,
            payload={"verdict_id": verdict_id, "item": item,
                     "owner_source_id": owner_source_id,
                     "text": text}), 0)
        return Waiver(waiver_id, verdict_id, item, owner_source_id, text, 0)

    def waiver_for(self, conn, verdict_id, item):
        row = conn.execute(
            "SELECT id, verdict_id, item, owner_source_id, text, transferable "
            "FROM waivers WHERE verdict_id=? AND item=? ORDER BY rowid DESC "
            "LIMIT 1", (verdict_id, item)).fetchone()
        return Waiver(*row) if row is not None else None


def _event(row):
    try:
        payload = json.loads(row["payload"] or "{}")
    except ValueError:
        payload = {}
    return ifc.Event(
        event_id=row["id"], kind=row["kind"], entity_type=row["entity_type"],
        entity_id=row["entity_id"], at=row["at"], actor=row["actor"],
        actor_role=row["actor_role"], ticket_key=row["ticket_key"],
        run_id=row["run_id"], state_from=row["state_from"],
        state_to=row["state_to"], revision_before=row["revision_before"],
        revision_after=row["revision_after"],
        evidence_hash=row["evidence_hash"], sha256=row["sha256"],
        register_revision=row["register_revision"], payload=payload)
