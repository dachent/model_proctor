#!/usr/bin/env python3
"""loop_state — the loop's verbs, its import and its client, on the one store.

S2-P12's lead ruling: the harness has **one store, one queue, one writer, one
snapshot**, and they are the governor's. This module adds nothing of its own to
that list:

  * the **store** is the governor's `control.db` (`paths.get("state")`);
  * the **queue** is the governor's spool (`paths.get("spool")`), consumed by
    `core/state_commands.py` — `LoopHandlers` is what this module gives it, one
    handler per verb, so P01's rules (same id = same answer, other content
    refused, a kill at any point repaired, one bad file stops nobody, a tick of
    at most `TICK_SECONDS`) hold for the loop without a second implementation;
  * the **snapshot** is the one `state_service` writes, with one named part
    (`parts.loop`) that this module's handlers fill in;
  * the **writer** is `StateCommands.take()`, run by `loopctl tick` until S7a's
    governor runs it.

A handler is `handler(conn, ledger, request) -> dict`: it writes its rows and
its ledger event on the connection it is given, inside the unit that also writes
the spool row and the answer, and opens, commits and publishes nothing. An
`InterfaceRefused` it raises is that request's refused answer.

**Which mode, written down.** A loop root is in `files` mode until an explicit
crossing moves it, and the crossing writes the mode down in
`<loop root>/store.json` (the store's path, the import id, the time). Present =
`control.db` mode: every write is a request, every read is the snapshot, no file
is written beside the loop or read as a fallback. Absent = files, byte for byte
as before — and a root that carries `*.imported` files without the marker
refuses by name, because a deleted marker would make a moved loop look unbound
and the gate would open.

**`clear` stays the owner's.** A request whose `actor_role` is not `owner` is
refused (`policy_refused`), and the row records `cleared_by`. One Windows login
is shared, so a direct write to the store is `possible` and is recorded as such
(plan 3.1, R20): a path rule, not a Windows refusal.

Stdlib only, Python 3.10. The governor side imports `ledger` and `state_commands`
lazily, so the client half needs only `state_service`.
"""
import calendar
import hashlib
import json
import os
import re
import sqlite3
import sys
import time
import uuid
from pathlib import Path

_HERE = os.path.dirname(os.path.abspath(__file__))
if _HERE not in sys.path:
    sys.path.insert(0, _HERE)

import interfaces as ifc  # noqa: E402
import state_service  # noqa: E402

INTERFACE = "LoopState"
MODE_FILES = "files"
MODE_CONTROL = "control.db"
STORE_NAME = "control.db"
STORE_MARKER = "store.json"
MARKER_SCHEMA = "bvh.loop-store/1"
ANSWER_WAIT_S = 2.0
#: A writer's reserve is live this long by its file time (rule Q3).
RESERVE_SECONDS = 60
IMPORT_SUFFIX = ".imported"
JOURNAL_TAIL = 200
OWNER = "owner"
GOVERNOR = "governor"
ACTOR_ROLES = (OWNER, GOVERNOR)
SID_SHAPE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
LOCK_MAX_AGE_MS = 180_000

# The verbs this module answers through StateCommands; a closed set, given at
# construction, and every other verb refuses as an unknown verb did before.
HANDLER_VERBS = ("loop_bind", "loop_job0", "loop_clear", "loop_notify",
                 "journal_append")

# journal_entries columns, by the kind of value the record carries.
JOURNAL_TEXT_COLUMNS = ("task_id", "dispatch_id", "agent", "envelope_status",
                        "payload_heartbeat_status", "stage", "sub_stage",
                        "counters", "payload_ts", "lane", "action", "reason",
                        "for_dispatch_id", "orphaned_dispatch_id",
                        "child_session_id", "child_home", "kill_evidence",
                        "kill_authority", "imported_from", "imported_sha256",
                        "payload", "raw")
JOURNAL_INT_COLUMNS = ("dispatch_seq", "heartbeats", "payload_heartbeats",
                       "payload_seq", "payload_pid", "beat", "reinit_count",
                       "exit_code", "runner_pid", "line")
JOURNAL_REAL_COLUMNS = ("duration_seconds", "age_seconds", "timeout_s")
JOURNAL_FLAG_COLUMNS = ("detached", "reinit")
# The file's own word for a column that names it differently (the runner writes
# "exit"; the column is exit_code).
JOURNAL_ALIASES = {"exit": "exit_code", "trigger": "trigger_name"}
JOURNAL_KINDS = {"task_init": "state", "dispatch_open": "state",
                 "dispatch_finished": "state", "dispatch_ack": "decision",
                 "dispatch_orphaned": "decision",
                 "dispatch_termination_requested": "decision",
                 "journal_line_unparseable": "note"}
# installed.json -> loop_state. The schema test asserts every key has a column.
INSTALLED_COLUMNS = ("version", "header", "session_id", "workspace", "state_dir",
                     "cron_expr", "cadence_minutes", "fire_budget_s",
                     "job0_max_age_ms", "prompt_sha256", "template_sha256",
                     "spec_sha256", "prompt_bytes", "prompt_lines", "jobs",
                     "outcomes", "drift_guard_scope", "toast_delivery",
                     "bound_at", "spec")
INSTALLED_JSON_COLUMNS = ("jobs", "outcomes", "spec")
INSTALLED_NUMERIC_COLUMNS = ("version", "cadence_minutes", "fire_budget_s",
                             "job0_max_age_ms", "prompt_bytes", "prompt_lines",
                             "bound_at")
# job0/last_run.json -> loop_state, as docs/steps/S2.md's schema test names it.
JOB0_COLUMNS = {"finished_at": "finished_at", "verdict": "job0_verdict",
                "reason": "job0_reason", "stop_keys": "stop_keys",
                "journal": "job0_journal",
                "summary_sha256": "job0_summary_sha256",
                "wire_bytes": "job0_wire_bytes", "findings": "job0_findings",
                "job0_max_age_ms": "job0_max_age_ms", "wires": "job0_wires",
                "stops": "job0_stops", "session_id": "session_id"}
JOB0_JSON_COLUMNS = ("stop_keys", "job0_wires")
VERDICTS = ("ESCALATED", "NOMINAL", "UNKNOWN", "LOCKED", "DRIFT")
UNKNOWN_VERDICTS = ("UNKNOWN", "LOCKED", "DRIFT")
LOOP_STATE = "bound"


def utc_now(at=None):
    """Every row this module stamps itself is UTC, as the stores are."""
    return str(at) if at is not None else time.strftime("%Y-%m-%dT%H:%M:%S",
                                                        time.gmtime())


def now_ms():
    return int(time.time() * 1000)


def _newest_order(folder, skip=None):
    """The newest number in one session folder: requests and live reserves.

    `skip` leaves one name out — the caller's own reserve, so that the listing
    after taking it shows only what other writers have (rule 1).
    """
    best = 0
    try:
        names = [one.name for one in Path(folder).iterdir()]
    except OSError:
        return 0
    for name in names:
        if skip is not None and name == skip:
            continue
        if name.startswith("req-"):
            part = name[4:].split("-", 1)[0]
        elif name.startswith(".reserve-"):
            part = name[9:].split("-", 1)[0]
        else:
            continue
        if part.isdigit():
            best = max(best, int(part))
    return best


def _order_of(request):
    """The number the writer gave the request: its place in the written order.

    Rule 1 makes the request id start with that number; a hand-built id falls
    back to its digits, and an id with none is order 0 (the first).
    """
    rid = str(getattr(request, "request_id", "") or "")
    prefix = rid.split("-", 1)[0]
    if prefix.isdigit():
        return int(prefix)
    digits = "".join(ch for ch in rid if ch.isdigit())
    return int(digits) if digits else 0


def _written_ms(request):
    """When the writer wrote the request, in ms; None when it cannot be read.

    The request's own `requested_at` is the only time that belongs to the
    record — the tick's clock is the governor's, and a decision may not depend
    on when the tick came.
    """
    text = str(getattr(request, "requested_at", "") or "")[:19]
    if len(text) != 19:
        return None
    try:
        return int(calendar.timegm(time.strptime(text, "%Y-%m-%dT%H:%M:%S"))
                   * 1000)
    except (ValueError, TypeError):
        return None


def _refuse(call, code, detail=None):
    raise ifc.InterfaceRefused(INTERFACE, call, code, detail)


def _paths():
    try:
        import paths
    except ImportError:
        return None
    return paths


def default_store_path():
    """`<paths "state">/control.db` — the one store, the governor's."""
    module = _paths()
    if module is None:
        _refuse("open", ifc.SCHEMA_REFUSED,
                "core/paths.py is the source of the store path and it cannot "
                "be imported")
    return Path(module.get("state")) / STORE_NAME


def _spool_root(db):
    """The one queue: `paths "spool"` for the governor's store, else beside it."""
    module = _paths()
    db = Path(db)
    if module is not None:
        try:
            if os.path.normcase(str(db.parent)) == os.path.normcase(
                    str(Path(module.get("state")))):
                return Path(module.get("spool"))
        except KeyError:
            pass
    return db.parent / "spool"


class Store:
    """Where a loop root's state lives, and which mode it is in."""

    def __init__(self, mode, loop_root, db=None):
        self.mode = mode
        self.loop_root = Path(loop_root)
        self.db = Path(db) if db is not None else None

    def __repr__(self):
        return f"Store(mode={self.mode!r}, loop_root={str(self.loop_root)!r})"

    @property
    def state_root(self):
        if self.mode != MODE_CONTROL:
            _refuse("snapshot", ifc.SCHEMA_REFUSED,
                    f"{self.loop_root} has not been moved to a store")
        return self.db.parent

    @property
    def snapshot(self):
        return state_service.snapshot_path(self.state_root)

    @property
    def spool(self):
        if self.mode != MODE_CONTROL:
            _refuse("submit", ifc.SCHEMA_REFUSED,
                    f"{self.loop_root} has not been moved to a store")
        return _spool_root(self.db)

    def require_control(self, call):
        if self.mode != MODE_CONTROL:
            _refuse(call, ifc.SCHEMA_REFUSED,
                    f"{self.loop_root} is in files mode: no store to write")


def marker_path(loop_root):
    return Path(loop_root) / STORE_MARKER


def read_marker(loop_root):
    """The mode the import wrote down, or None when there is none.

    A marker with a missing or wrong-typed field is a named refusal: a mode
    that cannot be read completely is never treated as files (review B7).
    """
    path = marker_path(loop_root)
    if not path.is_file():
        return None
    try:
        body = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, UnicodeDecodeError) as exc:
        _refuse("mode", ifc.SCHEMA_REFUSED,
                f"{path} cannot be read ({type(exc).__name__}); the mode is "
                f"unknown, which is never files")
    if not isinstance(body, dict):
        _refuse("mode", ifc.SCHEMA_REFUSED,
                f"{path} is not a store marker: it is not an object")
    for name in ("schema", "store", "import_id"):
        value = body.get(name)
        if not isinstance(value, str) or not value:
            _refuse("mode", ifc.SCHEMA_REFUSED,
                    f"{path} is not a store marker: the field {name!r} is "
                    f"missing or not text")
    if body["schema"] != MARKER_SCHEMA:
        _refuse("mode", ifc.SCHEMA_REFUSED,
                f"{path} has schema {body['schema']!r}, not {MARKER_SCHEMA!r}")
    return body


def _moved_files(loop_root):
    """The files an import renamed, so a deleted marker cannot read as files."""
    root = Path(loop_root)
    found = []
    for pattern in ("*/*" + IMPORT_SUFFIX, "*/job0/*" + IMPORT_SUFFIX):
        try:
            found.extend(str(one) for one in root.glob(pattern))
        except OSError:
            continue
    return sorted(found)


def store_for(loop_root, *, control_db=None):
    """The store a loop root uses: the marker decides, never a file that exists.

    A named store (`control_db`) is an explicit crossing; it must exist, or the
    call refuses. Without one the marker decides:
    it names the store, and a store that is not there refuses rather than falling
    back to the files. A root with renamed files and no marker refuses by name.
    """
    root = Path(loop_root).expanduser()
    # the mode is the marker's alone (review B9); a store is named by a caller
    # that has no loop root (the runner passes its own binding explicitly), and
    # the environment never switches a files root
    named = control_db
    if named:
        path = Path(named).expanduser()
        if not path.exists():
            _refuse("open", ifc.SCHEMA_REFUSED,
                    f"the named store {path} does not exist; it is never read "
                    f"as 'no store'")
        return Store(MODE_CONTROL, root, path)
    marker = read_marker(root)
    if marker is None:
        moved = _moved_files(root)
        if moved:
            _refuse("mode", ifc.SCHEMA_REFUSED,
                    f"{len(moved)} file(s) under {root} were imported and "
                    f"{marker_path(root)} is gone (first: {moved[0]}); a moved "
                    f"loop never reads as files — restore the marker or move "
                    f"the import back by hand")
        return Store(MODE_FILES, root, None)
    path = Path(marker["store"]).expanduser()
    if not path.exists():
        _refuse("open", ifc.SCHEMA_REFUSED,
                f"{marker_path(root)} names the store {path} and it is not "
                f"there: put it back or restore a backup; the original files "
                f"are the *{IMPORT_SUFFIX} beside it")
    return Store(MODE_CONTROL, root, path)


def mode_of(loop_root, *, control_db=None):
    return store_for(loop_root, control_db=control_db).mode


def write_marker(loop_root, db, import_id, at=None, loopctl=None):
    """Write the mode down, atomically, before any file is renamed.

    `loopctl` is the full path of the tool that did the crossing: a stale board
    tells the reader the exact command that can tick it (review B7).
    """
    body = {"schema": MARKER_SCHEMA, "store": str(Path(db)),
            "import_id": str(import_id), "at": utc_now(at),
            "loopctl": str(loopctl) if loopctl else ""}
    # the frozen module's one atomic writer (temp + fsync + rename); the mode
    # must never be a half-written file
    state_service._atomic_write(marker_path(loop_root),
                                json.dumps(body, indent=2, sort_keys=True) + "\n",
                                call="mode")
    return body


def sid_for(text):
    """The spool folder of one loop or journal: an identifier, stable, short."""
    text = str(text)
    digest = hashlib.sha256(text.encode("utf-8", "replace")).hexdigest()[:8]
    stem = re.sub(r"[^A-Za-z0-9._-]+", "-", text.strip())[-40:]
    stem = stem.lstrip(".-_") or "x"
    return (stem + "-" + digest)[:64]


def loop_id_of(state_dir):
    return str(Path(state_dir).expanduser().resolve())


def state_hash(document):
    blob = json.dumps(document, sort_keys=True, default=str).encode("utf-8")
    return hashlib.sha256(blob).hexdigest()


