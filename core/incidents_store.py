#!/usr/bin/env python3
"""incidents_store — the incident store in `control.db`, fail-closed (STO-4).

S1b's `incidents.json` may be missing, and before this file that read as "no
incidents". Once `control.db` exists the incident source is a recorded fact, and
the difference matters: deleting a JSON file would otherwise release every
blocked lane. So:

  * a new store records `incidents_source = unmigrated`, and every read refuses
    with `IncidentsUnmigrated` until the import has run;
  * **the import is one transaction**: the incident rows, the import record and
    the source marker land together or not at all, and the number claimed must
    equal the number of rows actually present, or nothing lands and the store
    stays `unmigrated`;
  * a migrated store with no open rows is "no incidents" — the legitimate empty
    answer;
  * any error reading the store refuses (a typed error) and `lane_blocked`
    answers blocked: a closed connection, a corrupt file or a missing table is
    never "no incident".

S1b's store holds the same target for two lanes; both import, and both lanes
stay blocked, because an open incident is unique on (lane, target) and not on
the target alone.

The exceptions are S1b's own (`incidents.LaneBlocked`, `CustodyRefused`) so a
caller that switches from the JSON store changes one import and nothing else.

**A JSON row is found by its effective id.** A repeat hit recorded while the
store was away merges into the JSON row of its pair and writes a fresh `hit_id`
into it; the row's **effective id** is that `hit_id` if it has one, else its own
`id`. It is an orphan exactly when it is open and the store does not hold that
effective id — whatever the store says about the row's own `id` — so the id
`open_incident` returned is the id the hit is found and closed under, before and
after the import, and one close settles it. No clock is compared. The two writers
take orphans over first, id unchanged (the effective id), each with its `open`
event; the import writes a row under its effective id too; and a JSON row the
store holds **open** gains the rules it lacks on the takeover, with the usual
event.

P11's call sites are routed here (`incidents.py` asks this module for the gates
and for the two writers), so one store is in force at any moment. The writers,
`open_incident` and `close_incident`, run **inside the caller's transaction** —
they never begin or commit — so an incident row and its `incident` ledger event
land together or not at all, and the marker was read in that same unit.

Stdlib only, Python 3.10.
"""
import json
import os
import sqlite3
import sys
import time
import uuid
from pathlib import Path

_HERE = os.path.dirname(os.path.abspath(__file__))
if _HERE not in sys.path:
    sys.path.insert(0, _HERE)

import incidents  # noqa: E402  (S1b's exception types)
import interfaces as ifc  # noqa: E402  (one refusal vocabulary: LOCK_HELD)
import state_schema as schema  # noqa: E402


class ImportAlreadyDone(RuntimeError):
    """The JSON store has already been imported; a second import would double it."""

    def __init__(self, path):
        self.path = str(path)
        super().__init__(f"the incident store was already imported into "
                         f"{self.path}; a second import is refused")


class ImportRefused(ValueError):
    """An import whose claim does not match what is present; nothing landed."""

    def __init__(self, code, detail=None):
        self.code = code
        self.detail = detail
        super().__init__(f"{code}: {detail or ''}".strip())


class StoreUnreadable(incidents.StoreUnreadable):
    """The incident store could not be read. Never "no incident".

    It is S1b's own class as well, so a caller that catches the gate's
    `incidents.StoreUnreadable` catches this one too; only the constructor's
    shape differs (a detail, with no path of its own).
    """

    def __init__(self, detail=None):
        self.detail = detail
        self.path = None
        self.reason = detail
        RuntimeError.__init__(
            self, f"incidents_store_unreadable: {detail or ''}".strip())


class WriteRefused(incidents.StoreUnreadable):
    """A write the store did not make; nothing of it is visible.

    `lock_held` for a store another writer holds past the busy timeout
    (`interfaces.LOCK_HELD`: a busy store is not a store that says "no
    incident"). It is `incidents.StoreUnreadable` as well, so a caller that
    catches the gate's own class catches this too.
    """

    def __init__(self, path, code, detail=None):
        self.path = str(path)
        self.code = code
        self.reason = f"{code}: {detail}" if detail else code
        RuntimeError.__init__(self, f"store_write_refused: {self.path}: "
                                    f"{self.reason}")


def failure(path, exc):
    """One raw store error as the typed refusal it stands for."""
    text = str(exc).lower()
    if "locked" in text or "busy" in text:
        return WriteRefused(path, ifc.LOCK_HELD,
                            "another writer holds the store, or this "
                            "transaction's snapshot is stale; nothing was "
                            "written")
    return StoreUnreadable(f"{path}: {type(exc).__name__}: {exc}")


