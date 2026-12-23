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
    """The mode the import wrote down, or None when there is none."""
    path = marker_path(loop_root)
    if not path.is_file():
        return None
    try:
        body = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, UnicodeDecodeError) as exc:
        _refuse("mode", ifc.SCHEMA_REFUSED,
                f"{path} cannot be read ({type(exc).__name__}); the mode is "
                f"unknown, which is never files")
    if not isinstance(body, dict) or not isinstance(body.get("store"), str) \
            or not body["store"]:
        _refuse("mode", ifc.SCHEMA_REFUSED,
                f"{path} is not a store marker: it names no store")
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
                f"there; nothing is read as files")
    return Store(MODE_CONTROL, root, path)


def mode_of(loop_root, *, control_db=None):
    return store_for(loop_root, control_db=control_db).mode


def write_marker(loop_root, db, import_id, at=None):
    """Write the mode down, atomically, before any file is renamed."""
    body = {"schema": MARKER_SCHEMA, "store": str(Path(db)),
            "import_id": str(import_id), "at": utc_now(at)}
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
    max_age = row["job0_max_age_ms"] or 600_000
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


def _job0_is_newer(stored, incoming):
    """True only when this run finished strictly after the stored one.

    A fact is applied by the order of the run, never by the order the requests
    happened to arrive (review R5): an older line that reaches the store late
    (a retried request, a batch that crossed a tick boundary) is journalled and
    changes nothing, and an equal `finished_at` from another run is the same.
    """
    if isinstance(incoming, bool) or not isinstance(incoming, (int, float)):
        return False                       # no stamp never overwrites a run
    if isinstance(stored, bool) or not isinstance(stored, (int, float)):
        return True                        # nothing stored yet: this is the run
    return incoming > stored