def _json_text(value):
    if value is None:
        return None
    return json.dumps(value, sort_keys=True, default=str)


def _as_list(value):
    if value is None:
        return []
    if isinstance(value, (list, tuple)):
        return list(value)
    if isinstance(value, str):
        try:
            parsed = json.loads(value)
        except ValueError:
            return []
        return list(parsed) if isinstance(parsed, list) else []
    return []


def _storable(value):
    if value is None:
        return None
    try:
        text = value if isinstance(value, str) else str(value)
        text.encode("utf-8")
    except (UnicodeEncodeError, Exception):  # noqa: B014 - nothing storable
        return None
    return text


def _busy(exc):
    text = str(exc).lower()
    return "locked" in text or "busy" in text


def _event_id(seed):
    """One stable id per (session, request, verb): a repeat is a duplicate."""
    return "loop-" + hashlib.sha256(seed.encode("utf-8")).hexdigest()[:32]


def _journal_kind(event, record):
    """The ledger kind one journal line carries: a refused act is a refusal."""
    if event in JOURNAL_KINDS:
        return JOURNAL_KINDS[event]
    if event == "decision":
        code = record.get("exit", record.get("exit_code"))
        return "refusal" if code not in (None, 0) else "decision"
    return "note"


def _decide(row, cleared, at_ms):
    """(allowed, reason) for one loop row; the words loopctl has always used."""
    if row is None or row["finished_at"] is None:
        return False, "job0_never_ran"
    finished = row["finished_at"]
    if not isinstance(finished, (int, float)) or isinstance(finished, bool):
        return False, "job0_unreadable:no_finished_at"
    max_age = _int_or(row["job0_max_age_ms"], 600_000) or 600_000
    age = at_ms - finished
    if age > max_age:
        return False, f"job0_stale:age={age}ms>max={max_age}ms"
    verdict = row["job0_verdict"]
    if verdict in UNKNOWN_VERDICTS:
        return False, (f"job0_{str(verdict).lower()}:"
                       f"{row['job0_reason'] or 'no_reason'}")
    keys = [key for key in _as_list(row["stop_keys"]) if key]
    unresolved = sorted({key for key in keys if key not in set(cleared or ())})
    if unresolved:
        return False, ("stops_unresolved:%d:%s"
                       % (len(unresolved), ",".join(unresolved[:3])))
    resolved = len(keys) - len(unresolved)
    return True, ("ok:stops_cleared=%d" % resolved) if resolved else "ok"


def _reason_head(reason):
    """The class of an advancement reason: the words before the first colon."""
    return str(reason).split(":", 1)[0]


def _stale_job0(row, at_ms):
    if row is None or not isinstance(row["finished_at"], (int, float)):
        return True
    max_age = _int_or(row["job0_max_age_ms"], 600_000) or 600_000
    return at_ms - row["finished_at"] > max_age


def _loads(text):
    if not text:
        return None
    try:
        return json.loads(text)
    except ValueError:
        return None


def _parse_json(raw, path, call):
    try:
        return json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as exc:
        _refuse(call, ifc.REQUEST_INVALID,
                f"{path} is not JSON: {type(exc).__name__}")


def _journal_view_row(row):
    out = {name: value for name, value in row.items()
           if name not in ("payload", "raw") and value is not None}
    payload = _loads(row.get("payload"))
    if payload:
        out["payload"] = payload
    return out