def busy(path, detail=None):
    """The typed refusal a lock that is still held stands for, store or file.

    `incidents.py` holds an OS file lock over the JSON read-change-write while no
    store is in force; a writer that cannot take it in time is refused with the
    same word the store uses for a busy store (`interfaces.LOCK_HELD`).
    """
    return WriteRefused(
        path, ifc.LOCK_HELD,
        detail or "another writer holds the segment; nothing was written")


def _control_dir(conn):
    """The folder of the file this connection has open, or None (in memory)."""
    try:
        rows = conn.execute("PRAGMA database_list").fetchall()
    except sqlite3.Error as exc:
        raise failure(None, exc) from None
    for row in rows:
        if row[1] == "main" and row[2]:
            return Path(row[2]).parent
    return None


def effective_id(row):
    """The id a JSON row is found by: its `hit_id`, else its own `id`.

    A repeat hit that merges into an open JSON row writes a fresh `hit_id`, so
    the row keeps the incident it was and the later hit is still an incident of
    its own: the id `open_incident` returned is the id the hit is found and
    closed under, before and after the import.
    """
    hit_id = row.get("hit_id")
    if isinstance(hit_id, str) and hit_id.strip():
        return hit_id
    return str(row.get("id"))


def _text_ok(value):
    """True for text a store can hold: a string with no lone surrogate."""
    if not isinstance(value, str):
        return False
    return not any(0xD800 <= ord(character) <= 0xDFFF for character in value)


def _rules_ok(value):
    """True for the `rules` a row may carry: text, a list of texts, or nothing."""
    if value is None or isinstance(value, str):
        return True
    if not isinstance(value, list):
        return False
    return all(isinstance(rule, str) for rule in value)


def json_rows(path):
    """The JSON store's rows, checked in one place, or a typed refusal.

    A file that is not there is no file (an empty list); everything else that
    cannot be read as `bvh.incidents/v1` refuses, naming the file as the cure —
    the schema, a row's id and `hit_id` as text, `rules` a list of texts, an open
    row's lane, target and `opened_at`, and the effective ids distinct. The
    alternative is a store whose orphan rows vanish or a bare error out of a
    reader, and both are the hole this rule closes.
    """
    path = Path(path)
    try:
        raw = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return []
    except (OSError, UnicodeDecodeError, ValueError, RecursionError) as exc:
        raise StoreUnreadable(
            f"{path}: {type(exc).__name__}: {exc}; {path} is the cure — fix it "
            f"or remove it") from None
    try:
        data = json.loads(raw)
    except RecursionError:
        raise StoreUnreadable(f"{path}: nested too deeply to read; {path} is "
                              f"the cure — fix it or remove it") from None
    except ValueError as exc:
        raise StoreUnreadable(f"{path}: not JSON: {exc}; {path} is the cure — "
                              f"fix it or remove it") from None
    if not isinstance(data, dict) or data.get("schema") != incidents.SCHEMA:
        raise StoreUnreadable(
            f"{path}: schema {data.get('schema') if isinstance(data, dict) else None!r} "
            f"is not {incidents.SCHEMA!r}; {path} is the cure — fix it or "
            f"remove it")
    if not isinstance(data.get("incidents"), list):
        raise StoreUnreadable(
            f"{path}: not a bvh.incidents/v1 object with an incidents list; "
            f"{path} is the cure — fix it or remove it")
    rows, seen, effective = [], set(), set()
    for row in data["incidents"]:
        if not isinstance(row, dict) or not _text_ok(row.get("id")) \
                or not str(row.get("id")).strip():
            raise StoreUnreadable(
                f"{path}: a row is not an object with a text id; {path} is the "
                f"cure — fix it or remove it")
        if str(row["id"]) in seen:
            raise StoreUnreadable(
                f"{path}: two rows share the id {row['id']!r}, which the import "
                f"would refuse; {path} is the cure — fix it or remove it")
        seen.add(str(row["id"]))
        if row.get("hit_id") is not None and not (
                _text_ok(row.get("hit_id")) and str(row.get("hit_id")).strip()):
            raise StoreUnreadable(
                f"{path}: row {row['id']!r} carries a hit_id that is not text; "
                f"{path} is the cure — fix it or remove it")
        if not _rules_ok(row.get("rules")):
            raise StoreUnreadable(
                f"{path}: row {row['id']!r} carries rules that are not a list "
                f"of texts; {path} is the cure — fix it or remove it")
        if _class_of(row) == "open":
            if not (isinstance(row.get("lane"), str) and row["lane"].strip()
                    and isinstance(row.get("target"), str)
                    and row["target"].strip()):
                raise StoreUnreadable(
                    f"{path}: an open row {row['id']!r} names no lane or no "
                    f"target, so it cannot block its lane; {path} is the cure — "
                    f"fix it or remove it")
            if not isinstance(row.get("opened_at"), str) \
                    or not row["opened_at"].strip():
                raise StoreUnreadable(
                    f"{path}: an open row {row['id']!r} has no opened_at; "
                    f"{path} is the cure — fix it or remove it")
        key = effective_id(row)
        if key in effective:
            raise StoreUnreadable(
                f"{path}: two rows are the same incident {key!r}; {path} is the "
                f"cure — fix it or remove it")
        effective.add(key)
        rows.append(row)
    return rows