def _stale_job0(row, at_ms):
    if row is None or not isinstance(row["finished_at"], (int, float)):
        return True
    max_age = row["job0_max_age_ms"] or 600_000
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
        """One named part of the board: the loops and their journals."""
        return {"loops": self._loops(conn), "journals": self._journals(conn)}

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
        expected = self._expected(payload, "loop_bind")
        current = self._cas(conn, ledger, loop_id, expected, "loop_bind")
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
        return {"verb": "loop_bind", "loop_id": loop_id,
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
        # a fact, not an edit (review B10): no expected revision, so a stop
        # found between two ticks is never a lost update. It does not move the
        # register bind/clear compare with (review R7).
        verdict = _storable(run.get("verdict"))
        current = int(row["revision"] or 0)
        incoming = run.get("finished_at")
        take = _job0_is_newer(row["finished_at"], incoming)
        self._append(conn, ledger, request, "job0", "decision", "loop", loop_id,
                     {"verb": "loop_job0", "verdict": verdict,
                      "stops": run.get("stops"),
                      "stop_keys": _as_list(run.get("stop_keys")),
                      "applied": take,
                      **({} if take else {"why": "older_or_equal_run"})})
        if not take:
            # journalled, and no state changes: a run that finished no later
            # than the stored one (an older line applied late, or an equal
            # stamp from another run) never overwrites the newer facts
            return {"verb": "loop_job0", "loop_id": loop_id,
                    "revision": current, "applied": False,
                    "why": "older_or_equal_run", "unnamed": [], "new": 0}
        columns, unknown = {}, []
        for name, value in run.items():
            column = JOB0_COLUMNS.get(name)
            if column is None:
                unknown.append(name)
                continue
            if column in JOB0_JSON_COLUMNS:
                value = _json_text(value)
            columns[column] = value
        columns["updated_at"] = utc_now(self._clock())
        columns["state"] = "drifted" if verdict == "DRIFT" else LOOP_STATE
        assignments = ", ".join("%s=?" % name for name in columns)
        conn.execute(f"UPDATE loop_state SET {assignments} WHERE loop_id=?",
                     tuple(columns.values()) + (loop_id,))
        new = self._deliver(conn, loop_id, payload.get("deliver"),
                            run.get("finished_at"))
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
        expected = self._expected(payload, "loop_clear")
        current = self._cas(conn, ledger, loop_id, expected, "loop_clear")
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
        conn.execute("UPDATE loop_state SET revision=?, updated_at=? WHERE "
                     "loop_id=?", (current + 1, utc_now(self._clock()),
                                   loop_id))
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

    def _cas(self, conn, ledger, loop_id, expected, call):
        """The register an edit compares with: the row's revision.

        Facts append events and never move this value (review R7), so a job0
        that lands between a bind and the tick that applies the bind does not
        make the bind look stale.
        """
        row = self._row(conn, loop_id)
        current = int(row["revision"] or 0) if row is not None else 0
        if expected != current:
            _refuse(call, ifc.STALE_REVISION,
                    f"expected revision {expected}, the store is at {current} "
                    f"for loop {loop_id}")
        return current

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
        # a fixed-width nanosecond clock then the random part, so request ids
        # sort in the order they were written (review B12), also inside one
        # second and between two processes as far as the clock allows
        request_id = "%020d-%s" % (time.time_ns(), uuid.uuid4().hex[:8])
        # the spool's register revision is the tickets' and rulings' one; a
        # loop has none, so the request carries 0 and its own CAS travels in
        # the payload as expected_revision
        request = ifc.StateRequest(request_id=request_id, sid=str(sid),
                                   verb=verb, register_revision=0,
                                   payload=body, requested_at=utc_now())
        path = state_service.write_request(self.store.spool, request)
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
    """A restore the board names (a drill id or an object) blocks; else None."""
    if not isinstance(snapshot, dict):
        return None
    drill = snapshot.get("unaccepted_restore")
    if isinstance(drill, dict):
        drill = drill.get("drill_id") or drill.get("id") or "unnamed"
    if drill:
        return "a restore is not accepted: accept_restored (%s)" % drill
    return None


def restore_block(conn=None, snapshot=None):
    """The one seam for PR 178's restore: None, or the way out, `accept_restored`.

    PR 178 brings `resume.unaccepted_restore(conn)` -> None or the drill id, and
    its `_claim` holds handler verbs in the spool (received, not refused) while
    a restore is not accepted, to run after `accept_restored`. With a store
    connection this asks that one function; without one it reads what the board
    names (`unaccepted_restore`). Neither is in this base today, so the answer
    is None and nothing is blocked; `gate` and `import` already call this, and
    the lead connects the two at the merge.
    """
    if conn is not None:
        module = _resume_module()
        if module is not None:
            try:
                drill = module.unaccepted_restore(conn)
            except Exception:
                drill = None
            if drill:
                return "a restore is not accepted: accept_restored (%s)" % drill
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


def _pending_reason(spool_root, session, loop_ids):
    """(ok, reason): an unanswered loop_bind or loop_job0 is never a clear.

    Reads the one queue: a request file without its answer file, of a verb that
    writes the loop's state, for this session or one of these loops. A queue that
    cannot be listed refuses.
    """
    root = Path(spool_root)
    if not root.is_dir():
        return True, None                 # nothing was ever submitted
    try:
        folders = sorted(root.iterdir())
    except OSError as exc:
        return False, "spool_unreadable: %s: %s" % (type(exc).__name__, exc)
    wanted_loops = {os.path.normcase(str(one)) for one in loop_ids if one}
    for folder in folders:
        if not folder.is_dir():
            continue
        try:
            # one listing per folder; an answer is matched by name without
            # opening either file, so the gate's cost does not grow with the
            # answered queue (D)
            names = [one.name for one in folder.iterdir()]
        except OSError as exc:
            return False, "spool_unreadable: %s: %s" % (type(exc).__name__, exc)
        answered = {name[4:-5] for name in names
                    if name.startswith("ans-") and name.endswith(".json")}
        pending = [name for name in names
                   if name.startswith("req-") and name.endswith(".json")
                   and name[4:-5] not in answered]
        for name in sorted(pending):
            path = folder / name
            try:
                body = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError, UnicodeDecodeError):
                return False, "spool_unreadable: %s" % path
            if not isinstance(body, dict):
                return False, "spool_unreadable: %s" % path
            verb = body.get("verb")
            payload = body.get("payload") if isinstance(body.get("payload"),
                                                         dict) else {}
            if verb == "loop_bind":
                who = str(payload.get("installed", {}).get("session_id")
                          if isinstance(payload.get("installed"), dict)
                          else payload.get("session_id") or "")
                if session and who.casefold() == str(session).casefold():
                    return False, "pending:loop_bind:%s" % path.name
                continue
            if verb == "loop_job0":
                loop_id = os.path.normcase(str(payload.get("loop_id") or ""))
                if loop_id and loop_id in wanted_loops:
                    return False, "pending:loop_job0:%s" % path.name
                continue
            if verb in ("loop_clear", "loop_notify", "journal_append"):
                loop_id = os.path.normcase(str(payload.get("loop_id") or ""))
                if verb == "loop_clear" and loop_id in wanted_loops:
                    return False, "pending:loop_clear:%s" % path.name
    return True, None