class LoopHandlers:
    """The loop's verbs, applied inside `StateCommands`' own unit.

    Build it once per governor and hand `mapping()` and `snapshot_part` to
    `StateCommands(..., handlers=..., snapshot_parts={"loop": ...})`.
    """

    def __init__(self, clock=None):
        self._clock = clock or utc_now

    def mapping(self):
        return {verb: getattr(self, verb) for verb in HANDLER_VERBS}

    def snapshot_part(self, conn):
        """One named part of the board: the loops, their journals, a restore."""
        return {"loops": self._loops(conn), "journals": self._journals(conn),
                "unaccepted_restore": restore_block(conn=conn)}

    # -- the verbs ---------------------------------------------------------
    def loop_bind(self, conn, ledger, request):
        payload = self._payload(request)
        installed = payload.get("installed")
        if not isinstance(installed, dict):
            _refuse("loop_bind", ifc.REQUEST_INVALID,
                    "the payload carries the installed document")
        loop_id = self._loop_id(payload, "loop_bind")
        session = installed.get("session_id")
        if not isinstance(session, str) or not session.strip():
            _refuse("loop_bind", ifc.REQUEST_INVALID,
                    "the installed document names no session_id")
        self._expected(payload, "loop_bind")          # a whole number, if given
        row = self._row(conn, loop_id)
        current = int(row["revision"] or 0) if row is not None else 0
        order = _order_of(request)
        # RULE Q (review B1): a bind is compared with the last BIND of its
        # folder, never with a run's number; only a writer that came back after
        # its reserve expired is superseded, and the row it would write is the
        # older one.
        last_bind = self._last_bind(conn, request.sid)
        superseded = bool(last_bind and order <= last_bind)
        if superseded:
            self._append(conn, ledger, request, "bind", "state", "loop",
                         loop_id, {"verb": "loop_bind", "order": order,
                                   "applied": False, "superseded": True})
            return {"verb": "loop_bind", "loop_id": loop_id,
                    "revision": current, "applied": False,
                    "superseded": True, "unnamed": []}
        unnamed = sorted(set(installed) - set(INSTALLED_COLUMNS))
        spec_hash = installed.get("spec_sha256") or state_hash(
            installed.get("spec") if isinstance(installed.get("spec"), dict)
            else {})
        self._append(conn, ledger, request, "bind", "state", "loop", loop_id,
                     {"verb": "loop_bind", "session_id": session,
                      "spec_hash": spec_hash, "unnamed": unnamed})
        columns, values = {}, {}
        for name in INSTALLED_COLUMNS:
            if name not in installed:
                continue
            value = installed[name]
            columns[name] = _json_text(value) if name in INSTALLED_JSON_COLUMNS \
                else value
        columns.update({"loop_id": loop_id, "session_id": session,
                        "spec_hash": spec_hash,
                        "spec_path": payload.get("spec_path"),
                        "state": LOOP_STATE, "revision": current + 1,
                        "job_seq": order,
                        "updated_at": utc_now(self._clock())})
        row = self._row(conn, loop_id)
        if row is None:
            names = ", ".join(columns)
            marks = ", ".join("?" for _ in columns)
            conn.execute(f"INSERT INTO loop_state({names}) VALUES({marks})",
                         tuple(columns.values()))
        else:
            for name in ("job0_verdict", "job0_reason", "job0_summary_sha256",
                         "job0_journal", "job0_wire_bytes", "job0_findings",
                         "job0_wires", "job0_stops", "stop_keys",
                         "finished_at"):
                columns.setdefault(name, row[name])
            assignments = ", ".join("%s=?" % name for name in columns)
            conn.execute(f"UPDATE loop_state SET {assignments} WHERE loop_id=?",
                         tuple(columns.values()) + (loop_id,))
        self._jobs(conn, loop_id, installed.get("jobs") or [])
        self._gate(conn, loop_id)
        return {"verb": "loop_bind", "loop_id": loop_id, "applied": True,
                "revision": current + 1, "unnamed": unnamed}

    def loop_job0(self, conn, ledger, request):
        payload = self._payload(request)
        run = payload.get("run")
        if not isinstance(run, dict):
            _refuse("loop_job0", ifc.REQUEST_INVALID,
                    "the payload carries the job0 run record")
        loop_id = self._loop_id(payload, "loop_job0")
        row = self._row(conn, loop_id)
        if row is None:
            _refuse("loop_job0", ifc.REQUEST_INVALID,
                    f"loop {loop_id} is not bound in this store")
        # STRICT ORDER (the ruling): the store does what files mode does, in
        # the order the requests were written; the last written run is the
        # record. The number is the request id's; an older one never overwrites
        # (journalled and answered "superseded") — except that a superseded run
        # with stops still adds its keys.
        verdict = _storable(run.get("verdict"))
        current = int(row["revision"] or 0)
        keys = [key for key in _as_list(run.get("stop_keys")) if key]
        order = _order_of(request)
        last_order = int(row["job_seq"] or 0)
        if last_order and order <= last_order:
            if keys:
                merged = sorted(set(_as_list(row["stop_keys"])) | set(keys))
                conn.execute("UPDATE loop_state SET stop_keys=?, updated_at=? "
                             "WHERE loop_id=?",
                             (_json_text(merged), utc_now(self._clock()),
                              loop_id))
                self._gate(conn, loop_id)
            self._append(conn, ledger, request, "job0", "decision", "loop",
                         loop_id, {"verb": "loop_job0", "verdict": verdict,
                                   "stop_keys": keys, "order": order,
                                   "applied": False, "superseded": True})
            return {"verb": "loop_job0", "loop_id": loop_id,
                    "revision": current, "applied": False,
                    "superseded": True, "unnamed": [], "new": 0}
        finished = run.get("finished_at")
        written = _written_ms(request)
        if isinstance(finished, bool) or not isinstance(finished, (int, float)):
            stamp = now_ms()              # no stamp: the age is "now"
        elif written is not None:
            # a stamp later than the moment the writer wrote the request is
            # clamped to that moment, never to the tick: a governor that ran
            # later must not make the same record read older (round r8, T1b)
            stamp = int(min(finished, written + 1000))
        else:
            stamp = int(min(finished, now_ms()))   # no write time: this tick
        self._append(conn, ledger, request, "job0", "decision", "loop", loop_id,
                     {"verb": "loop_job0", "verdict": verdict,
                      "stops": run.get("stops"), "stop_keys": keys,
                      "order": order, "applied": True})
        columns, unknown = {}, []
        for name, value in run.items():
            column = JOB0_COLUMNS.get(name)
            if column is None:
                unknown.append(name)
                continue
            if column in ("session_id", "job0_max_age_ms"):
                unknown.append(name)          # the binding's, never the run's
                continue
            if column in JOB0_JSON_COLUMNS:
                value = _json_text(value)
            columns[column] = value
        columns["stop_keys"] = _json_text(keys)
        columns["job0_stops"] = len(keys)
        columns["finished_at"] = stamp
        columns["job_seq"] = order
        columns["updated_at"] = utc_now(self._clock())
        columns["state"] = "drifted" if verdict == "DRIFT" else LOOP_STATE
        assignments = ", ".join("%s=?" % name for name in columns)
        conn.execute(f"UPDATE loop_state SET {assignments} WHERE loop_id=?",
                     tuple(columns.values()) + (loop_id,))
        new = self._deliver(conn, loop_id, payload.get("deliver"), stamp)
        conn.execute("UPDATE loop_jobs SET state=?, outcome=?, reason=?, at=? "
                     "WHERE loop_id=? AND job_no=0",
                     ("failed" if verdict in UNKNOWN_VERDICTS else "done",
                      verdict if verdict in VERDICTS else None,
                      _storable(run.get("reason")),
                      utc_now(self._clock()), loop_id))
        self._gate(conn, loop_id)
        return {"verb": "loop_job0", "loop_id": loop_id,
                "revision": current, "applied": True,
                "unnamed": sorted(unknown), "new": new}

    def loop_clear(self, conn, ledger, request):
        payload = self._payload(request)
        role = self._role(payload)
        if role != OWNER:
            _refuse("loop_clear", ifc.POLICY_REFUSED,
                    "a clear is the owner's: a worker never clears its own "
                    "finding")
        loop_id = self._loop_id(payload, "loop_clear")
        key = _storable(payload.get("key"))
        if not key:
            _refuse("loop_clear", ifc.ARGUMENT_MISSING,
                    "a clear names the finding key it clears")
        reason = _storable(payload.get("reason")) or ""
        row = self._row(conn, loop_id)
        if row is None:
            _refuse("loop_clear", ifc.REQUEST_INVALID,
                    f"loop {loop_id} is not bound in this store")
        self._expected(payload, "loop_clear")        # a whole number, if given
        current = int(row["revision"] or 0) if row is not None else 0
        order = _order_of(request)
        # a clear applies whatever its number (rule Q, review B1)
        known = {one["key"] for one in conn.execute(
            "SELECT DISTINCT key FROM loop_findings WHERE loop_id=?",
            (loop_id,))}
        known.update(_as_list(row["stop_keys"]))
        if key not in known:
            # not an error: a clear must name something that was delivered
            return {"verb": "loop_clear", "cleared": False,
                    "detail": "key is not a delivered or pending finding; a "
                              "clear must name something that was actually "
                              "delivered", "revision": current}
        self._append(conn, ledger, request, "clear", "decision", "loop",
                     loop_id, {"verb": "loop_clear", "key": key, "by": role,
                               "reason": reason})
        counts = self._cleared_keys(conn, loop_id)
        count = counts.get(key, 0) + 1
        at_ms = payload.get("at")
        if isinstance(at_ms, bool) or not isinstance(at_ms, int):
            at_ms = now_ms()
        finding_id = "F-" + hashlib.sha256(
            ("%s|cleared|%s|%d" % (loop_id, key, count)).encode("utf-8")
        ).hexdigest()[:24]
        conn.execute(
            "INSERT INTO loop_findings(id, loop_id, kind, key, at, cleared_at, "
            "cleared_by, reason, clear_count) VALUES(?, ?, 'cleared', ?, ?, ?, "
            "?, ?, ?)",
            (finding_id, loop_id, key, at_ms, at_ms, role, reason, count))
        conn.execute("UPDATE loop_state SET revision=?, job_seq=?, updated_at=? "
                     "WHERE loop_id=?",
                     (current + 1, order, utc_now(self._clock()), loop_id))
        self._gate(conn, loop_id)
        return {"verb": "loop_clear", "loop_id": loop_id, "cleared": True,
                "key": key, "clear_count": count, "finding_id": finding_id,
                "revision": current + 1}

    def loop_notify(self, conn, ledger, request):
        payload = self._payload(request)
        loop_id = self._loop_id(payload, "loop_notify")
        findings = payload.get("findings")
        if not isinstance(findings, list):
            _refuse("loop_notify", ifc.REQUEST_INVALID,
                    "the payload carries the findings it delivered")
        repeat_ms = int(payload.get("repeat_ms") or 0)
        at = payload.get("at")
        at = int(at) if isinstance(at, int) and not isinstance(at, bool) else None
        row = self._row(conn, loop_id)
        if row is None:
            _refuse("loop_notify", ifc.REQUEST_INVALID,
                    f"loop {loop_id} is not bound in this store")
        current = int(row["revision"] or 0)
        last = {}
        for one in conn.execute("SELECT key, at FROM loop_findings WHERE "
                                "loop_id=? AND kind='toast'", (loop_id,)):
            if one["at"] is not None:
                last[one["key"]] = max(int(one["at"]), last.get(one["key"], -1))
        toasted, recent = [], []
        self._append(conn, ledger, request, "notify", "note", "loop", loop_id,
                     {"verb": "loop_notify",
                      "findings": [_storable(one.get("key")) for one in findings
                                   if isinstance(one, dict)]})
        for finding in findings:
            if not isinstance(finding, dict):
                continue
            key = _storable(finding.get("key"))
            if not key:
                continue
            if at is not None and key in last and repeat_ms and \
                    at - last[key] < repeat_ms:
                recent.append(key)
                continue
            finding_id = "F-" + hashlib.sha256(
                ("%s|toast|%s|%s" % (loop_id, key, at)).encode("utf-8")
            ).hexdigest()[:24]
            conn.execute(
                "INSERT INTO loop_findings(id, loop_id, kind, key, at, channel,"
                " toast, session_id, cwd, title, body) VALUES(?, ?, 'toast', ?,"
                " ?, ?, ?, ?, ?, ?, ?)",
                (finding_id, loop_id, key, at,
                 _storable(finding.get("channel")), "shown",
                 _storable(payload.get("session_id")),
                 _storable(payload.get("cwd")),
                 _storable(finding.get("title")),
                 _storable(finding.get("body"))))
            toasted.append(key)
        conn.execute("UPDATE loop_state SET updated_at=? WHERE loop_id=?",
                     (utc_now(self._clock()), loop_id))
        self._gate(conn, loop_id)
        return {"verb": "loop_notify", "loop_id": loop_id, "toasted": toasted,
                "silent": recent, "revision": current}

    def journal_append(self, conn, ledger, request):
        payload = self._payload(request)
        return self.append_journal(conn, ledger, request, payload)

    def append_journal(self, conn, ledger, request, payload):
        source = payload.get("source")
        if source not in ("runner", "loop", "gate"):
            _refuse("journal_append", ifc.REQUEST_INVALID,
                    f"{source!r} is not a journal source")
        journal_id = _storable(payload.get("journal_id"))
        if not journal_id:
            _refuse("journal_append", ifc.REQUEST_INVALID,
                    "a journal line names its journal")
        record = payload.get("record")
        if not isinstance(record, dict):
            _refuse("journal_append", ifc.REQUEST_INVALID,
                    "the payload carries one journal record")
        seq = record.get("journal_seq", payload.get("seq"))
        event = record.get("event") or "note"
        if seq is None:
            # "the next line": the store assigns it inside this unit, so two
            # lines spooled between ticks cannot collide.
            row = conn.execute("SELECT MAX(seq) FROM journal_entries WHERE "
                               "source=? AND journal_id=?",
                               (source, journal_id)).fetchone()
            seq = (int(row[0]) + 1) if row is not None and row[0] is not None \
                else 0
        if isinstance(seq, bool) or not isinstance(seq, int) or seq < 0:
            _refuse("journal_append", ifc.REQUEST_INVALID,
                    "a journal record carries its whole-number seq")
        # no pre-check: `UNIQUE(source, journal_id, seq)` is the one guard, and
        # the state service turns its violation into the same DUPLICATE_EVENT
        # answer a pre-check gave (review: one mechanism, not two).
        current = ledger.current_revision(conn, "journal", journal_id)
        self._append(conn, ledger, request, f"journal:{seq}",
                     _journal_kind(event, record), "journal", journal_id,
                     {"source": source, "event": event, "seq": seq,
                      "at": record.get("at")})
        columns, unknown = {}, []
        for name, value in record.items():
            if name in ("journal_seq", "event"):
                continue
            name = JOURNAL_ALIASES.get(name, name)
            if name in JOURNAL_TEXT_COLUMNS:
                columns[name] = _json_text(value) if isinstance(
                    value, (dict, list)) else _storable(value)
            elif name in JOURNAL_INT_COLUMNS:
                columns[name] = value if isinstance(value, int) and not \
                    isinstance(value, bool) else None
            elif name in JOURNAL_REAL_COLUMNS:
                columns[name] = value if isinstance(value, (int, float)) and \
                    not isinstance(value, bool) else None
            elif name in JOURNAL_FLAG_COLUMNS:
                columns[name] = 1 if value is True else (0 if value is False
                                                         else None)
            elif name == "at":
                columns["at"] = _storable(value) or utc_now(self._clock())
            else:
                unknown.append(name)
        if not columns.get("at"):
            columns["at"] = utc_now(self._clock())
        if unknown:
            columns["payload"] = _json_text(
                {name: record[name] for name in unknown})
        row_id = "J-" + hashlib.sha256(
            ("%s|%s|%d" % (source, journal_id, seq)).encode("utf-8")
        ).hexdigest()[:24]
        columns.update({"id": row_id, "source": source,
                        "journal_id": journal_id, "seq": seq, "event": event})
        names = ", ".join(columns)
        marks = ", ".join("?" for _ in columns)
        conn.execute(f"INSERT INTO journal_entries({names}) VALUES({marks})",
                     tuple(columns.values()))
        return {"verb": "journal_append", "id": row_id, "seq": seq,
                "source": source, "journal_id": journal_id,
                "revision": current + 1, "unnamed": sorted(unknown)}

    # -- the pieces --------------------------------------------------------
    def _payload(self, request):
        payload = request.payload
        if not isinstance(payload, dict):
            _refuse("apply", ifc.REQUEST_INVALID, "the payload is an object")
        self._role(payload)
        return payload

    @staticmethod
    def _role(payload):
        role = payload.get("actor_role") or GOVERNOR
        if role not in ACTOR_ROLES:
            _refuse("apply", ifc.POLICY_REFUSED,
                    f"{role!r} may not write the loop's state; only the owner "
                    f"or the governor")
        return role

    @staticmethod
    def _loop_id(payload, call):
        loop_id = payload.get("loop_id")
        if not isinstance(loop_id, str) or not loop_id.strip():
            _refuse(call, ifc.REQUEST_INVALID, "the payload names no loop_id")
        return loop_id

    @staticmethod
    def _expected(payload, call):
        value = payload.get("expected_revision", 0)
        if isinstance(value, bool) or not isinstance(value, int) or value < 0:
            _refuse(call, ifc.REQUEST_INVALID,
                    "expected_revision is a whole number a store can hold")
        return value

    def _last_bind(self, conn, sid):
        """The newest number applied in this folder by a bind (rule Q)."""
        try:
            rows = conn.execute(
                "SELECT request_id FROM spool_requests WHERE sid=? AND "
                "verb='loop_bind' AND state<>'received'",
                (sid,)).fetchall()
        except sqlite3.Error:
            return 0
        return max((_rid_order(row[0]) for row in rows), default=0)

    @staticmethod
    def _order_guard(row, request):
        """(current revision, order, superseded) for one edit, in written order.

        The strict-order ruling: the last written request wins, as the last
        written file does. A request whose number is not after the row's last
        applied one is superseded — journalled and answered, never applied.
        """
        current = int(row["revision"] or 0) if row is not None else 0
        last = int(row["job_seq"] or 0) if row is not None else 0
        order = _order_of(request)
        return current, order, bool(last and order <= last)

    @staticmethod
    def _append(conn, ledger, request, suffix, kind, entity_type, entity_id,
                payload):
        """One ledger event on this unit's connection.

        The ledger's own revision is read here, inside the one writer's unit, so
        the append never depends on a revision a caller computed earlier. The
        loop's bind/clear register is the row's `revision`, not this one: a fact
        (job0, notify) may grow the events without moving the register that
        edits compare with (review R7).
        """
        role = request.payload.get("actor_role") or GOVERNOR
        event = ifc.Event(
            event_id=_event_id(f"{request.sid}:{request.request_id}:{suffix}"),
            kind=kind, entity_type=entity_type, entity_id=entity_id,
            at=utc_now(), actor=role, actor_role=role,
            register_revision=request.register_revision, payload=payload)
        ledger.append(conn, event,
                      ledger.current_revision(conn, entity_type, entity_id))

    @staticmethod
    def _row(conn, loop_id):
        return conn.execute("SELECT * FROM loop_state WHERE loop_id=?",
                            (loop_id,)).fetchone()

    def _jobs(self, conn, loop_id, jobs):
        known = {int(row["job_no"]) for row in conn.execute(
            "SELECT job_no FROM loop_jobs WHERE loop_id=?", (loop_id,))}
        wanted = set()
        for position, job in enumerate(jobs):
            if not isinstance(job, dict):
                continue
            number = job.get("job_no", job.get("index", position))
            if isinstance(number, bool) or not isinstance(number, int):
                number = position
            name = _storable(job.get("name") or job.get("key")
                             or job.get("title")) or f"job{number}"
            wanted.add(number)
            if number in known:
                conn.execute("UPDATE loop_jobs SET name=? WHERE loop_id=? AND "
                             "job_no=?", (name, loop_id, number))
            else:
                conn.execute("INSERT INTO loop_jobs(loop_id, job_no, name, "
                             "state) VALUES(?, ?, ?, 'pending')",
                             (loop_id, number, name))
        for number in sorted(known - wanted):
            conn.execute("DELETE FROM loop_jobs WHERE loop_id=? AND job_no=?",
                         (loop_id, number))

    def _cleared_keys(self, conn, loop_id):
        kept = {}
        for row in conn.execute(
                "SELECT key, clear_count FROM loop_findings WHERE loop_id=? AND "
                "kind='cleared'", (loop_id,)):
            kept[row["key"]] = max(int(row["clear_count"] or 0),
                                   kept.get(row["key"], 0))
        return kept

    def _deliver(self, conn, loop_id, findings, first_seen):
        """The tick's escalation keys as delivered rows; a repeat is not new."""
        if not isinstance(findings, list):
            return 0
        known = {one["key"] for one in conn.execute(
            "SELECT DISTINCT key FROM loop_findings WHERE loop_id=? AND "
            "kind='delivered'", (loop_id,))}
        when = first_seen if isinstance(first_seen, int) and not isinstance(
            first_seen, bool) else now_ms()
        new = 0
        for finding in findings:
            if not isinstance(finding, dict):
                continue
            key = _storable(finding.get("key"))
            if not key or key in known:
                continue
            known.add(key)
            new += 1
            finding_id = "F-" + hashlib.sha256(
                ("%s|delivered|%s" % (loop_id, key)).encode("utf-8")
            ).hexdigest()[:24]
            conn.execute(
                "INSERT INTO loop_findings(id, loop_id, kind, key, first_seen, "
                "severity, trigger_name, wire) VALUES(?, ?, 'delivered', ?, ?, "
                "?, ?, ?)",
                (finding_id, loop_id, key, when,
                 _storable(finding.get("severity")),
                 _storable(finding.get("trigger")),
                 _storable(finding.get("wire"))))
        return new

    def _gate(self, conn, loop_id):
        """Rewrite the one gate row from the state just written, same unit."""
        row = self._row(conn, loop_id)
        cleared = set(self._cleared_keys(conn, loop_id))
        at_ms = now_ms()
        allowed, reason = _decide(row, cleared, at_ms)
        keys = _as_list(row["stop_keys"]) if row is not None else []
        unresolved = sorted({k for k in keys if k and k not in cleared})
        stuck = _stale_job0(row, at_ms)
        existing = conn.execute("SELECT revision FROM advancement_gate WHERE "
                                "loop_id=?", (loop_id,)).fetchone()
        revision = (int(existing["revision"]) + 1) if existing is not None else 1
        values = (1 if unresolved else 0, 1 if stuck else 0,
                  utc_now(self._clock()), 1 if allowed else 0, reason, revision)
        if existing is None:
            conn.execute(
                "INSERT INTO advancement_gate(loop_id, stop_unresolved, "
                "job0_stale, last_decision_at, allowed, reason, revision) "
                "VALUES(?, ?, ?, ?, ?, ?, ?)", (loop_id, *values))
        else:
            conn.execute(
                "UPDATE advancement_gate SET stop_unresolved=?, job0_stale=?, "
                "last_decision_at=?, allowed=?, reason=?, revision=? WHERE "
                "loop_id=?", (*values, loop_id))
        return allowed, reason

    # -- the snapshot part -------------------------------------------------
    def _loops(self, conn):
        loops = {}
        for row in conn.execute("SELECT * FROM loop_state ORDER BY loop_id"):
            loop_id = row["loop_id"]
            cleared = self._cleared_keys(conn, loop_id)
            gate = conn.execute("SELECT * FROM advancement_gate WHERE "
                                "loop_id=?", (loop_id,)).fetchone()
            keys = _as_list(row["stop_keys"])
            loops[loop_id] = {
                "loop_id": loop_id, "session_id": row["session_id"],
                "state": row["state"], "revision": int(row["revision"] or 0),
                "workspace": row["workspace"], "state_dir": row["state_dir"],
                "version": row["version"], "header": row["header"],
                "prompt_sha256": row["prompt_sha256"],
                "template_sha256": row["template_sha256"],
                "spec_sha256": row["spec_sha256"],
                "spec_hash": row["spec_hash"], "spec_path": row["spec_path"],
                "cron_expr": row["cron_expr"],
                "cron_arguments": row["cron_arguments"],
                "cadence_minutes": row["cadence_minutes"],
                "fire_budget_s": row["fire_budget_s"],
                "job0_max_age_ms": row["job0_max_age_ms"],
                "prompt_bytes": row["prompt_bytes"],
                "prompt_lines": row["prompt_lines"],
                "outcomes": _as_list(row["outcomes"]),
                "drift_guard_scope": row["drift_guard_scope"],
                "toast_delivery": row["toast_delivery"],
                "bound_at": row["bound_at"], "spec": _loads(row["spec"]),
                "jobs": self._job_rows(conn, loop_id),
                "job0": {"verdict": row["job0_verdict"],
                         "reason": row["job0_reason"],
                         "finished_at": row["finished_at"],
                         "max_age_ms": row["job0_max_age_ms"],
                         "stops": row["job0_stops"],
                         "findings": row["job0_findings"],
                         "summary_sha256": row["job0_summary_sha256"],
                         "journal": row["job0_journal"],
                         "wire_bytes": row["job0_wire_bytes"],
                         "wires": _as_list(row["job0_wires"]),
                         "stop_keys": keys},
                "unresolved_stops": sorted({k for k in keys
                                            if k and k not in cleared}),
                "cleared": dict(cleared),
                "advancement": {"allowed": bool(gate["allowed"])
                                if gate is not None else False,
                                "reason": (gate["reason"] if gate is not None
                                           else "job0_never_ran"),
                                "at": gate["last_decision_at"]
                                if gate is not None else None},
                "toasts": self._toasts(conn, loop_id),
            }
        return loops

    @staticmethod
    def _job_rows(conn, loop_id):
        return [{"job_no": int(row["job_no"]), "name": row["name"],
                 "state": row["state"], "outcome": row["outcome"],
                 "reason": row["reason"], "at": row["at"]}
                for row in conn.execute(
                    "SELECT * FROM loop_jobs WHERE loop_id=? ORDER BY job_no",
                    (loop_id,))]

    @staticmethod
    def _toasts(conn, loop_id):
        out = {}
        for row in conn.execute(
                "SELECT key, at FROM loop_findings WHERE loop_id=? AND "
                "kind='toast'", (loop_id,)):
            if row["at"] is not None:
                out[row["key"]] = max(int(row["at"]), out.get(row["key"], -1))
        return out

    def _journals(self, conn):
        journals = {}
        for journal_id in [row[0] for row in conn.execute(
                "SELECT DISTINCT journal_id FROM journal_entries")]:
            journals[journal_id] = self._journal_view(conn, journal_id)
        return journals

    @staticmethod
    def _journal_view(conn, journal_id):
        rows = [dict(one) for one in conn.execute(
            "SELECT * FROM journal_entries WHERE journal_id=? ORDER BY seq",
            (journal_id,))]
        open_rows = {}
        for row in rows:
            if row["event"] == "dispatch_ack":
                open_rows.pop(row.get("dispatch_id"), None)
                continue
            did = row.get("dispatch_id")
            if did is not None:
                open_rows[did] = row
        opened = {did: row for did, row in open_rows.items()
                  if row["event"] == "dispatch_open"}
        return {"open": [_journal_view_row(row) for row in opened.values()],
                "open_ids": sorted(opened),
                "tail": [_journal_view_row(row) for row in rows[-JOURNAL_TAIL:]],
                "count": len(rows),
                "last_seq": rows[-1]["seq"] if rows else None,
                "tail_corrupt": bool(rows) and rows[-1]["event"] ==
                "journal_line_unparseable",
                "sources": sorted({row["source"] for row in rows})}