def _look(conn):
    """(json rows, the store rows that matter) — JSON **first**, then one look.

    The order is the rule: a writer that takes an orphan over between two looks
    could otherwise leave the row in neither list and the lane reading free. One
    statement answers both questions the caller has — the store's own **open**
    rows (answered from the partial index over open rows) and the rows the JSON
    names (each by a primary-key search) — so a takeover either happened before it
    (the row is the store's) or after it (the row is still an orphan).

    The work does not follow the store's size: on 40,000 closed rows the plan is
    a scan of the open-rows index and a search per named id, never a scan of the
    table (`test_the_store_is_read_by_key_only`; the gate's own cost test is
    `test_outbound_gate.py::StoreCostTest`). `json_each` hands the ids back byte
    for byte (a NUL, non-ASCII text, digits as text), which
    `OrphanTest::test_odd_ids_come_out_equal` holds.
    """
    directory = _control_dir(conn)
    if directory is None:
        return [], []
    rows = json_rows(directory / incidents.STORE_NAME)
    wanted = []
    for row in rows:
        for key in (str(row["id"]), effective_id(row)):
            if key not in wanted:
                wanted.append(key)
    try:
        held = [dict(row) for row in conn.execute(
            LOOK_SQL, (json.dumps(wanted),))]
    except sqlite3.Error as exc:
        raise failure(None, exc) from None
    return rows, held


#: One statement: the store's open rows, and the rows a JSON id names. The first
#: branch is answered from `incidents_one_open_per_lane_target` (the partial index
#: over open rows), the second by a primary-key search per id. UNION ALL over
#: disjoint branches: a plain UNION sorts, and SQLite 3.53 then walks the whole
#: table in key order for the first branch.
LOOK_SQL = ("SELECT id, lane, session, target, rules, status, opened_at, "
            "closed_at FROM incidents WHERE status='open' "
            "UNION ALL "
            "SELECT id, lane, session, target, rules, status, opened_at, "
            "closed_at FROM incidents "
            "WHERE status IS NOT 'open' "
            "AND id IN (SELECT value FROM json_each(?))")


def _orphan_rows(rows, held):
    """The open JSON rows whose effective id the store does not hold.

    One place decides what an orphan is: a row of the JSON that is open (an
    unknown status word counts as open, `_class_of`) and whose **effective id**
    — `hit_id` when it has one, else its own `id` — the store does not hold at
    all. What the store says about the row's own `id` does not matter, and no
    clock is compared: a hit is never dropped for a stamp's sake.
    """
    ids = {str(row["id"]) for row in held}
    found = []
    for row in rows:
        if _class_of(row) != "open":
            continue
        key = effective_id(row)
        if key not in ids:
            found.append(dict(row, id=key))
    return found

def orphans(conn):
    """Open rows of the `incidents.json` beside this store that its id map lacks.

    An **orphan** is an open incident the store does not hold (see
    `_orphan_rows` for the exact rule, the closed-with-a-repeat-hit case
    included). A store with no file (in memory) has no orphans, and neither has a
    folder with no JSON file. A JSON file that is there and unreadable refuses,
    naming the file as the cure.
    """
    rows, held = _look(conn)
    return _orphan_rows(rows, held)


def _storable(row):
    """True when this store can hold the row's lane, target, session and rules."""
    for name in ("lane", "target"):
        value = row.get(name)
        if not isinstance(value, str) or not _text_ok(value):
            return False
    session = row.get("session")
    if session is not None and not (isinstance(session, str)
                                    and _text_ok(session)):
        return False
    rules = row.get("rules")
    if rules is None:
        return True
    if isinstance(rules, str):
        return _text_ok(rules)
    if not isinstance(rules, list):
        return False
    return all(isinstance(rule, str) and _text_ok(rule) for rule in rules)