def way_out(reason):
    """The one sentence a refusal must carry: how the reader gets unstuck.

    A snapshot nobody ticks is not a stop to clear, and a broken spool file is
    not a finding to clear either; each refusal names its own way out (D).
    """
    text = str(reason)
    if text.startswith(("snapshot_missing", "snapshot_unreadable",
                        "snapshot_no_payload", "snapshot_future",
                        "snapshot_stale")):
        return ("no governor is ticking: run `python loopctl.py tick "
                "--control-db <the store>`, then retry")
    if text.startswith("spool_unreadable:"):
        path = text.split(":", 1)[1].strip()
        return ("the queue holds a file that cannot be read: %s — move it away "
                "(rename it out of the spool), then retry" % path)
    if text.startswith("pending:"):
        return ("a request is still unanswered: run `python loopctl.py tick` so "
                "the governor applies it, then retry")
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
    if text.startswith("restore_not_accepted"):
        return "a restore is in the store: run `accept_restored` for it, then retry"
    if "never reads as files" in text or text.startswith(
            ("loop_part", "store_missing")):
        return "the store cannot be trusted: run `python loopctl.py tick` and retry"
    return None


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

    try:
        snapshot = state_service.read_snapshot(found.state_root)
    except Exception as exc:                      # a snapshot nobody can read
        return False, "snapshot_unreadable: %s" % type(exc).__name__
    if snapshot.reason in GATE_UNREADABLE:
        return False, snapshot.reason
    if snapshot.stale:
        return False, "snapshot_stale:tick=%s" % snapshot.tick
    part = ((snapshot.payload or {}).get("parts") or {}).get("loop")
    if part is None:
        return False, "loop_part_missing"
    if not isinstance(part, dict):
        return False, "loop_part_malformed"
    if part.get("unreadable"):
        return False, "loop_part_unreadable:%s" % part.get("unreadable")
    loops = part.get("loops")
    if not isinstance(loops, dict):
        return False, "loop_part_malformed"

    blocked = restore_block(snapshot=part)
    if blocked:
        return False, blocked

    wanted = (os.path.normcase(str(Path(state_dir).expanduser().resolve()))
              if state_dir else None)
    matches = []
    for loop_id, entry in sorted(loops.items()):
        if not isinstance(entry, dict):
            return False, "loop_part_malformed"
        bound = str(entry.get("session_id") or "")
        entry_dir = os.path.normcase(str(entry.get("state_dir")
                                         or entry.get("loop_id") or loop_id))
        if session and bound.casefold() == str(session).casefold():
            matches.append(entry)
            continue
        if wanted and (os.path.normcase(str(loop_id)) == wanted
                       or entry_dir == wanted):
            matches.append(entry)
    ok, reason = _pending_reason(found.spool, session,
                                 [entry.get("loop_id") for entry in matches]
                                 or [state_dir])
    if not ok:
        return False, reason
    if not matches:
        if wanted is not None:
            # an explicit dir the store does not know is not "unbound": it is a
            # question the store cannot answer, and an unanswered gate blocks
            return False, "loop_unknown:%s" % state_dir
        return True, "not_bound"
    at_ms = now_ms()
    allowed_reason = "ok"
    for entry in matches:
        allowed, reason = _decide_entry(entry, at_ms)
        if not allowed:
            return False, reason
        if len(matches) == 1:
            allowed_reason = reason      # one loop answers with its own words
    return True, allowed_reason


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
    except Exception:                      # no loopctl on the path: never an allow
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
                 rename=True, commands=None):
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
    importer = _Importer(handle)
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
        write_marker(root, db, import_id)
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
                document = _parse_json(raw, path, "import")
                if not isinstance(document, dict):
                    _refuse("import", ifc.REQUEST_INVALID,
                            f"{path} is not a job0 run")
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

    def __init__(self, ledger):
        self._ledger = ledger
        self._conn = ledger.connection()
        self._h = LoopHandlers()

    def write_all(self, plan):
        for source in plan:
            if not self._event(source):
                continue                # this file was imported by an earlier run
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
                                                  source.entity_id))
            else:
                unnamed = self._h.import_journal_file(
                    self._conn, Path(source.path), source.raw, source.sha256)
            if unnamed:
                source.unnamed = sorted(set(source.unnamed) | set(unnamed))
        for loop_id in sorted({source.entity_id for source in plan
                               if source.entity_type == "loop"}):
            current = self._ledger.current_revision(self._conn, "loop", loop_id)
            self._conn.execute(
                "UPDATE loop_state SET revision=?, updated_at=? WHERE loop_id=?",
                (current, utc_now(), loop_id))
            self._h._gate(self._conn, loop_id)

    def _event(self, source):
        current = self._ledger.current_revision(self._conn, source.entity_type,
                                                source.entity_id)
        event = ifc.Event(
            event_id="import-%s-%s" % (hashlib.sha256(
                ("%s|%s" % (source.entity_id, source.path)).encode("utf-8")
            ).hexdigest()[:16], source.sha256[:8]),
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
            columns[name] = _json_text(value) if name in INSTALLED_JSON_COLUMNS \
                else value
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


def _import_job0(self, conn, loop_id, run, current):
    if not isinstance(run, dict):
        _refuse("import", ifc.REQUEST_INVALID,
                "job0/last_run.json is not an object")
    columns, unnamed, kept = {}, [], {}
    for name, value in run.items():
        column = JOB0_COLUMNS.get(name)
        if column is None:
            kept[name] = value
            unnamed.append(name)
            continue
        if column in JOB0_JSON_COLUMNS:
            columns[column] = _json_text(value)
        elif isinstance(value, (str, int, float)) or value is None:
            columns[column] = value
        else:
            kept[name] = value        # a wrong-typed value is kept, not cut
            unnamed.append(name)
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