class LoopClient:
    """The consumer side: submit into the one spool, read the one snapshot."""

    def __init__(self, store, *, wait_seconds=ANSWER_WAIT_S):
        self.store = store
        self.wait_seconds = float(wait_seconds)

    def mode(self):
        return self.store.mode

    def snapshot(self):
        if self.store.mode != MODE_CONTROL:
            _refuse("snapshot", ifc.SCHEMA_REFUSED,
                    f"{self.store.loop_root} is in files mode")
        return state_service.read_snapshot(self.store.state_root)

    def governor_live(self):
        """True when a fresh snapshot says a governor is ticking."""
        if self.store.mode != MODE_CONTROL:
            return False
        snapshot = state_service.read_snapshot(self.store.state_root)
        return not snapshot.stale and snapshot.reason is None

    def part(self):
        """The loop's own named part of the board (or {} when unknown)."""
        return (self.snapshot().payload or {}).get("parts", {}).get("loop") or {}

    def loops(self):
        return (self.part() or {}).get("loops") or {}

    def journals(self):
        return (self.part() or {}).get("journals") or {}

    def submit(self, verb, payload, *, sid=None, timeout=None):
        """Write the request; answer applied / refused / pending — never "done"."""
        if self.store.mode != MODE_CONTROL:
            _refuse("submit", ifc.SCHEMA_REFUSED,
                    "a request belongs to control.db mode; this loop root has "
                    "not been moved")
        if verb not in HANDLER_VERBS:
            _refuse("submit", ifc.REQUEST_INVALID,
                    f"{verb!r} is not one of {HANDLER_VERBS}")
        body = dict(payload or {})
        if sid is None:
            sid = sid_for(body.get("loop_id") or body.get("journal_id") or verb)
        if not SID_SHAPE.match(str(sid)):
            sid = sid_for(sid)
        # Rule 1: the order is the writer's. The number is max(the clock, the
        # newest number already in this session's folder + 1), taken by an
        # exclusive reserve file named for the number itself — so two writers
        # never get the same number and a clock set back does not matter. The
        # winner lists the folder once more without its own reserve: the other
        # writer deletes its reserve only after writing the request, so a
        # request (or a live reserve) at or above ours means take the next.
        folder = Path(self.store.spool) / str(sid)
        folder.mkdir(parents=True, exist_ok=True)
        for _attempt in range(50):
            candidate = max(time.time_ns(), _newest_order(folder) + 1)
            reserve = folder / (".reserve-%d" % candidate)
            try:
                handle = os.open(str(reserve),
                                 os.O_CREAT | os.O_EXCL | os.O_WRONLY)
                os.close(handle)
            except FileExistsError:
                continue
            try:
                if _newest_order(folder, skip=reserve.name) >= candidate:
                    continue        # another writer took this number first
                request_id = "%020d-%s" % (candidate, uuid.uuid4().hex[:8])
                # the spool's register revision is the tickets' and rulings'
                # one; a loop has none, so the request carries 0 and its own
                # compare-and-swap travels in the payload
                request = ifc.StateRequest(request_id=request_id, sid=str(sid),
                                           verb=verb, register_revision=0,
                                           payload=body, requested_at=utc_now())
                path = state_service.write_request(self.store.spool, request)
            finally:
                try:
                    os.unlink(str(reserve))
                except OSError:
                    pass
            break
        else:
            _refuse("submit", ifc.LOCK_HELD,
                    "the spool's next number could not be taken after 50 tries")
        result = {"request_id": request_id, "sid": str(sid), "verb": verb,
                  "request": str(path), "state": "pending"}
        if not self.governor_live():
            result["detail"] = ("no governor is ticking (no fresh snapshot); "
                                "the request stays in the spool")
            return result
        wait = self.wait_seconds if timeout is None else float(timeout)
        try:
            answer = state_service.await_answer(self.store.spool, str(sid),
                                                request_id, timeout=wait)
        except state_service.AnswerPending:
            result["detail"] = ("no answer within %.1fs; the request stays in "
                                "the spool" % wait)
            return result
        result.update({"state": "applied" if answer.ok else "refused",
                       "code": answer.code, "payload": answer.payload,
                       "revision": (answer.payload or {}).get("revision"),
                       "answered_at": answer.answered_at})
        return result


# ---------------------------------------------------------------------------
# The one gate (review A): the hook, `loopctl advancement` and the runner call
# this and nothing else. Every branch that is not a plain "allowed" is a named
# refusal, and an unknown is never a clear (I13).
# ---------------------------------------------------------------------------

GATE_UNREADABLE = ("snapshot_missing", "snapshot_unreadable",
                   "snapshot_no_payload", "snapshot_future")


def _resume_module():
    """PR 178's `resume` module, when it is in this checkout; never required."""
    try:
        import importlib
        return importlib.import_module("resume")
    except Exception:
        return None


def _restore_from_snapshot(snapshot):
    """A restore the board names (a reason, a drill id or an object) blocks."""
    if not isinstance(snapshot, dict):
        return None
    drill = snapshot.get("unaccepted_restore")
    if isinstance(drill, str) and drill.startswith("a restore is not accepted"):
        return drill
    if isinstance(drill, dict):
        drill = drill.get("drill_id") or drill.get("id") or "unnamed"
    if drill:
        return "a restore is not accepted: accept_restored (%s)" % drill
    return None


def _restore_drills(conn):
    """True when the store holds a restore drill row (PR 178's table), or it
    cannot be told — both block."""
    try:
        row = conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND "
                           "name='restore_drills'").fetchone()
        if row is None:
            return False
        return conn.execute("SELECT 1 FROM restore_drills LIMIT 1"
                            ).fetchone() is not None
    except Exception:
        return True


def restore_block(conn=None, snapshot=None):
    """The one seam for PR 178's restore: None, or the way out, `accept_restored`.

    PR 178 brings `resume.unaccepted_restore(conn)` -> None or the drill id. An
    exception is a block; a resume module without the name blocks once a
    `restore_drills` row exists. Without a connection the board's own
    `unaccepted_restore` answers. `snapshot_part` writes it into `parts.loop`,
    `gate` blocks with it, and `import` refuses while it is open.
    """
    if conn is not None:
        module = _resume_module()
        if module is not None:
            function = getattr(module, "unaccepted_restore", None)
            if function is None:
                if _restore_drills(conn):
                    return ("a restore is not accepted: accept_restored "
                            "(resume has no unaccepted_restore)")
            else:
                try:
                    drill = function(conn)
                except Exception as exc:
                    return ("a restore is not accepted: accept_restored "
                            "(unreadable: %s)" % type(exc).__name__)
                if drill:
                    return ("a restore is not accepted: accept_restored (%s)"
                            % drill)
        elif _restore_drills(conn):
            return ("a restore is not accepted: accept_restored "
                    "(resume is not installed)")
    return _restore_from_snapshot(snapshot)


def _installed(state_dir):
    """(ok, document) for one installed.json: a file that cannot be read is not
    "no binding" — every answer about it would be a guess."""
    path = Path(state_dir) / "installed.json"
    if not path.is_file():
        return "absent", None
    try:
        body = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, UnicodeDecodeError):
        return "unreadable", None
    if not isinstance(body, dict) or not isinstance(body.get("session_id"), str):
        return "unreadable", None
    return "ok", body


def _decide_entry(entry, at_ms):
    """One loop's decision from the snapshot's FACTS, judged now (review A.4)."""
    job0 = entry.get("job0") or {}
    row = {"finished_at": job0.get("finished_at"),
           "job0_max_age_ms": job0.get("max_age_ms")
           or entry.get("job0_max_age_ms") or 600_000,
           "job0_verdict": job0.get("verdict"),
           "job0_reason": job0.get("reason"),
           "stop_keys": job0.get("stop_keys") or entry.get("stop_keys") or []}
    cleared = entry.get("cleared") or {}
    return _decide(row, set(cleared), at_ms)


def _rows_from(conn):
    """({(sid, request_id): row}, None) — the store's own words about a request.

    The tuple carries what the gate needs and nothing else: the state, the
    answer's ok and code, the verb, the writer's folder, and — for a bind whose
    file may be lost — the session and loop its claim wrote beside the hash
    (N5). The key is the folder AND the id: one id may live in two folders, and
    a row read from the wrong folder would answer for another queue.
    """
    out = {}
    for row in conn.execute("SELECT request_id, sid, state, answer, verb "
                            "FROM spool_requests"):
        body = _loads(row["answer"]) or {}
        out[(row["sid"], str(row["request_id"]))] = (
            row["state"], bool(body.get("ok")), body.get("code"), row["verb"],
            row["sid"], body.get("session"), body.get("loop_id"))
    return out


def _store_rows(db):
    """({(sid, request_id): row}, None) from the store.

    This is "what the board knows", and it is the one record the gate reads:
    a settled request whose answer file is there is settled without opening
    anything (the 10,000 case); a `received` row is a request that was tried and
    did not finish. A store that cannot be read is a block, never an empty set.
    """
    import state_schema
    try:
        conn, temporary = state_schema._open_readonly(Path(db))
    except Exception as exc:
        return None, "store_unreadable: %s" % type(exc).__name__
    try:
        return _rows_from(conn), None
    except Exception as exc:
        return None, "store_unreadable: %s" % type(exc).__name__
    finally:
        conn.close()
        if temporary is not None:
            import shutil
            shutil.rmtree(temporary, ignore_errors=True)


def _bind_session(body):
    payload = body.get("payload") if isinstance(body.get("payload"),
                                                 dict) else {}
    installed = payload.get("installed") if isinstance(payload.get("installed"),
                                                        dict) else {}
    return str(installed.get("session_id") or payload.get("session_id") or "")


def _rid_order(rid):
    """The number a request id starts with (rule 1's written order)."""
    text = str(rid)
    prefix = text.split("-", 1)[0]
    if prefix.isdigit():
        return int(prefix)
    digits = "".join(ch for ch in text if ch.isdigit())
    return int(digits) if digits else 0


def _loop_of(body):
    """The loop a request names, normalized: every loop verb carries one."""
    payload = body.get("payload") if isinstance(body.get("payload"),
                                                dict) else {}
    installed = payload.get("installed") if isinstance(
        payload.get("installed"), dict) else {}
    return os.path.normcase(str(payload.get("loop_id")
                                or installed.get("state_dir") or ""))


def _bind_dir(body):
    payload = body.get("payload") if isinstance(body.get("payload"),
                                                 dict) else {}
    installed = payload.get("installed") if isinstance(payload.get("installed"),
                                                        dict) else {}
    return os.path.normcase(str(installed.get("state_dir")
                                or payload.get("loop_id") or ""))


def _tiny(entry):
    """A file too small to hold a request body: never opened, never trusted."""
    if entry is None:
        return False
    try:
        return entry.stat(follow_symlinks=False).st_size <= 2
    except OSError:
        return False


def _loop_of(body):
    """The loop a request names: its payload's loop_id, else the bind's dir."""
    payload = body.get("payload") if isinstance(body.get("payload"),
                                                dict) else {}
    installed = payload.get("installed") if isinstance(
        payload.get("installed"), dict) else {}
    return str(payload.get("loop_id") or installed.get("state_dir") or "")


def _same_loop(one, other):
    return os.path.normcase(str(one)) == os.path.normcase(str(other))