def take_over(conn, at=None):
    """Record every orphan as a store row, with its `open` event, in this unit.

    Called first by both writers, so a hit recorded while the store was away is
    in the store from the next write on, with its id unchanged (a repeat hit's
    `hit_id`). An orphan whose (lane, target) is already open here stays an
    orphan until that one is closed; a row this store cannot hold (a surrogate,
    a lane or a target that is not text) is left as an orphan too, so one bad row
    never stops another lane's hit from being recorded. A JSON row the store
    holds **open** keeps its rules and gains the ones it lacks, with the usual
    event.
    """
    _require_tables(conn)
    schema.require_incidents_source(conn)
    rows, held = _look(conn)
    open_rows = {str(row["id"]): row for row in held
                 if row.get("status") == "open"}
    taken = []
    for row in _orphan_rows(rows, held):
        if not _storable(row):
            continue                   # listed, never inserted: one bad row
        if _open_row(conn, row.get("lane"), row.get("target")) is not None:
            continue                   # that one is open here; this one waits
        rules = rules_list(row.get("rules"))
        values = {"id": str(row["id"]), "lane": str(row.get("lane")),
                  "session": (None if row.get("session") is None
                              else str(row.get("session"))),
                  "target": str(row.get("target")), "rules": json.dumps(rules),
                  "status": "open", "opened_at": str(row.get("opened_at")),
                  "opened_by": None, "closed_at": None, "close_record": None,
                  "close_source_id": None, "close_channel": None}
        try:
            _insert_incident(conn, values)
        except (sqlite3.IntegrityError, UnicodeEncodeError,
                sqlite3.InterfaceError):
            continue                     # not a row this store can hold
        _append_event(conn, values["id"], "open", values["opened_at"], {
            "incident": values["id"], "lane": values["lane"],
            "target": values["target"], "rules": rules})
        taken.append(values["id"])
    for row in rows:
        if _class_of(row) != "open" or not _storable(row):
            continue
        mine = open_rows.get(str(row["id"]))
        if mine is None or effective_id(row) == str(row["id"]):
            continue                   # the store's own row, or not a repeat
        merged = _merged_rules(mine["rules"], rules_list(row.get("rules")))
        if merged == _rules_list(mine["rules"]):
            continue
        conn.execute("UPDATE incidents SET rules=? WHERE id=? AND "
                     "status='open'", (json.dumps(merged), mine["id"]))
        _append_event(conn, mine["id"], "open", _now(at), {
            "incident": mine["id"], "lane": mine["lane"],
            "target": mine["target"], "rules": merged})
        taken.append(mine["id"])
    return taken


def same_target(one, other):
    """The one artifact match (rule 9): normcase plus abspath, never the text.

    A lane compares exactly; a target compares as the file it names, so two
    spellings of one artifact are one artifact. Public because `incidents.py`
    asks the same question in custody and in a repeated scan.
    """
    try:
        return (os.path.normcase(os.path.abspath(str(one)))
                == os.path.normcase(os.path.abspath(str(other))))
    except (TypeError, ValueError):
        return False


def begin(conn, path):
    """`BEGIN IMMEDIATE`, or the typed refusal a busy store stands for."""
    try:
        conn.execute("BEGIN IMMEDIATE")
    except sqlite3.Error as exc:
        raise failure(path, exc) from None


def marker(conn):
    """The recorded source, with the incident tables required of the store.

    `unmigrated` is a state the caller acts on (it writes the JSON file); a
    missing or unknown marker refuses with the schema's own answer.
    """
    _require_tables(conn)
    return source(conn)


def read_source(path):
    """S1b's JSON store at `path`, as its list of rows.

    Public because a migration tool (P11) and a doctor read the same store the
    import reads, and neither should reach a private helper. A missing or
    unreadable source raises `ImportRefused` (never an empty list).
    """
    return _read_source(path)


def _read_source(path):
    """S1b's JSON store at `path`; a missing or unreadable one refuses (F6)."""
    path = Path(path)
    if not path.exists():
        raise ImportRefused("import_source_missing",
                            f"{path}: no incident store to import")
    try:
        raw = path.read_text(encoding="utf-8")
    except (OSError, ValueError) as exc:
        raise ImportRefused("import_source_unreadable",
                            f"{path}: {type(exc).__name__}: {exc}") from None
    try:
        data = json.loads(raw)
    except ValueError as exc:
        raise ImportRefused("import_source_unreadable",
                            f"{path}: truncated or invalid JSON: {exc}") from None
    if not isinstance(data, dict) or not isinstance(data.get("incidents"), list):
        raise ImportRefused("import_source_invalid",
                            f"{path}: not an object with an incidents list")
    for row in data["incidents"]:
        if not isinstance(row, dict) or not row.get("id"):
            raise ImportRefused("import_source_invalid",
                                f"{path}: a row without an id")
    return data["incidents"]


def _class_of(row):
    """'open' or 'closed' for a source row; an unknown word counts as open."""
    return "closed" if row.get("status") == "closed" else "open"


def open_store(path, create=False):
    """Open the control store for incident reads; refuse anything unreadable."""
    return schema.open_control(path, create=create)


def source(conn):
    """The recorded incident source; an unknown value refuses."""
    try:
        return schema.incidents_source(conn)
    except sqlite3.Error as exc:
        raise StoreUnreadable(f"{type(exc).__name__}: {exc}") from None


def _require_tables(conn):
    try:
        schema.require_tables(conn, schema.REQUIRED_TABLES["sto-4"])
    except sqlite3.Error as exc:
        raise StoreUnreadable(f"{type(exc).__name__}: {exc}") from None


def _now(at=None):
    """One stored moment: the caller's, or now in local time (as S1b wrote it)."""
    return str(at) if at is not None else time.strftime("%Y-%m-%dT%H:%M:%S")


def _rules_text(rules):
    """S1b's store holds a list; the column holds its JSON text."""
    if rules is None:
        return "[]"
    if isinstance(rules, str):
        return rules
    return json.dumps(list(rules))


def _insert_incident(conn, row):
    conn.execute(
        "INSERT INTO incidents(id, lane, session, target, rules, status, "
        "opened_at, opened_by, closed_at, close_record, close_source_id, "
        "close_channel) VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (row["id"], row["lane"], row.get("session"), row["target"],
         _rules_text(row.get("rules")), row.get("status") or "open",
         row["opened_at"], row.get("opened_by"), row.get("closed_at"),
         row.get("close_record"), row.get("close_source_id"),
         row.get("close_channel")))


def mark_imported(conn, imported, path, rows=None, skipped=0, sha256=None,
                  at=None):
    """Import the JSON rows, the import record and the marker in one transaction.

    `imported` is the number claimed. The rows are the ones given, or the
    source's own when `rows` is None; the claim must equal the rows present, and
    every source row this import does not carry must be counted in `skipped`, or
    nothing lands and the store stays `unmigrated` (A2, F6). Each row is compared
    with the source it names — lane, target and open/closed — because a row that
    rewrites the incident it claims to copy is not an import.

    Two source rows that name the same open (lane, target) are one incident in
    `control.db`; the second merges into the first and the merged count records
    it (S1b's store may hold the same target twice, under two lanes or twice).
    """
    _require_tables(conn)
    if source(conn) == "control.db":
        raise ImportAlreadyDone(path)
    if (not isinstance(imported, int) or isinstance(imported, bool)
            or imported < 0):
        raise ImportRefused("import_count_invalid",
                            f"{imported!r} is not a count")
    if not isinstance(skipped, int) or isinstance(skipped, bool) or skipped < 0:
        raise ImportRefused("import_count_invalid", f"skipped {skipped!r}")
    source_rows = _read_source(path)
    by_id = {row["id"]: row for row in source_rows}
    if len(by_id) != len(source_rows):
        raise ImportRefused("import_source_invalid",
                            f"{path}: two rows share one id")
    given = list(source_rows if rows is None else rows)
    if len(given) != imported:
        raise ImportRefused(
            "import_rows_mismatch",
            f"claimed {imported}, {len(given)} row(s) given; nothing landed")
    if imported + skipped != len(source_rows):
        raise ImportRefused(
            "import_count_mismatch",
            f"claimed {imported} imported + {skipped} skipped, the source holds "
            f"{len(source_rows)}")
    for row in given:
        original = by_id.get(row.get("id"))
        if original is None:
            raise ImportRefused("import_row_unknown",
                                f"row {row.get('id')!r} is not in the source")
        for field in ("lane", "target"):
            if str(row.get(field)) != str(original.get(field)):
                raise ImportRefused(
                    "import_row_mismatch",
                    f"row {row['id']}: {field} {row.get(field)!r} is not the "
                    f"source's {original.get(field)!r}")
        if _class_of(row) != _class_of(original):
            raise ImportRefused(
                "import_row_mismatch",
                f"row {row['id']}: status {row.get('status')!r} is not the "
                f"source's {original.get('status')!r}")
        if str(row.get("status") or "open") not in schema.INCIDENT_STATUS:
            # an unknown status is not closed, so it cannot be skipped; and the
            # incident table has no word for it, so it cannot be stored either
            raise ImportRefused(
                "import_row_status_unknown",
                f"row {row['id']}: status {row.get('status')!r} is not one of "
                f"{list(schema.INCIDENT_STATUS)}")
    imported_ids = {row.get("id") for row in given}
    open_missing = [row["id"] for row in source_rows
                    if _class_of(row) == "open" and row["id"] not in imported_ids]
    if open_missing:
        raise ImportRefused(
            "import_skips_open_incident",
            f"{len(open_missing)} open incident(s) would be skipped "
            f"({open_missing[:3]}); an open incident must be imported")
    merged = 0
    conn.execute("BEGIN IMMEDIATE")
    try:
        for row in given:
            held = conn.execute(
                "SELECT id FROM incidents WHERE lane=? AND target=? "
                "AND status='open'", (row["lane"], row["target"])).fetchone()
            if held is not None and _class_of(row) == "open":
                merged += 1
                continue
            try:
                _insert_incident(conn, dict(row, id=effective_id(row)))
            except (sqlite3.IntegrityError, KeyError) as exc:
                raise ImportRefused("import_row_invalid",
                                    f"row {row.get('id')!r}: {exc}") from None
        present = conn.execute("SELECT COUNT(*) FROM incidents").fetchone()[0]
        if present + merged != imported:
            raise ImportRefused(
                "import_rows_mismatch",
                f"claimed {imported}, present {present} (+{merged} merged); "
                "the import landed nothing")
        conn.execute(
            "INSERT INTO incident_imports(id, at, source, path, sha256, "
            "imported, skipped, merged, note) VALUES(?, ?, 'json', ?, ?, ?, ?, "
            "?, NULL)",
            ("IMP-" + uuid.uuid4().hex[:12],
             at or time.strftime("%Y-%m-%dT%H:%M:%S"), str(path), sha256,
             imported, skipped, merged))
        schema.set_incidents_source(conn, "control.db")
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise
    return source(conn)