def _spool_entries(spool_root, rows):
    """(entries, None) or (None, refusal): every folder's entries, in order.

    RULE G/Q: an entry is one request of a folder — a settled one (its answer
    file is there and the store says so), a file nobody finished, a `received`
    row whose file is away, an unreadable file, or a live reserve. Order is the
    writer's number inside the folder and nothing else. A settled entry is
    named for the store's verb, so only a settled bind is ever opened.
    """
    root = Path(spool_root)
    out = []
    if not root.is_dir():
        return out, None
    try:
        folders = sorted(root.iterdir())
    except OSError as exc:
        return None, "spool_unreadable: %s: %s" % (type(exc).__name__, exc)
    now = time.time()
    seen = set()
    for folder in folders:
        if not folder.is_dir():
            continue
        try:
            with os.scandir(folder) as scan:
                names = {one.name: one for one in scan}
        except OSError as exc:
            return None, "spool_unreadable: %s: %s" % (type(exc).__name__, exc)
        answers = {name[4:-5] for name in names
                   if name.startswith("ans-") and name.endswith(".json")}
        for name in sorted(name for name in names
                           if name.startswith("req-")
                           and name.endswith(".json")):
            rid = name[4:-5]
            seen.add((folder.name, rid))
            row = rows.get((folder.name, rid)) if rows is not None else None
            entry = {"sid": folder.name, "number": _rid_order(rid),
                     "name": name, "path": str(folder / name), "verb": None,
                     "session": None, "loop_id": None, "ok": None,
                     "code": None, "kind": "file"}
            if row is not None and row[0] != "received" and rid in answers:
                entry["kind"] = "settled"
                entry["ok"] = row[1]
                entry["code"] = row[2]
                entry["verb"] = row[3]
                if row[3] == "loop_bind":
                    if row[5] and row[6]:
                        # the claim kept the bind's names (N5): no file is read
                        entry["session"], entry["loop_id"] = row[5], row[6]
                    else:
                        # a row written before the claim kept them: the file is
                        # the only place its session and loop are named
                        body = _read_request(folder / name)
                        if body is None:
                            entry["kind"] = "unreadable"
                        else:
                            entry["session"] = _bind_session(body)
                            entry["loop_id"] = _loop_of(body)
            else:
                body = _read_request(folder / name)
                if body is None:
                    entry["kind"] = "unreadable"
                else:
                    entry["verb"] = body.get("verb")
                    entry["loop_id"] = _loop_of(body) or None
                    if entry["verb"] == "loop_bind":
                        entry["session"] = _bind_session(body)
                        if row is not None:
                            entry["session"] = row[5] or entry["session"]
                            entry["loop_id"] = row[6] or entry["loop_id"]
            out.append(entry)
        for name in sorted(one for one in names
                           if one.startswith(".reserve-")
                           and one[len(".reserve-"):].isdigit()):
            try:
                when = names[name].stat(follow_symlinks=False).st_mtime
            except OSError:
                continue
            if when > now or now - when > RESERVE_SECONDS:
                continue                    # a crashed writer is not a queue
            out.append({"sid": folder.name,
                        "number": int(name[len(".reserve-"):]), "name": name,
                        "path": str(folder / name), "verb": None,
                        "session": None, "loop_id": None, "ok": None,
                        "kind": "reserve"})
    if rows is not None:
        for (sid, rid), row in rows.items():
            if row[0] == "received" and (row[4], rid) not in seen:
                out.append({"sid": row[4], "number": _rid_order(rid),
                            "name": "req-%s.json" % rid, "path": None,
                            "verb": row[3], "session": row[5],
                            "loop_id": row[6], "ok": None, "code": None,
                            "kind": "row"})
    out.sort(key=lambda one: (one["sid"], one["number"], one["name"]))
    return out, None


def _gate_loops(spool_root, loops, session, wanted, rows, at_ms):
    """(bound, ok, reason) — RULE G: per loop, its binding and its queue.

    A loop's binding is the newest UNFINISHED bind in its queue, else the board
    row's session (B1: a settled bind is history and never stands in front of
    the row). If that binding is the asking session, every unfinished entry of
    that loop's queue is pending (the text names it, or the away row that ends
    it); otherwise the row's facts decide. A newest bind that was refused blocks
    its own session with the code until a newer bind applies. The gate opens
    only when every loop bound to the session is open, and numbers are compared
    inside one folder only.
    """
    entries, error = _spool_entries(spool_root, rows)
    if error:
        return False, False, error
    wanted_norm = os.path.normcase(str(wanted)) if wanted else None
    asker = str(session).casefold() if session else None
    stranded = None
    for one in entries:
        if one["kind"] == "unreadable":
            # a file nobody can read could be any loop's bind: it blocks, and
            # its path is the way out (round 2's B7, kept)
            return True, False, "spool_unreadable: %s" % one["path"]
        if one["kind"] == "row" and one["verb"] == "loop_bind":
            if one.get("session") and one.get("loop_id"):
                # N5: the claim kept the bind's own names, so the row blocks
                # exactly its own session and its loop's — nobody else
                named = {str(one["session"]).casefold()}
                for key, entry in (loops or {}).items():
                    if not isinstance(entry, dict):
                        continue
                    loop_id = str(entry.get("loop_id") or key)
                    if _same_loop(loop_id, one["loop_id"]):
                        named.add(str(entry.get("session_id")
                                      or "").casefold())
                if wanted_norm is not None:
                    if _same_loop(one["loop_id"], wanted):
                        return True, False, _unfinished(one)
                    continue
                if asker and asker in named:
                    return True, False, _unfinished(one)
                continue
            # a row written before the claim kept them: the folder names the
            # loop, and the row could be any session's bind
            named, this_dir = set(), False
            for key, entry in (loops or {}).items():
                if not isinstance(entry, dict):
                    continue
                loop_id = str(entry.get("loop_id") or key)
                if sid_for(loop_id) != one["sid"]:
                    continue
                named.add(str(entry.get("session_id") or "").casefold())
                if wanted_norm is not None and _same_loop(loop_id, wanted):
                    this_dir = True
            for other in entries:
                # only an unfinished bind still names the session it will
                # move; a settled one is history (the board holds the newest)
                if (other["sid"] == one["sid"] and other.get("session")
                        and other["kind"] != "settled"):
                    named.add(str(other["session"]).casefold())
            if wanted_norm is not None:
                if this_dir:
                    return True, False, _unfinished(one)
                continue
            if not session:
                continue
            if str(session).casefold() in named:
                return True, False, _unfinished(one)
            # not this loop's, and not a session the queue names: it may still
            # be a session the store has nowhere, which only the walk below can
            # tell — a settled bind is history, never a binding (H1)
            stranded = stranded if stranded is not None else one
    bound = False
    reason = "ok"
    if asker:
        # B2b, for every queue (C2): the newest bind of a folder that was
        # refused blocks its own session with the code, named loop or not,
        # until a newer bind applies
        for sid in sorted({one["sid"] for one in entries}):
            binds = [one for one in entries if one["sid"] == sid
                     and one["verb"] == "loop_bind"]
            if not binds:
                continue
            newest = max(binds, key=lambda one: (one["number"], one["name"]))
            if (newest["kind"] == "settled" and newest["ok"] is False
                    and newest.get("session")
                    and str(newest["session"]).casefold() == asker):
                return True, False, "bind_refused:%s" % (
                    newest.get("code") or "refused")
    for key, entry in sorted((loops or {}).items()):
        if not isinstance(entry, dict):
            continue
        loop_id = str(entry.get("loop_id") or key)
        side = os.path.normcase(str(entry.get("state_dir") or loop_id))
        folders = {sid_for(loop_id)}
        for one in entries:
            if one["loop_id"] and _same_loop(one["loop_id"], loop_id):
                folders.add(one["sid"])
        if wanted_norm is not None:
            folders.add(sid_for(str(side)))
        mine = [one for one in entries if one["sid"] in folders]
        binds = [one for one in mine if one["verb"] == "loop_bind"]
        newest = None
        for one in sorted(binds, key=lambda one: (one["number"], one["sid"]),
                          reverse=True):
            newest = one
            break
        binding = newest if newest is not None \
            and newest["kind"] != "settled" else None
        row_session = str(entry.get("session_id") or "")
        who = (binding["session"] if binding is not None
               and binding.get("session") else row_session)
        asks = False
        if session:
            asks = str(who or "").casefold() == str(session).casefold()
        elif wanted_norm is not None:
            asks = side == wanted_norm or _same_loop(loop_id, wanted)
        if not asks:
            continue
        bound = True
        if binding is not None:
            # the entry that ends this queue may be a row whose file is away:
            # a tick never moves it, so it — not a bind behind it — is named
            away = [one for one in mine if one["kind"] == "row"
                    and one["number"] <= binding["number"]]
            if away:
                return True, False, _unfinished(min(
                    away, key=lambda one: (one["number"], one["name"])))
            return True, False, _unfinished(binding)
        for one in mine:
            if one["kind"] != "settled":
                return True, False, _unfinished(one)
        allowed, why = _decide_entry(entry, at_ms)
        if not allowed:
            return True, False, why
        # the words of the last loop that answers, as `_gate_files` returns the
        # words of the last dir it walked: one loop's verdict is its own text
        reason = why
    if session and stranded is not None and not bound:
        # the walk found no loop of this session: a row written before the
        # claim kept its names could be the one that would bind it, and its
        # content is gone — block (H1, kept for just those rows)
        return True, False, _unfinished(stranded)
    # Rule G, second half: a queue of the asking session is never finished
    # while one of its entries is not. This also covers a bind for a loop the
    # board does not name yet (the store has not applied it), which no per-loop
    # walk can see: the entry itself is what names the session.
    for one in entries:
        if one["kind"] == "settled":
            continue
        if (session and one.get("session")
                and str(one["session"]).casefold() == str(session).casefold()):
            mine = [other for other in entries if other["sid"] == one["sid"]
                    and other["kind"] != "settled"]
            return True, False, _unfinished(mine[0] if mine else one)
        if (wanted_norm is not None and one.get("loop_id")
                and _same_loop(one["loop_id"], wanted)):
            mine = [other for other in entries if other["sid"] == one["sid"]
                    and other["kind"] != "settled"]
            return True, False, _unfinished(mine[0] if mine else one)
    return bound, True, reason




def _unfinished(entry):
    """The pending text for one unfinished entry: the entry and its way out."""
    verb = entry.get("verb") or ("a writer's reserve"
                                 if entry["kind"] == "reserve" else "a request")
    if entry["kind"] == "unreadable":
        return "spool_unreadable: %s" % entry["path"]
    if entry["kind"] == "row":
        return "pending:away:%s/%s" % (entry["sid"], entry["name"])
    return "pending:%s:%s" % (verb, entry["name"])


def _read_request(path):
    try:
        body = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError, UnicodeDecodeError):
        return None
    return body if isinstance(body, dict) else None


def _tick_command(marker=None, store=None):
    """The full command a reader can run literally to tick this store."""
    candidate = str((marker or {}).get("loopctl") or "")
    if not candidate or not Path(candidate).is_file():
        here = Path(__file__).resolve()
        for base in (here.parents[1] if len(here.parents) > 1 else here.parent,
                     here.parent):
            lit = base / "harnesses" / "kimi-code" / "loop" / "loopctl.py"
            if lit.is_file():
                candidate = str(lit)
                break
    db = store or (marker or {}).get("store") or "<the store>"
    return "`python %s tick --control-db %s`" % (candidate or "loopctl.py", db)


def way_out(reason, *, marker=None, store=None):
    """The one sentence a refusal must carry: how the reader gets unstuck.

    Every reason has its own text; only a stop finding says to clear a finding
    (review B7). A stale board names the full command that can tick it.
    """
    text = str(reason)
    if text.startswith(("snapshot_missing", "snapshot_unreadable",
                        "snapshot_no_payload", "snapshot_future",
                        "snapshot_stale")):
        return ("no governor is ticking: run %s, then retry"
                % _tick_command(marker, store))
    if text.startswith("spool_unreadable:"):
        path = text.split(":", 1)[1].strip()
        return ("the queue holds a file that cannot be read: %s — move it away "
                "(rename it out of the spool), then retry" % path)
    if text.startswith("pending:away:"):
        return ("the request file is gone after the claim: put it back and run "
                "%s, then retry; if it is gone for good, see section 9b of "
                "docs/unified-loop.md (the one row is removed from the store by "
                "the owner)" % _tick_command(marker, store))
    if text.startswith("pending:"):
        return ("a request is still unanswered: run %s so the governor applies "
                "it, then retry" % _tick_command(marker, store))
    if text.startswith("ask_again"):
        return ("the board changed while the gate was reading it: ask again by "
                "retrying; if it repeats, run %s so no tick lands mid-read"
                % _tick_command(marker, store))
    if text.startswith("bind_refused:"):
        return ("the newest bind of this loop's queue was refused (%s): bind "
                "the loop again with a spec the store accepts (`python "
                "loopctl.py bind --spec <file>`)," % text.split(":", 1)[1]
                + " then tick; the session stays blocked until a newer bind "
                "applies")
    if text.startswith("loop_unknown:"):
        return ("the store does not know that state dir: name a bound dir, or "
                "cross it with `python loopctl.py import --state-dir <dir>`")
    if text.startswith("stops_unresolved"):
        return ("a stop finding is unresolved: the owner clears it with "
                "`python loopctl.py clear --state-dir <dir> --id <key> "
                "--reason \"<why>\"`")
    if text.startswith("job0_"):
        return ("Job 0 has not landed fresh: run `python loopctl.py job0 "
                "--state-dir <dir>` (and `tick` if the root is on a store), "
                "then retry")
    if text.startswith("a restore is not accepted"):
        return text
    if "put it back or restore a backup" in text:
        return text
    if text.startswith(("store_missing", "store_unreadable")):
        return ("the store cannot be read: put it back or restore a backup; the "
                "original files are the *%s beside it" % IMPORT_SUFFIX)
    if ("never reads as files" in text or "names the store" in text
            or "not a store marker" in text or "cannot be read" in text):
        return ("restore the marker or the store it names: put it back or "
                "restore a backup; the original files are the *%s beside it"
                % IMPORT_SUFFIX)
    if text.startswith(("loop_part", "root_unreadable", "installed_unreadable",
                        "files_decision_unavailable")):
        return ("the loop root cannot be read completely: run %s and retry"
                % _tick_command(marker, store))
    return "the advancement gate is blocked; the reason above names the rule"


def gate(root=None, session=None, state_dir=None, *, store=None):
    """(allowed, reason) — the one decision, for the hook, loopctl and the runner.

    `root` is a loop root: the marker decides the mode and nothing else does
    (review A.1, B9); a root with renamed files and no marker is blocked (A.1,
    B3). `store` names the store outright, for a caller that has no loop root
    (the runner, `--control-db`).

    Store mode allows only when the snapshot is readable and fresh, its loop part
    is present and well formed (A.2, B5), no unanswered loop_bind or loop_job0 is
    in the queue for this session or these loops (A.5, B8), and every matching
    loop allows by the facts judged now (A.3/A.4, B2/B6/B7). No match is
    `not_bound`, which is allowed only after all of the above; an explicit
    `state_dir` the store does not know is `loop_unknown`, which blocks.
    """
    if store is not None:
        db = Path(store).expanduser()
        if not db.exists():
            return False, "store_missing"
        found = Store(MODE_CONTROL, Path(root) if root else db.parent, db)
    elif root is not None:
        try:
            found = store_for(root)
        except ifc.InterfaceRefused as exc:
            return False, str(exc.detail or exc.code)
        if found.mode == MODE_FILES:
            return _gate_files(found.loop_root, session, state_dir)
    else:
        return False, "no_root"

    # Rule 5: the spool first, then the board; if the board's tick moved in
    # between (a governor published), ask once more; after three tries the
    # answer is "ask again", never a guess. Rule G decides inside one attempt:
    # per loop, its binding and its queue, numbers inside one folder only.
    wanted = (os.path.normcase(str(Path(state_dir).expanduser().resolve()))
              if state_dir else None)
    snapshot = None
    verdict = None
    for _attempt in range(3):
        try:
            first = state_service.read_snapshot(found.state_root)
        except Exception as exc:                  # a snapshot nobody can read
            return False, "snapshot_unreadable: %s" % type(exc).__name__
        if first.reason in GATE_UNREADABLE:
            return False, first.reason
        if first.stale:
            return False, "snapshot_stale:tick=%s" % first.tick
        part = ((first.payload or {}).get("parts") or {}).get("loop")
        if part is None:
            return False, "loop_part_missing"
        if not isinstance(part, dict):
            return False, "loop_part_malformed"
        if part.get("unreadable"):
            return False, "loop_part_unreadable:%s" % part.get("unreadable")
        loops = part.get("loops")
        if not isinstance(loops, dict):
            return False, "loop_part_malformed"
        rows, why = _store_rows(found.db)
        if rows is None:
            return False, why
        bound, ok, reason = _gate_loops(found.spool, loops, session,
                                        wanted if not session else None,
                                        rows, now_ms())
        try:
            second = state_service.read_snapshot(found.state_root)
        except Exception as exc:
            return False, "snapshot_unreadable: %s" % type(exc).__name__
        if second.tick == first.tick and second.tick_at == first.tick_at:
            snapshot = second
            verdict = (bound, ok, reason)
            break
    if snapshot is None:
        return False, "ask_again"
    bound, ok, reason = verdict
    if not ok:
        return False, reason
    part = ((snapshot.payload or {}).get("parts") or {}).get("loop")
    blocked = restore_block(snapshot=part)
    if blocked:
        return False, blocked
    if not bound:
        if wanted is not None:
            # an explicit dir the store does not know is not "unbound": it is a
            # question the store cannot answer, and an unanswered gate blocks
            return False, "loop_unknown:%s" % state_dir
        return True, "not_bound"
    return True, reason