def open_incidents(conn, lane=None):
    """Every open incident — the store's rows and its orphans — or a refusal.

    The orphans come from here and only here: the outbound gate, the state
    service, the resume pack, `require_lane` and `require_custody` all list open
    incidents through this call, so an orphan blocks its own lane for every one
    of them with no copy of the rule in any caller. The JSON is read **before**
    the store's one statement (`_look`), so a takeover that races this read
    cannot hide the row from both lists.
    """
    _require_tables(conn)
    schema.require_incidents_source(conn)
    rows, held = _look(conn)
    found = [row for row in held if row.get("status") == "open"]
    found.extend(_orphan_rows(rows, held))
    if lane is not None:
        found = [row for row in found if str(row.get("lane")) == str(lane)]
    return found


def lane_blocked(conn, lane):
    """True when the lane is blocked — any error blocks, none reads as clear."""
    try:
        return bool(open_incidents(conn, lane=lane))
    except (schema.IncidentsUnmigrated, schema.SchemaRefused, StoreUnreadable,
            sqlite3.Error):
        return True


def lane_blocked_path(path, lane):
    """The same question against a store path; a store that will not open blocks."""
    try:
        conn = open_store(path)
    except (schema.SchemaRefused, sqlite3.Error):
        return True
    try:
        return lane_blocked(conn, lane)
    finally:
        conn.close()


def require_lane(conn, lane):
    """Refuse a lane with an open incident, or an incident store not in force."""
    try:
        blocked = open_incidents(conn, lane=lane)
    except (schema.IncidentsUnmigrated, schema.SchemaRefused, StoreUnreadable,
            sqlite3.Error) as exc:
        raise incidents.LaneBlocked(lane, [], reason=str(exc)) from None
    if blocked:
        raise incidents.LaneBlocked(lane, [row["id"] for row in blocked])


def require_custody(conn, lane=None, target=None):
    """Refuse a custody placement for a blocked lane or a tainted artifact."""
    if lane is not None:
        try:
            require_lane(conn, lane)
        except incidents.LaneBlocked as exc:
            raise incidents.CustodyRefused(
                lane, target,
                exc.reason or f"lane blocked by {list(exc.incident_ids)}") from None
    if target is not None:
        try:
            rows = open_incidents(conn)
        except (schema.IncidentsUnmigrated, schema.SchemaRefused,
                StoreUnreadable, sqlite3.Error) as exc:
            raise incidents.CustodyRefused(lane, target, str(exc)) from None
        for row in rows:
            held = row.get("target")
            if held and same_target(held, target):
                raise incidents.CustodyRefused(
                    lane, target,
                    f"the artifact is under open incident {row['id']}")