def _loopctl_module():
    """`loopctl.py` — the loop's own module, which owns the files-mode decision.

    Files mode is decided by exactly one function, `loopctl.files_decision`
    (the base's `advancement_allowed`, unchanged); this module asks it and never
    keeps a second copy. When the loop folder is not beside this one the
    question cannot be answered, and an unanswered gate blocks.
    """
    try:
        import importlib
        return importlib.import_module("loopctl")
    except Exception:
        pass
    # the flat layout: loopctl lives beside this file in the repository
    here = Path(__file__).resolve()
    for base in (here.parents[1] if len(here.parents) > 1 else here.parent,
                 here.parent):
        lit = base / "harnesses" / "kimi-code" / "loop"
        if not (lit / "loopctl.py").is_file():
            continue
        if str(lit) not in sys.path:
            sys.path.insert(0, str(lit))
        try:
            import importlib
            return importlib.import_module("loopctl")
        except Exception:                  # no loopctl on the path: never an allow
            return None
    return None


def _gate_files(root, session, state_dir=None):
    """Files mode: the state dirs the base hook walked, decided by the base.

    With `state_dir` the question is that one dir, as `loopctl advancement
    --state-dir` has always asked it (the base answered for the dir whatever its
    `installed.json` says). With only a session it is every dir the base hook
    would have walked: a dir whose `installed.json` is readable and names this
    session (the base hook's `-ne` is case-insensitive). No match is inert.
    Every match must allow, or the gate blocks with that loop's own words.
    """
    module = _loopctl_module()
    if module is None:
        return False, ("files_decision_unavailable: core/loop_state.py cannot "
                       "find loopctl.py; files mode is decided there and an "
                       "unanswered gate never opens")
    if state_dir:
        return module.files_decision(state_dir)
    root = Path(root)
    if not root.is_dir():
        return True, "not_bound"
    try:
        children = sorted(root.iterdir())
    except OSError as exc:
        return False, "root_unreadable: %s: %s" % (type(exc).__name__, exc)
    matched = []
    for child in children:
        if not child.is_dir():
            continue
        try:
            installed = json.loads((child / "installed.json").read_text(
                encoding="utf-8"))
        except (OSError, ValueError, UnicodeDecodeError):
            continue          # the base hook could not walk it either
        if not isinstance(installed, dict) or not installed.get("session_id"):
            continue
        if session and str(installed["session_id"]).casefold() != str(
                session).casefold():
            continue
        matched.append(child)
    if not matched:
        return True, "not_bound"
    reason = "ok"
    for child in matched:
        allowed, reason = module.files_decision(child)
        if not allowed:
            return False, reason
    return True, reason


# ---------------------------------------------------------------------------
# The crossing.
# ---------------------------------------------------------------------------

def import_files(loop_root, state_dirs=(), journals=(), *, db=None,
                 rename=True, commands=None, source_loopctl=None):
    """Move a loop root's files onto the one store, in one unit, once.

    Everything is read and parsed before any write; then ONE `BEGIN IMMEDIATE`
    writes every event and every row, and only after its COMMIT does the marker
    go down and the files get renamed. A kill at any point leaves either no row
    at all or all of them, and a repeat writes each row once — including a file
    the loop appended to between the two runs, whose old rows are found by id.

    Refused, by name, while the root is at work: a live `lock.json`, a detached
    Job 0 that has not landed, an open dispatch in a journal being imported. A
    root that holds an `installed.json` the import does not name is refused
    whole — a half-moved root would be worse than an unmoved one (review C.11).
    `--journal` alone writes rows and no loop marker.
    """
    import ledger as ledger_module

    root = Path(loop_root).expanduser()
    if not root.is_dir():
        _refuse("import", ifc.ARGUMENT_MISSING, f"{root} is not a loop root")
    db = Path(db).expanduser() if db else default_store_path()
    # a moved root has one store; an import into another one would split its
    # history (review R6)
    marker = read_marker(root)
    if marker is not None:
        try:
            same = os.path.normcase(str(Path(marker["store"]).expanduser()
                                        .resolve())) == os.path.normcase(
                str(Path(db).expanduser().resolve()))
        except OSError:
            same = str(marker["store"]) == str(db)
        if not same:
            _refuse("import", ifc.REQUEST_INVALID,
                    f"{marker_path(root)} names the store {marker['store']}; "
                    f"this import names {db}. A moved root is imported into "
                    f"the store its marker names, or not at all")
    dirs = [Path(one).expanduser().resolve() for one in state_dirs]
    jrns = [Path(one).expanduser().resolve() for one in journals]
    on_disk = sorted(one.parent.resolve() for one in root.glob("*/installed.json"))
    missing = [one for one in on_disk if one not in set(dirs)]
    if missing:
        _refuse("import", ifc.REQUEST_INVALID,
                "the root holds an installed.json this import does not name "
                "(%s); every bound dir under the root is imported or none is"
                % ", ".join(one.name for one in missing))
    if not dirs and not jrns:
        _refuse("import", ifc.ARGUMENT_MISSING,
                "nothing to import: no state dir and no journal")
    plan = _import_plan(dirs, jrns)      # empty = all of it was imported before
    _at_work(dirs, plan)
    handle = (ledger_module.Ledger.open(db) if db.exists()
              else ledger_module.Ledger.create(db))
    importer = _Importer(handle, Store(MODE_CONTROL, root, db), marker=marker)
    import_id = (marker["import_id"] if marker is not None
                 else uuid.uuid4().hex)
    try:
        # PR 178: never import into a store whose restore is not accepted; the
        # handlers held behind it run after `accept_restored`
        blocked = restore_block(conn=handle.connection())
        if blocked:
            _refuse("import", ifc.LOCK_HELD, blocked)
        with handle.unit(handle.connection()):
            importer.write_all(plan)
    finally:
        handle.close()
    # only the binding files write the marker, and only the first crossing does;
    # `import --journal` never writes it, and a repeat that only finishes the
    # renames keeps the marker the killed run wrote (review R6, "a repeat only
    # renames")
    if dirs and marker is None:
        write_marker(root, db, import_id, loopctl=source_loopctl)
    if rename:
        for source in plan:
            _rename_imported(Path(source.path))
    if commands is not None:
        commands.publish()
    return {"mode": MODE_CONTROL, "store": str(db),
            "import_id": import_id, "marker": str(marker_path(root)),
            "loop_root": str(root),
            "imported": [source.report() for source in plan]}


class _Source:
    """One file, read and parsed once, before the one unit writes anything.

    `kept` is every value no column of these tables can hold — a field the import
    does not know, or one whose value is of the wrong type — kept whole in the
    import event's payload, so nothing is cut and nothing is only named.
    """

    def __init__(self, path, kind, document, unnamed, kept=None,
                 state_dir=None):
        self.path = str(path)
        self.sha256 = hashlib.sha256(document[0]).hexdigest()
        self.raw = document[0]
        self.kind = kind
        self.document = document[1]
        self.unnamed = unnamed
        self.kept = kept or {}
        # a loop's files belong to its state dir; a job0 run lives one level in
        self.state_dir = (str(state_dir) if state_dir is not None
                          else str(Path(path).parent))
        self.entity_type = "journal" if kind == "journal" else "loop"
        self.entity_id = (str(Path(path).parent) if kind == "journal"
                          else loop_id_of(Path(self.state_dir)))

    def report(self):
        out = {"path": self.path, "sha256": self.sha256, "kind": self.kind,
               "unnamed": self.unnamed}
        if self.kept:
            out["kept"] = self.kept
        return out


JOB0_INT_FIELDS = ("finished_at", "job0_wire_bytes", "job0_findings",
                   "job0_max_age_ms", "job0_stops")
JOB0_TEXT_FIELDS = ("verdict", "reason", "job0_journal", "job0_summary_sha256",
                    "session_id")


def _job0_type_ok(name, value):
    column = JOB0_COLUMNS.get(name)
    if column in JOB0_JSON_COLUMNS or value is None:
        return True
    if column == "finished_at":
        # files mode takes a float stamp; the age is judged from it
        return isinstance(value, (int, float)) and not isinstance(value, bool)
    if column in JOB0_INT_FIELDS:
        return isinstance(value, int) and not isinstance(value, bool)
    if column in JOB0_TEXT_FIELDS:
        return isinstance(value, str)
    return isinstance(value, (str, int, float)) and not isinstance(value, bool)


def _installed_parts(document, path):
    """(unnamed, kept) for one installed.json — a wrong type is named, whole.

    The import refuses rather than binding a dict into a column: the answer
    names the file and the field so the human can fix the one thing that is
    wrong (review C: a wrong-typed installed field names file and field).
    """
    unnamed = sorted(set(document) - set(INSTALLED_COLUMNS))
    kept = {name: document[name] for name in unnamed}
    for name in INSTALLED_COLUMNS:
        if name not in document or name in INSTALLED_JSON_COLUMNS:
            continue
        value = document[name]
        if value is None or (isinstance(value, (str, int, float))
                             and not isinstance(value, bool)):
            continue
        _refuse("import", ifc.REQUEST_INVALID,
                f"{path} field {name!r} is {type(value).__name__}; installed.json "
                f"holds text or a number there (the file and the field are "
                f"named)")
    return unnamed, kept


def _job0_parts(document, path):
    """(unnamed, kept) for one job0 run; a wrong-typed value keeps, in full."""
    unnamed = sorted(set(document) - set(JOB0_COLUMNS))
    kept = {name: document[name] for name in unnamed}
    for name in JOB0_COLUMNS:
        if name not in document or _job0_type_ok(name, document[name]):
            continue
        kept[name] = document[name]
        if name not in unnamed:
            unnamed.append(name)
        document[name] = None          # never bind a value the column cannot hold
    return sorted(unnamed), kept


def _import_plan(dirs, journals):
    plan = []
    for directory in dirs:
        if not directory.is_dir():
            _refuse("import", ifc.ARGUMENT_MISSING,
                    f"{directory} is not a state dir")
        installed = directory / "installed.json"
        files = []
        if installed.is_file():
            files.append((installed, "installed"))
        elif not (directory / (installed.name + IMPORT_SUFFIX)).is_file():
            _refuse("import", ifc.ARGUMENT_MISSING,
                    f"{installed} is not there: nothing to import as a binding")
        # a binding already renamed still needs its siblings imported and
        # renamed: a kill during the renames is finished by the repeat
        for name, kind in (("delivered.jsonl", "delivered"),
                           ("owner-inbox.jsonl", "inbox"),
                           ("job0/last_run.json", "job0")):
            if (directory / name).is_file():
                files.append((directory / name, kind))
        for path, kind in files:
            try:
                raw = path.read_bytes()
            except OSError as exc:
                _refuse("import", ifc.SCHEMA_REFUSED,
                        f"{path} cannot be read: {type(exc).__name__}: {exc}")
            kept = {}
            if kind == "installed":
                document = _parse_json(raw, path, "import")
                if not isinstance(document, dict):
                    _refuse("import", ifc.REQUEST_INVALID,
                            f"{path} is not an installed document")
                unnamed, kept = _installed_parts(document, path)
            elif kind == "job0":
                # a broken or empty last_run.json is what files mode reads as
                # no run at all (`job0_never_ran`), never an import refusal
                document = _tolerant_json(raw)
                unnamed, kept = _job0_parts(document, path)
            else:
                document = _parse_jsonl(raw)
                unnamed = []
                for index, row in enumerate(document):
                    if not isinstance(row, dict):
                        kept["row %d" % index] = row
                        unnamed.append("row %d: not an object" % index)
                        continue
                    extra = _finding_extras(row, delivered=(kind ==
                                                            "delivered"))
                    if extra:
                        kept["row %d" % index] = extra
                        unnamed.extend("row %d: %s" % (index, name)
                                       for name in sorted(extra))
            plan.append(_Source(path, kind, (raw, document), unnamed, kept,
                                state_dir=directory))
    for path in journals:
        if not path.is_file():
            _refuse("import", ifc.ARGUMENT_MISSING,
                    f"{path} is not a journal file")
        try:
            raw = path.read_bytes()
        except OSError as exc:
            _refuse("import", ifc.SCHEMA_REFUSED,
                    f"{path} cannot be read: {type(exc).__name__}: {exc}")
        plan.append(_Source(path, "journal", (raw, _parse_jsonl(raw)), []))
    return plan