# ---------------------------------------------------------------------------
# The two writers: inside the caller's transaction, with the ledger's event
# ---------------------------------------------------------------------------

def _ledger():
    """The ledger, imported here so this store stays one store and no second copy."""
    import ledger

    return ledger


def _rules_list(text):
    """A stored `rules` column as the list the callers use (a text value is one)."""
    if text is None:
        return []
    if isinstance(text, list):
        return [str(rule) for rule in text]
    try:
        value = json.loads(text)
    except (TypeError, ValueError):
        return [str(text)]
    return [str(rule) for rule in value] if isinstance(value, list) else [str(value)]


def rules_list(text):
    """The public name: a plain-text `rules` value comes back as a one-item list."""
    return _rules_list(text)


def _merged_rules(stored, wanted):
    """The union the open row holds: a new hit's rule is never lost."""
    out = _rules_list(stored)
    for rule in wanted:
        if rule not in out:
            out.append(rule)
    return sorted(out)


def _append_event(conn, incident_id, action, at, payload):
    """One `incident` event in the caller's transaction, through the ledger."""
    ledger = _ledger()
    handle = ledger.Ledger(conn=conn)
    revision = handle.current_revision(conn, "incident", incident_id)
    handle.append(conn, ifc.Event(
        event_id="incident:%s:%s:%d" % (incident_id, action, revision + 1),
        kind="incident", entity_type="incident", entity_id=str(incident_id),
        at=str(at), payload=payload), revision)


def _open_row(conn, lane, target):
    """The open row this hit belongs to: the exact pair first, then the artifact."""
    row = conn.execute(
        "SELECT * FROM incidents WHERE lane=? AND target=? AND status='open'",
        (str(lane), str(target))).fetchone()
    if row is not None:
        return row
    for candidate in conn.execute(
            "SELECT * FROM incidents WHERE lane=? AND status='open' "
            "ORDER BY opened_at, id", (str(lane),)).fetchall():
        if same_target(candidate["target"], target):
            return candidate
    return None


def open_incident(conn, incident_id, lane, target, rules, session=None,
                  at=None):
    """Record one open incident in the caller's transaction; never doubles it.

    The caller holds `BEGIN IMMEDIATE`: this reads the store, inserts or merges,
    appends the `incident` event and returns the row — it never begins, commits
    or rolls back. An open row on the same (lane, target) is returned rather than
    inserted twice (the frozen unique index is the backstop, and the loser of a
    race reads the winner's row); a second spelling of the same artifact on that
    lane is the same incident, and its `rules` gain the new hit's rather than
    losing them.
    """
    _require_tables(conn)
    schema.require_incidents_source(conn)
    stamp = str(at) if at is not None else _now()
    wanted = _rules_list(rules)
    take_over(conn, at=stamp)
    row = _open_row(conn, lane, target)
    inserted = False
    if row is None:
        values = {"id": str(incident_id), "lane": str(lane), "session": session,
                  "target": str(target), "rules": json.dumps(wanted),
                  "status": "open", "opened_at": stamp, "opened_by": None,
                  "closed_at": None, "close_record": None,
                  "close_source_id": None, "close_channel": None}
        try:
            _insert_incident(conn, values)
        except sqlite3.IntegrityError:
            row = _open_row(conn, lane, target)
            if row is None:
                raise
        else:
            inserted = True
            row = conn.execute("SELECT * FROM incidents WHERE id=?",
                               (str(incident_id),)).fetchone()
    changed = False
    if row is not None:
        merged = _merged_rules(row["rules"], wanted)
        if merged != _rules_list(row["rules"]):
            conn.execute("UPDATE incidents SET rules=? WHERE id=? AND "
                         "status='open'", (json.dumps(merged), row["id"]))
            row = conn.execute("SELECT * FROM incidents WHERE id=?",
                               (row["id"],)).fetchone()
            changed = True
    if inserted or changed:
        # one event for the open, and one more only when a hit's rule changed
        # the row: a repeated scan that adds nothing writes nothing
        _append_event(conn, row["id"], "open", stamp, {
            "incident": row["id"], "lane": row["lane"],
            "target": row["target"], "rules": _rules_list(row["rules"])})
    return dict(row)