def _at_work(state_dirs, plan):
    """Refuse the crossing while this root is still at work, naming the thing."""
    for state_dir in state_dirs:
        lock = state_dir / "lock.json"
        if lock.is_file():
            try:
                holder = json.loads(lock.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                holder = None
            if isinstance(holder, dict):
                age = now_ms() - int(holder.get("acquired_at") or 0)
                ttl = int(holder.get("ttl_ms") or 0)
                if 0 <= age <= max(ttl + 120_000, LOCK_MAX_AGE_MS):
                    _refuse("import", ifc.LOCK_HELD,
                            f"the fire's lock {lock} is held (pid "
                            f"{holder.get('pid')}, {age} ms); a busy root is "
                            f"never imported")
        run = state_dir / "job0" / "last_run.json"
        if run.is_file():
            try:
                record = json.loads(run.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                record = None
            if isinstance(record, dict) and record.get("verdict") == "UNKNOWN" \
                    and "detached" in str(record.get("reason") or ""):
                _refuse("import", ifc.LOCK_HELD,
                        f"{run} says a detached Job 0 ({record.get('reason')}) "
                        f"has not landed; the root is still at work")
    for source in plan:
        if source.kind != "journal":
            continue
        opened = {}
        for line in source.document:
            if not isinstance(line, dict):
                continue
            did = line.get("dispatch_id")
            if did is None:
                continue
            if line.get("event") == "dispatch_open":
                opened[did] = True
            elif line.get("event") in ("dispatch_finished", "dispatch_ack"):
                opened.pop(did, None)
        if opened:
            _refuse("import", ifc.LOCK_HELD,
                    f"{source.path} has the dispatch "
                    f"{sorted(opened)[0]} open; a worker is still at work and "
                    f"a live journal is never imported")


class _Importer:
    """Every row of the crossing, on the one unit's connection."""

    def __init__(self, ledger, store, marker=None):
        self._ledger = ledger
        self._conn = ledger.connection()
        self._store = store
        self._marker = marker
        self._h = LoopHandlers()

    #: what the crossing does with one loop of the plan (`_cases`)
    CROSS, FACTS, REPEAT, FILES = "cross", "facts", "repeat", "files"

    def _cases(self, plan):
        """Which case each loop of the plan is in — the one place that decides.

        With no marker the files are the truth and every source is applied
        again ("files", C1 rule 1). With a marker: `installed.json` or
        `last_run.json` fresh means the loop is crossed ("cross" — both are
        applied, busy check and guard included); only `delivered.jsonl` or
        `owner-inbox.jsonl` fresh means just those rows are applied ("facts" —
        the binding and the run are not touched); nothing fresh means rename
        only ("repeat", N1). `_refuse_busy`, the apply loop and `_same_answer`
        all read this.
        """
        groups = {}
        for source in plan:
            if source.entity_type == "loop":
                groups.setdefault(source.entity_id, []).append(source)
        cases = {}
        for loop_id, sources in groups.items():
            if self._marker is None:
                cases[loop_id] = self.FILES
                continue
            fresh = {source.kind for source in sources if self._fresh(source)}
            if fresh & {"installed", "job0"}:
                cases[loop_id] = self.CROSS
            elif fresh:
                cases[loop_id] = self.FACTS
            else:
                cases[loop_id] = self.REPEAT
        return cases

    def write_all(self, plan):
        cases = self._cases(plan)
        self._refuse_busy(plan, cases)      # A1/D1: before any row exists
        for source in plan:
            case = (cases.get(source.entity_id)
                    if source.entity_type == "loop" else None)
            if case == self.REPEAT:
                continue                # a pure rename repeat writes nothing
            if case == self.FACTS and source.kind in ("installed", "job0"):
                continue                # E1: the binding and the run stand
            if source.entity_type == "loop":
                self._event(source, unique=True)
            elif not self._event(source):
                continue                # a journal keeps its duplicate rule
            if source.kind == "installed":
                unnamed = self._h.import_installed(
                    self._conn, source.entity_id, source.document,
                    self._ledger.current_revision(self._conn, "loop",
                                                  source.entity_id))
            elif source.kind == "delivered":
                unnamed = self._h.import_findings(self._conn, source.entity_id,
                                                  source.document)
            elif source.kind == "inbox":
                unnamed = self._h.import_inbox(self._conn, source.entity_id,
                                               source.document)
            elif source.kind == "job0":
                unnamed = self._h.import_job0(
                    self._conn, source.entity_id, source.document,
                    self._ledger.current_revision(self._conn, "loop",
                                                  source.entity_id),
                    state_dir=source.state_dir)
            else:
                unnamed = self._h.import_journal_file(
                    self._conn, Path(source.path), source.raw, source.sha256)
            if unnamed:
                source.unnamed = sorted(set(source.unnamed) | set(unnamed))
        directories = {source.entity_id: source.state_dir for source in plan
                       if source.kind != "journal"}
        for loop_id in sorted({source.entity_id for source in plan
                               if source.entity_type == "loop"}):
            current = self._ledger.current_revision(self._conn, "loop", loop_id)
            self._conn.execute(
                "UPDATE loop_state SET revision=?, updated_at=? WHERE loop_id=?",
                (current, utc_now(), loop_id))
            self._h._gate(self._conn, loop_id)
            if cases.get(loop_id) in (self.CROSS, self.FILES) \
                    and loop_id in directories:
                self._same_answer(loop_id, Path(directories[loop_id]))

    def _refuse_busy(self, plan, cases):
        """A1, D1: an import that applies a binding or a run for a loop refuses
        while that loop's queue is unfinished.

        A bind that was claimed before its file went away (or one still
        waiting) would be applied by the next tick over the rows this import
        writes, and the session the files name would come out `not_bound`. So
        the crossing waits until the loop's own folder holds nothing
        unfinished — a request file, a live reserve, or a row with no final
        answer — exactly as `_at_work` refuses a busy root. A repeat brings
        nothing (N1) and a facts-only crossing touches neither the binding nor
        the run (E1), so neither waits.
        """
        entries, error = _spool_entries(self._store.spool,
                                        _rows_from(self._conn))
        if error:
            _refuse("import", ifc.LOCK_HELD,
                    f"{error}; the import cannot tell what is waiting, so it "
                    f"changes nothing")
        waiting = [one for one in entries if one["kind"] != "settled"]
        if not waiting:
            return
        for loop_id in sorted({source.entity_id for source in plan
                               if source.entity_type == "loop"
                               and cases.get(source.entity_id)
                               in (self.CROSS, self.FILES)}):
            folder = sid_for(loop_id)
            mine = [one for one in waiting
                    if one["sid"] == folder
                    or (one["loop_id"] and _same_loop(one["loop_id"], loop_id))]
            if not mine:
                continue
            entry = min(mine, key=lambda one: (one["number"], one["name"]))
            text = _unfinished(entry)
            if entry["kind"] == "row":
                _refuse("import", ifc.LOCK_HELD,
                        f"{loop_id}: the queue is at work — {text}; "
                        f"{way_out(text, store=str(self._store.db))}")
            _refuse("import", ifc.LOCK_HELD,
                    f"{loop_id}: the queue is at work — {text} is unfinished; "
                    f"run `loopctl.py tick` until the queue is empty, then "
                    f"import again")

    @staticmethod
    def _event_base(source):
        """The event of these bytes at this path: the name a repeat is told by."""
        return "import-%s-%s" % (hashlib.sha256(
            ("%s|%s" % (source.entity_id, source.path)).encode("utf-8")
        ).hexdigest()[:16], source.sha256[:8])

    def _fresh(self, source):
        """True when no event of these bytes at this path exists yet."""
        return self._conn.execute(
            "SELECT 1 FROM events WHERE id=? OR id LIKE ?",
            (self._event_base(source), self._event_base(source) + "-%")
        ).fetchone() is None

    def _next_event_id(self, source):
        """A new event for an applied source, whatever its bytes (C1 rule 2).

        The same bytes applied a second time (a kill between commit and marker,
        or an installed.json put back beside the store) is a new application,
        never a duplicate: the first keeps its name, the next gets `-2`, `-3`.
        """
        base = self._event_base(source)
        candidate, number = base, 1
        while self._conn.execute("SELECT 1 FROM events WHERE id=?",
                                 (candidate,)).fetchone() is not None:
            number += 1
            candidate = "%s-%d" % (base, number)
        return candidate

    def _same_answer(self, loop_id, state_dir):
        """I1: files mode's own answer before, the store's gate after.

        The question is the hook's (C1 rule 3): the session the files name, over
        every loop of it — not the row's own facts alone (B1). An installed.json
        without a session_id is judged for its own loop only, so another loop's
        block never refuses that crossing. A pure rename repeat asks nothing
        (N1).
        """
        status, document = _installed(state_dir)
        session = document.get("session_id") if status == "ok" else None
        module = _loopctl_module()
        try:
            if module is None:
                was = (False, "files_decision_unavailable")
            elif session:
                was = _gate_files(self._store.loop_root, session)
            else:
                was = module.files_decision(state_dir)
        except Exception as exc:            # an exception there is blocked
            was = (False, "files_decision raised %s: %s"
                   % (type(exc).__name__, exc))
        loops = self._h.snapshot_part(self._conn).get("loops") or {}
        mine = loops if session else (
            {loop_id: loops[loop_id]} if loop_id in loops else {})
        rows = _rows_from(self._conn)
        bound, ok, reason = _gate_loops(self._store.spool, mine, session,
                                        None if session else loop_id, rows,
                                        now_ms())
        now = (ok, reason) if bound else (True, "not_bound")
        if not was[0] and now[0]:
            # I1: blocked before, open after. The store may be stricter (its
            # queue, or a loop the files do not name), but it may never take
            # over an answer the files do not give.
            _refuse("import", ifc.REQUEST_INVALID,
                    f"{state_dir}: files mode answered {was[1]!r} and the "
                    f"imported store answers {now[1]!r}; the import takes over "
                    f"what files mode used, or it refuses")

    def _event(self, source, unique=False):
        current = self._ledger.current_revision(self._conn, source.entity_type,
                                                source.entity_id)
        event = ifc.Event(
            event_id=(self._next_event_id(source) if unique
                      else self._event_base(source)),
            kind="import", entity_type=source.entity_type,
            entity_id=source.entity_id, at=utc_now(), actor=GOVERNOR,
            actor_role=GOVERNOR, evidence_hash=source.sha256,
            payload=dict({"file": Path(source.path).name,
                          "sha256": source.sha256, "path": source.path},
                         **({"kept": source.kept} if source.kept else {})))
        try:
            self._ledger.append(self._conn, event, current)
        except ifc.InterfaceRefused as exc:
            if exc.code != ifc.DUPLICATE_EVENT:
                raise
            return False
        return True


_FINDING_FIELDS = {"kind", "key", "first_seen", "at", "cleared_at", "severity",
                   "trigger", "wire", "reason", "by", "clear_count", "channel",
                   "session_id", "cwd", "title", "body"}


def _finding_extras(row, *, delivered=True):
    """What one delivered/inbox row holds and no column can: kept whole.

    A wrong-typed integer field (including `at`) and — for a delivered row — a
    finding kind this store does not know are kept, with their kind and key, so
    nothing is cut and nothing is only named (review C). An inbox row's `kind`
    is its severity label and has a column (`toast`), so it is not unknown.
    """
    extra = {name: row[name] for name in row if name not in _FINDING_FIELDS}
    for field in ("first_seen", "cleared_at", "clear_count", "at"):
        value = row.get(field)
        if value is not None and (isinstance(value, bool) or
                                  not isinstance(value, int)):
            extra[field] = value
    kind = row.get("kind")
    if delivered and kind is not None and kind not in ("pending", "clear",
                                                       "toast"):
        extra["kind"] = kind
        if "key" in row:
            extra["key"] = row["key"]
    return extra


# -- the readers: one place owns the mapping from a file to its rows ----------


def _parse_jsonl(raw):
    """One pass, lines end at \n only (review C.14); a cut line is kept whole."""
    rows = []
    for line in raw.decode("utf-8", "replace").split("\n"):
        if not line.strip():
            continue
        try:
            rows.append(json.loads(line))
        except ValueError:
            rows.append({"kind": "unparseable", "raw": line})
    return rows


def _insert_if_absent(conn, table, values):
    """A row by its id: present ones are not written again (review C.10)."""
    names = ", ".join(values)
    marks = ", ".join("?" for _ in values)
    conn.execute(
        f"INSERT INTO {table}({names}) SELECT {marks} WHERE NOT EXISTS "
        f"(SELECT 1 FROM {table} WHERE id=?)",
        tuple(values.values()) + (values["id"],))


def _import_installed(self, conn, loop_id, installed, current):
    columns, unnamed = {}, sorted(set(installed) - set(INSTALLED_COLUMNS))
    for name in INSTALLED_COLUMNS:
        if name in installed:
            value = installed[name]
            if name in INSTALLED_NUMERIC_COLUMNS:
                # a numeric text is read as files mode reads it (int(text))
                columns[name] = _int_or(value, None)
            elif name in INSTALLED_JSON_COLUMNS:
                columns[name] = _json_text(value)
            else:
                columns[name] = value
    age = columns.get("job0_max_age_ms")
    if isinstance(age, int) and not isinstance(age, bool) and age < 0:
        # I3: the row's CHECK would say it in SQL; the import says it by name
        _refuse("import", ifc.REQUEST_INVALID,
                f"{loop_id}: job0_max_age_ms {age} is negative; files mode "
                f"reads it as an age, and an age is never below zero")
    keys = columns.get("stop_keys")
    if keys is not None:
        _keys = _as_list(_loads(keys) if isinstance(keys, str) else keys)
        if any(not isinstance(one, str) or not one for one in _keys):
            _refuse("import", ifc.REQUEST_INVALID,
                    f"{loop_id}: stop_keys carries a value that is not a key "
                    f"({_keys!r}); a finding key is text")
    spec_hash = installed.get("spec_sha256") or state_hash(
        installed.get("spec") or {})
    columns.update({"loop_id": loop_id, "spec_hash": spec_hash,
                    "spec_path": installed.get("spec_path"),
                    "state": LOOP_STATE, "revision": current,
                    "updated_at": utc_now()})
    columns.setdefault("session_id", loop_id)
    row = conn.execute("SELECT revision FROM loop_state WHERE loop_id=?",
                       (loop_id,)).fetchone()
    if row is None:
        names = ", ".join(columns)
        marks = ", ".join("?" for _ in columns)
        conn.execute(f"INSERT INTO loop_state({names}) VALUES({marks})",
                     tuple(columns.values()))
    else:
        assignments = ", ".join("%s=?" % name for name in columns)
        conn.execute(f"UPDATE loop_state SET {assignments} WHERE loop_id=?",
                     tuple(columns.values()) + (loop_id,))
    self._jobs(conn, loop_id, installed.get("jobs") or [])
    return unnamed


def _import_findings(self, conn, loop_id, rows):
    unspecified = []
    for index, row in enumerate(rows):
        if not isinstance(row, dict):
            unspecified.append("row %d: not an object" % index)
            continue
        kind = {"pending": "delivered", "clear": "cleared",
                "toast": "toast"}.get(row.get("kind"))
        if kind is None:
            # kept whole, in the row's payload (review C.14)
            kept = _insert_unparseable(conn, loop_id, row, index)
            unspecified.append("row %d: kind %r (kept as %s)"
                               % (index, row.get("kind"), kept))
            continue
        key = _storable(row.get("key")) or ""
        at = row.get("at")
        at = at if isinstance(at, int) and not isinstance(at, bool) else None
        kept_payload = {}
        finding_id = "F-" + hashlib.sha256(
            ("%s|import|%s|%s|%s|%d" % (loop_id, kind, key, at, index)).encode(
                "utf-8")).hexdigest()[:24]
        values = {"id": finding_id, "loop_id": loop_id, "kind": kind,
                  "key": key, "first_seen": row.get("first_seen"), "at": at,
                  "cleared_at": row.get("cleared_at"),
                  "severity": _storable(row.get("severity")),
                  "trigger_name": _storable(row.get("trigger")),
                  "wire": _storable(row.get("wire")),
                  "reason": _storable(row.get("reason")),
                  "cleared_by": _storable(row.get("by")),
                  "clear_count": row.get("clear_count"),
                  "channel": _storable(row.get("channel")),
                  "toast": _storable(row.get("kind")),
                  "session_id": _storable(row.get("session_id")),
                  "cwd": _storable(row.get("cwd")),
                  "title": _storable(row.get("title")),
                  "body": _storable(row.get("body")), "payload": None}
        for field in ("first_seen", "cleared_at", "clear_count"):
            value = values[field]
            if value is not None and (isinstance(value, bool) or
                                     not isinstance(value, int)):
                kept_payload[field] = row.get(field)
                values[field] = None
        known = {"kind", "key", "first_seen", "at", "cleared_at", "severity",
                 "trigger", "wire", "reason", "by", "clear_count", "channel",
                 "session_id", "cwd", "title", "body"}
        for field in row:
            if field not in known:
                kept_payload[field] = row[field]
        values.pop("payload", None)
        if kept_payload:
            unspecified.append("row %d: %s (kept in the import event)"
                               % (index, ", ".join(sorted(kept_payload))))
        _insert_if_absent(conn, "loop_findings", values)
    return unspecified


def _tolerant_json(raw):
    """A JSON object, or {} when the bytes are not one (a broken run)."""
    try:
        document = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return {}
    return document if isinstance(document, dict) else {}


def _int_or(value, default):
    """A whole number, or the default (a numeric text counts, as files reads it)."""
    if isinstance(value, bool) or value is None:
        return default
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return int(value)
    try:
        return int(str(value).strip())
    except (TypeError, ValueError):
        return default


def _base_read_json(path, default=None):
    try:
        return json.loads(Path(path).read_text("utf-8"))
    except (OSError, ValueError, UnicodeDecodeError):
        return default


def _base_read_jsonl(path):
    """The base's reader: a line that does not parse is skipped, not fatal."""
    rows = []
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as handle:
            for line in handle:
                line = line.strip()
                if not line:
                    continue
                try:
                    row = json.loads(line)
                except ValueError:
                    continue
                if isinstance(row, dict):
                    rows.append(row)
    except OSError:
        return []
    return rows


def finding_key(finding):
    """The base's identity key, so the escalations fallback hashes the same."""
    payload = json.dumps(
        {"trigger": finding.get("trigger"), "wire": finding.get("wire"),
         "evidence": finding.get("evidence") or {}},
        sort_keys=True, default=str)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:12]


def _files_stop_keys(state_dir, run):
    """Stop keys exactly as `files_decision` reads them (review B2)."""
    if isinstance(run, dict) and "stop_keys" in run:
        return [key for key in _as_list(run.get("stop_keys")) if key]
    keys = []
    for row in _base_read_jsonl(Path(state_dir) / "wirewatch" /
                                "escalations.jsonl"):
        if row.get("severity") == "stop":
            keys.append(row.get("key") or finding_key(row))
    return keys


def _files_row(state_dir):
    """(row, cleared) as files mode would read them, before the rename."""
    state = Path(state_dir)
    installed = _base_read_json(state / "installed.json", {}) or {}
    run = _base_read_json(state / "job0" / "last_run.json", {}) or {}
    row = {"finished_at": run.get("finished_at"),
           "job0_max_age_ms": _int_or(installed.get("job0_max_age_ms"),
                                      600_000) or 600_000,
           "job0_verdict": run.get("verdict"),
           "job0_reason": run.get("reason"),
           "stop_keys": _files_stop_keys(state, run)}
    cleared = {one.get("key") for one in _base_read_jsonl(
        state / "delivered.jsonl") if one.get("kind") == "clear"}
    return row, cleared


def _insert_unparseable(conn, loop_id, row, index):
    """A finding-ish row nothing can classify: kept whole, named by what it is.

    Its kind and key are not lost: the key is the row's own, and the kind is
    written into the row's reason as well as the import event's kept payload.
    """
    key = row.get("key")
    key = key if isinstance(key, str) and key else "unparsed-%d" % index
    finding_id = "F-" + hashlib.sha256(
        ("%s|opaque|%d|%s" % (loop_id, index, json.dumps(row, sort_keys=True,
                                                         default=str))).encode(
            "utf-8")).hexdigest()[:24]
    _insert_if_absent(conn, "loop_findings", {
        "id": finding_id, "loop_id": loop_id, "kind": "delivered", "key": key,
        "reason": "unparsed kind: %r" % (row.get("kind"),)})
    return finding_id


def _import_inbox(self, conn, loop_id, rows):
    unspecified = []
    for index, row in enumerate(rows):
        if not isinstance(row, dict):
            unspecified.append("row %d: not an object" % index)
            continue
        key = _storable(row.get("key")) or ""
        at = row.get("at")
        at = at if isinstance(at, int) and not isinstance(at, bool) else None
        finding_id = "F-" + hashlib.sha256(
            ("%s|inbox|%s|%s|%d" % (loop_id, key, at, index)).encode(
                "utf-8")).hexdigest()[:24]
        kept = {field: row[field] for field in row
                if field not in ("key", "at", "channel", "kind", "session_id",
                                 "cwd", "title", "body")}
        if kept:
            unspecified.append("row %d: %s (kept in the import event)"
                               % (index, ", ".join(sorted(kept))))
        _insert_if_absent(conn, "loop_findings", {
            "id": finding_id, "loop_id": loop_id, "kind": "toast", "key": key,
            "at": at, "channel": _storable(row.get("channel")),
            "toast": _storable(row.get("kind")),
            "session_id": _storable(row.get("session_id")),
            "cwd": _storable(row.get("cwd")),
            "title": _storable(row.get("title")),
            "body": _storable(row.get("body"))})
    return unspecified


def _import_job0(self, conn, loop_id, run, current, state_dir=None):
    if not isinstance(run, dict):
        _refuse("import", ifc.REQUEST_INVALID,
                "job0/last_run.json is not an object")
    columns, unnamed, kept = {}, [], {}
    stop_keys_given = "stop_keys" in run
    for name, value in run.items():
        column = JOB0_COLUMNS.get(name)
        if column is None:
            kept[name] = value
            unnamed.append(name)
            continue
        if column in ("session_id", "job0_max_age_ms"):
            # the binding owns these; the run's copy never wins and is not a
            # lost value (B1/B2)
            continue
        if column in JOB0_JSON_COLUMNS:
            columns[column] = _json_text(value)
        elif isinstance(value, (str, int, float)) or value is None:
            columns[column] = value
        else:
            kept[name] = value        # a wrong-typed value is kept, not cut
            unnamed.append(name)
    if not stop_keys_given and state_dir is not None:
        # what files_decision would have used: the escalations file's stops
        columns["stop_keys"] = _json_text(_files_stop_keys(state_dir, run))
    keys = _as_list(_loads(columns["stop_keys"])) if "stop_keys" in columns \
        else []
    if any(not isinstance(one, str) or not one for one in keys):
        _refuse("import", ifc.REQUEST_INVALID,
                f"{loop_id}: stop_keys carries a value that is not a key "
                f"({keys!r}); a finding key is text")
    row = self._row(conn, loop_id)
    if row is not None and row["finished_at"] is not None:
        incoming = columns.get("finished_at")
        verdict = run.get("verdict")
        if not isinstance(incoming, (int, float)) \
                or isinstance(incoming, bool) \
                or incoming < int(row["finished_at"]):
            # I2: the store's run is newer; an OLDER file is not a second run
            # but a stale copy, and the import refuses by name. Equal bytes
            # put back are applied (C1, rule 1): the row keeps the same run.
            _refuse("import", ifc.REQUEST_INVALID,
                    f"{loop_id}: the store holds a run finished at "
                    f"{row['finished_at']}, and this last_run.json is older "
                    f"({incoming!r}); an import never turns a newer run back")
        if int(incoming) == int(row["finished_at"]) and (
                verdict != row["job0_verdict"]
                or sorted(keys) != sorted(_as_list(row["stop_keys"]))):
            # E2: the same stamp is the same run — only when it says the same
            # thing. A different verdict or other stop keys at the same
            # millisecond would overwrite a run the store has already judged.
            _refuse("import", ifc.REQUEST_INVALID,
                    f"{loop_id}: the store holds a run finished at "
                    f"{row['finished_at']} saying {row['job0_verdict']!r} with "
                    f"stop keys {_as_list(row['stop_keys'])!r}; this "
                    f"last_run.json has the same stamp and says {verdict!r} "
                    f"with {keys!r} — the same stamp is the same run, or the "
                    f"import refuses")
    finished = columns.get("finished_at")
    if isinstance(finished, (int, float)) and not isinstance(finished, bool):
        columns["finished_at"] = int(min(finished, now_ms()))
    columns["revision"] = current
    columns["updated_at"] = utc_now()
    assignments = ", ".join("%s=?" % name for name in columns)
    conn.execute(f"UPDATE loop_state SET {assignments} WHERE loop_id=?",
                 tuple(columns.values()) + (loop_id,))
    verdict = run.get("verdict")
    conn.execute("UPDATE loop_jobs SET state=?, outcome=?, reason=?, at=? "
                 "WHERE loop_id=? AND job_no=0",
                 ("failed" if verdict in UNKNOWN_VERDICTS else "done",
                  verdict if verdict in VERDICTS else None,
                  _storable(run.get("reason")), utc_now(), loop_id))
    return unnamed


def _import_journal_file(self, conn, path, raw, digest):
    """One journal in one pass: position + line hash is the identity (R8).

    A line is the same line only at the same position with the same bytes; such
    a line is skipped (a repeat after a kill writes nothing twice). Any other
    line gets the next seq, so a file re-created at the same path after its
    first import lands beside the old rows instead of overwriting them. The
    old `journal_seq` is kept in the row's payload.
    """
    journal_id = str(path.resolve().parent)
    unspecified = []
    stored = {int(row["seq"]): row["id"] for row in conn.execute(
        "SELECT seq, id FROM journal_entries WHERE source='runner' AND "
        "journal_id=?", (journal_id,))}
    row = conn.execute("SELECT MAX(seq) FROM journal_entries WHERE "
                       "source='runner' AND journal_id=?",
                       (journal_id,)).fetchone()
    next_seq = (int(row[0]) + 1) if row is not None and row[0] is not None \
        else 0
    for number, line in enumerate(raw.decode("utf-8", "replace").split("\n")):
        if line.endswith("\r"):
            line = line[:-1]
        if not line.strip():
            continue
        line_hash = hashlib.sha256(line.encode("utf-8")).hexdigest()
        identity = "J-" + hashlib.sha256(
            ("%s|%s|%d|%s" % (journal_id, str(path), number, line_hash)).encode(
                "utf-8")).hexdigest()[:24]
        if stored.get(number) == identity:
            continue                       # the identical line, same position
        try:
            record = json.loads(line)
        except ValueError:
            record = {"event": "journal_line_unparseable", "raw": line}
        if not isinstance(record, dict):
            record = {"event": "journal_line_unparseable",
                      "raw": json.dumps(record)}
        seq = next_seq
        next_seq += 1
        old_seq = record.get("journal_seq")
        kept = {}
        if old_seq is not None and old_seq != seq:
            kept["journal_seq"] = old_seq
        columns = {"source": "runner", "journal_id": journal_id, "seq": seq,
                   "event": _storable(record.get("event")) or "note",
                   "at": _storable(record.get("at")) or utc_now(),
                   "imported_from": str(path), "imported_sha256": digest,
                   "line": number + 1}
        for name, value in record.items():
            if name in ("journal_seq", "event", "at", "line"):
                if name in ("journal_seq", "line") and value is not None \
                        and value != seq:
                    kept[name] = value
                continue
            if name in ("source", "journal_id"):
                # the line's own word for where it came from, kept in full
                kept[name] = value
                continue
            name = JOURNAL_ALIASES.get(name, name)
            if name == "payload":
                kept["payload"] = value
                continue
            if name in JOURNAL_TEXT_COLUMNS:
                if isinstance(value, (dict, list)):
                    kept[original_name(record, name)] = value
                    columns[name] = None
                else:
                    columns[name] = _storable(value)
            elif name in JOURNAL_INT_COLUMNS:
                if isinstance(value, int) and not isinstance(value, bool):
                    columns[name] = value
                else:
                    kept[original_name(record, name)] = value
                    columns[name] = None
            elif name in JOURNAL_REAL_COLUMNS:
                if isinstance(value, (int, float)) and not isinstance(value, bool):
                    columns[name] = value
                else:
                    kept[original_name(record, name)] = value
                    columns[name] = None
            elif name in JOURNAL_FLAG_COLUMNS:
                if value is True or value is False:
                    columns[name] = 1 if value else 0
                else:
                    kept[original_name(record, name)] = value
                    columns[name] = None
            else:
                kept[name] = value
        if kept:
            columns["payload"] = _json_text(kept)
            unspecified.append("line %d: %s (kept)" % (number + 1,
                                                       ", ".join(sorted(kept))))
        columns["id"] = identity
        _insert_if_absent(conn, "journal_entries", columns)
        stored[seq] = identity
    return unspecified


def original_name(record, column):
    """The record's own spelling of a column (the alias, when one was used)."""
    for name in record:
        if JOURNAL_ALIASES.get(name, name) == column:
            return name
    return column


def _rename_imported(path):
    """Keep the old file under a fresh name; an older one is never deleted."""
    path = Path(path)
    if not path.is_file():
        return path.with_name(path.name + IMPORT_SUFFIX)
    target = path.with_name(path.name + IMPORT_SUFFIX)
    number = 2
    while target.exists():
        target = path.with_name("%s%s.%d" % (path.name, IMPORT_SUFFIX, number))
        number += 1
    try:
        os.replace(str(path), str(target))
    except OSError as exc:
        _refuse("import", ifc.SCHEMA_REFUSED,
                f"{path} was imported but cannot be renamed: "
                f"{type(exc).__name__}: {exc}")
    return target


# The import readers live on the handlers, so one place owns the mapping.
LoopHandlers.import_installed = _import_installed
LoopHandlers.import_findings = _import_findings
LoopHandlers.import_inbox = _import_inbox
LoopHandlers.import_job0 = _import_job0
LoopHandlers.import_journal_file = _import_journal_file