def _waiting_on(conn, incident_id):
    """The store row an orphan waits behind, or None when it waits on nothing."""
    rows, held = _look(conn)
    for row in _orphan_rows(rows, held):
        if str(row["id"]) != incident_id:
            continue
        for other in held:
            if other.get("status") == "open" and (
                    str(other["lane"]) == str(row.get("lane"))
                    and same_target(other["target"], row.get("target"))):
                return str(other["id"])
    return None


def _old_id_match(conn, incident_id):
    """The refusal that names the effective id when the caller passed an old one."""
    rows, _held = _look(conn)
    for row in rows:
        key = effective_id(row)
        if key != incident_id and incident_id in (str(row.get("id")),
                                                 str(row.get("hit_id") or "")):
            return ValueError(
                f"incident {incident_id} is the row of {key!r}: a repeat hit has "
                f"its own id, and {key} is the one this row is found and closed "
                f"by; close {key}")
    return None


def _json_row(conn, key):
    """(row, path) for the JSON row whose effective id is `key`, or (None, path)."""
    directory = _control_dir(conn)
    if directory is None:
        return None, None
    path = directory / incidents.STORE_NAME
    for row in json_rows(path):
        if effective_id(row) == key:
            return row, path
    return None, path


def _store_shape(row):
    """A JSON row in the shape the `incidents` table and `_row_dict` hold."""
    closed = row.get("closed") if isinstance(row.get("closed"), dict) else {}
    return {"id": effective_id(row), "lane": str(row.get("lane")),
            "session": row.get("session"), "target": str(row.get("target")),
            "rules": json.dumps(rules_list(row.get("rules"))),
            "status": row.get("status") or "open",
            "opened_at": str(row.get("opened_at")),
            "closed_at": closed.get("at"), "close_record": closed.get("record"),
            "close_source_id": closed.get("source_id"),
            "close_channel": closed.get("channel")}


def incident(conn, incident_id):
    """One stored row by id, or None; the reader a close's recovery asks."""
    _require_tables(conn)
    row = conn.execute("SELECT * FROM incidents WHERE id=?",
                       (str(incident_id),)).fetchone()
    return dict(row) if row is not None else None


def close_incident(conn, incident_id, record, source_id, at=None):
    """Close one open incident in the caller's transaction, once.

    Of two closes at once exactly one wins: the update is one conditional
    statement on `status='open'`, and the loser gets the same `already closed`
    answer as a second close in one process. The close's channel stays
    `possible` (one login), and the event names the source id, never the record.
    """
    _require_tables(conn)
    schema.require_incidents_source(conn)
    stamp = str(at) if at is not None else _now()
    key = str(incident_id)
    take_over(conn, at=stamp)
    row = conn.execute("SELECT * FROM incidents WHERE id=?", (key,)).fetchone()
    if row is None:
        waiting = _waiting_on(conn, key)
        if waiting is not None:
            raise ValueError(
                f"incident {incident_id} waits for {waiting} on the same lane "
                f"and target, which is open in the store; close {waiting} first")
        held, held_path = _json_row(conn, key)
        if held is not None:
            if held.get("status") == "closed":
                closed = held.get("closed") or {}
                if (closed.get("record") == str(record)
                        and closed.get("source_id") == str(source_id)):
                    # this very close, recorded in the JSON before the store came
                    # back and never carried in: it is this close, not a second
                    return _store_shape(held)
                raise ValueError(f"incident {key} is already closed")
            if not _storable(held):
                raise ValueError(
                    f"incident {key} is an open row of {held_path} that this "
                    f"store cannot hold; correct or remove that row in "
                    f"{held_path} — that is the cure — and close it after a "
                    f"writer has taken it over")
            raise ValueError(
                f"incident {key} is open in {held_path} and not taken over yet; "
                f"a writer takes it over before it can be closed")
        match = _old_id_match(conn, key)
        if match is not None:
            raise match
        raise KeyError(f"unknown incident {incident_id!r}")
    if row["status"] == "closed":
        raise ValueError(f"incident {incident_id} is already closed")
    cursor = conn.execute(
        "UPDATE incidents SET status='closed', closed_at=?, close_record=?, "
        "close_source_id=?, close_channel=? WHERE id=? AND status='open'",
        (stamp, str(record), str(source_id), incidents.OWNER_CHANNEL_ASSURANCE,
         key))
    if cursor.rowcount != 1:
        raise ValueError(f"incident {incident_id} is already closed")
    closed = conn.execute("SELECT * FROM incidents WHERE id=?",
                          (key,)).fetchone()
    _append_event(conn, key, "close", stamp, {
        "incident": key, "lane": closed["lane"], "target": closed["target"],
        "source_id": str(source_id)})
    return dict(closed)
