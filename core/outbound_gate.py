#!/usr/bin/env python3
"""outbound_gate — the one gate every outbound write passes (STO-6, P10).

An outbound write is a tracker comment, a transition, a published plan, a
ticket field, and a code-host branch, PR, merge, check or approval. Each goes
through two checks before it leaves, in this order:

  1. **The incident gate** (STO-4). `incidents_store` answers for the lane that
     is writing, on a **fresh read**: the gate opens the store for itself, not
     the caller's connection, so a long-lived read transaction, a stale snapshot
     or an incident opened while the body was being scanned is still seen. The
     store is verified in full **once per gate object** (`open_store`, the
     shipped opener); each check then opens a read-only handle and confirms
     cheaply that it is the same, unchanged store — the file's identity,
     `user_version`, SQLite's own `PRAGMA schema_version` and the recorded
     `schema_version`, read in the same read transaction as the incidents. The
     cookie is what catches a schema changed by another process inside a WAL
     that the file's identity does not show until a checkpoint. A store that was
     changed, replaced or unreadable is verified in full again. The cost of one
     write is therefore the size of the *incidents*, not of the store.
  2. **The project's `data_policy`** (STO-6, STO-7), through the one call
     `outbound_scan.require_allowed` and the one engine behind it.

Only then is the wrapped adapter called, with the **scanned snapshot** of the
arguments. The gate adds no policy of its own, no second scanner and no second
store: it is a proxy that puts a check in front of the adapter's write methods.

What is scanned, and how (the two ways a scan can be fooled):

  * **Raw text, one field at a time.** Every write argument is walked to the
    text it carries — a `str` argument, a field of a record argument, the keys
    and values of a nested mapping — and each text is scanned as the bytes that
    will be sent, plus one scan of every text of the call joined by newlines.
    A body is never re-rendered as JSON for the scanner: `\\n`, `\\t` and `\\"`
    in that rendering are not the line breaks and quotes of the real text, so a
    key at the start of a line or inside `api_key="…"` would pass.
  * **Every argument, derived from the frozen interface.** The arguments of a
    write are read from `interfaces.py`'s own signature, not from a list kept
    here: a `str` argument is scanned as text, an `int` is checked to be an
    `int` (and not a `bool`, a `str` or a float), a record is walked field by
    field, and anything else is refused (`text_invalid`). An argument added to
    the interface later is covered without a second edit.

Fail closed on every path: no connection, no lane, no adapter, no `data_policy`
(even with an injected scanner — `gate_unwired`), a policy naming an unwired
scan or of the wrong shape (`policy_refused`), an argument that is not `str`
exactly or cannot be encoded as UTF-8 (`text_invalid`), a scanner that raises,
answers an unexpected shape, does not answer within `scan_timeout` or answers
*after* it (`policy_refused` — the budget is the elapsed time, so a scanner that
held the interpreter is over it too), and a lane whose string is not one the
store can be asked about (`lane_invalid`: surrounding or inner whitespace, a
backslash, an empty path segment or `..`).

A lane is never normalised. Upper case is a lane name, not a fault: this sprint
runs `s1/S2-P10`, `s1/S1a`, `s1/V1` and their like. The store compares the lane
exactly, so one case is refused rather than read as another: when a stored lane
with **an open incident** matches case-insensitively but not exactly, the write
is refused (`lane_case_ambiguous`) and the message names both strings.

A store that another writer holds is refused with the interface's own
`lock_held` (`interfaces.LOCK_HELD`), not with a code of this module's invention:
a busy store is not a store that says "no incident".

A refusal names the operation and the field, never the value: the scanner's own
reason is not passed on (it may quote the body), only a closed kind —
`secret_hit`, `scanner_unwired`, `policy_refused`, `scan_incomplete`,
`scanner_error`, `scan_timeout` or `refused`.

**What this cannot do.** It is a path rule, not a sandbox (plan 3.1). The
proxy's inner adapter is a private attribute, which any in-process caller can
read (`gated._inner`), and a caller can import the bare adapter and skip the
gate entirely; the same login can also write the store. What holds is every
call made through the proxy, and the closed surface test in
`core/tests/test_outbound_gate.py` that no *public* method bypasses the check.
The window that remains between the second incident read and the adapter's own
network call is also real: nothing locks the store for that instant, so an
incident opened in it is seen by the next write, not by this one.

An incident that is **not committed** on the caller's own connection is not
seen at all: the fresh read is a separate connection, so it reads committed
state only. A caller that opens an incident must commit it before the write it
wants blocked.

A scan that times out cannot be cancelled in a thread. One scan runs per
process (a module-level lock taken with the scan's own budget), so ten gates or
ten threads cannot add ten hung scans: the ones that cannot take the lock
refuse with `scan_timeout`, and every gate stays closed until the running scan
has ended. A gate that timed out holds its own refusal until its scan is gone.

Stdlib only, Python 3.10.
"""
import dataclasses
import inspect
import json
import math
import os
import sqlite3
import sys
import threading
import time
import typing
from pathlib import Path

_HERE = os.path.dirname(os.path.abspath(__file__))
if _HERE not in sys.path:
    sys.path.insert(0, _HERE)

import incidents  # noqa: E402  (S1b's refusal types, so a caller catches one)
import incidents_store as store  # noqa: E402
import interfaces as ifc  # noqa: E402
import outbound_scan  # noqa: E402

# The controls this module ships; core/control_registry.py scans this tuple.
CONTROLS = (
    "ctl-outbound-gate-plumbing",
    "ctl-sto-6-outbound-gate",
    "ctl-plan-1-3-tracker-content-filter",
    "ctl-outbound-gate-lock-held",
)

WRITE = "write"

GATE_UNWIRED = "gate_unwired"
LANE_INVALID = "lane_invalid"
LANE_BLOCKED = "lane_blocked"
LANE_CASE = "lane_case_ambiguous"
LOCK_HELD = ifc.LOCK_HELD
POLICY_REFUSED = "policy_refused"
TEXT_INVALID = "text_invalid"
CODES = (GATE_UNWIRED, LANE_INVALID, LANE_BLOCKED, LANE_CASE, LOCK_HELD,
         POLICY_REFUSED, TEXT_INVALID)


def _is_locked(exc):
    """A store another writer holds: the one case that is not a store fault."""
    text = str(exc).lower()
    return "locked" in text or "busy" in text


def _store_refusal(op, target, field, what, exc):
    """The refusal for a store that would not answer: busy is LOCK_HELD."""
    if _is_locked(exc):
        return OutboundGateRefused(
            op, target, LOCK_HELD,
            f"{what}: the store is held by another writer ({ifc.LOCK_HELD})",
            field=field)
    return OutboundGateRefused(
        op, target, LANE_BLOCKED,
        f"{what} ({type(exc).__name__}: {exc})", field=field)

# The kinds a scan's answer may be reported as. Anything else is "refused": the
# scanner's own words never reach a refusal (they may quote the outbound text).
SCAN_KINDS = (outbound_scan.SCANNER_UNWIRED, outbound_scan.SCANNER_ERROR,
              "unwired_scan", "secret_hit", "scan_incomplete", "policy_refused")
SCAN_TIMEOUT = "scan_timeout"
_UNSET = object()

# Which methods of the frozen interfaces write. Everything else they declare is
# a read and is passed through; a test asserts every declared method is one or
# the other, so a method added to the interface cannot be silently ungated.
WRITES = {
    "TrackerAdapter": ("comment", "transition", "publish_plan", "set_field"),
    "CodeHost": ("create_branch", "update_branch", "open_pr", "merge",
                 "post_check", "approve", "revoke_approval"),
}
READS = {
    "TrackerAdapter": ("read_ticket", "list_ready", "lookup_by_key",
                       "read_comments", "read_plan", "read_settings",
                       "read_field", "validate_delivery"),
    "CodeHost": ("read_head", "tree_of", "read_blob", "compare", "pr_state",
                 "lookup_by_key", "list_prs", "read_pr_comments",
                 "required_checks", "read_settings", "runs_for_commit",
                 "read_run", "validate_delivery"),
}

def lane_refusal(conn, lane, *, op="decide", target=None):
    """The incident reading for one lane: LANE_BLOCKED, or None when clear.

    STO-4/R11: a tainted session's lanes stay blocked until the owner closes the
    incident. The gate refuses its own writes this way; a governor that starts
    or wakes a lane asks the same question here, so one rule answers both. A store that cannot be read is blocked too, named — an unreadable
    incident store is not a clear lane.
    """
    try:
        rows = store.open_incidents(conn)
    except Exception as exc:                   # noqa: BLE001 - unreadable is blocked
        return OutboundGateRefused(
            op, target, LANE_BLOCKED,
            "the incident store could not be read (%s: %s)"
            % (type(exc).__name__, str(exc)[:200]))
    mine = [row for row in rows if row["lane"] == lane]
    if not mine:
        return None
    ids = [row["id"] for row in mine]
    return OutboundGateRefused(
        op, target, LANE_BLOCKED,
        "lane %r is blocked: open incident(s) %s; only the owner closes one"
        % (lane, ids), incident_ids=ids)


class OutboundGateRefused(PermissionError):
    """An outbound write the gate would not let out."""

    def __init__(self, op, target, code, reason, field=None, incident_ids=()):
        if code not in CODES:
            raise ValueError("%r is not a gate refusal code; add it to CODES "
                             "first" % (code,))
        self.op = str(op)
        self.target = str(target)
        self.code = code
        self.reason = reason
        self.field = field
        self.incident_ids = tuple(incident_ids)
        super().__init__(f"outbound {self.op} refused ({code}): {reason}")


class _ScanTimeout(RuntimeError):
    """The scanner did not answer inside the gate's budget."""

    def __init__(self, thread=None, reason=None):
        self.thread = thread
        self.reason = reason or "it did not answer within the budget"
        super().__init__(self.reason)


# One running scan per process. A scan cannot be cancelled in a thread, so a
# second one would only add another hung thread; the lock is taken with the
# scan's own time limit and is released by the scan's thread when it ends, which
# keeps every gate closed until every timed-out scan has ended.
_SCAN_LOCK = threading.Lock()


def _run_with_timeout(function, seconds):
    """Run `function` in a thread; hand the thread back, or raise on the budget."""
    if not _SCAN_LOCK.acquire(timeout=seconds):
        raise _ScanTimeout(None, "another scan is still running")
    box = {}

    def run():
        try:
            box["value"] = function()
        except BaseException as exc:  # handed back to the caller's thread
            box["error"] = exc
        finally:
            _SCAN_LOCK.release()

    thread = threading.Thread(target=run, name="bvh-outbound-scan", daemon=True)
    try:
        thread.start()
    except BaseException:
        # No scan runs, so nobody else can release it: one failed start would
        # otherwise close every gate in the process until it restarts.
        _SCAN_LOCK.release()
        raise
    thread.join(seconds)
    if thread.is_alive():
        raise _ScanTimeout(thread, "it did not answer within the budget")
    if "error" in box:
        raise box["error"]
    return box.get("value")


def _scan_kind(reason):
    """The closed kind of a scan's answer; nothing of its text is kept."""
    head = str(reason or "").split(":", 1)[0].strip()
    return head if head in SCAN_KINDS else "refused"


def _kind_of(annotation):
    """How a declared argument is checked: its closed type, or `None` if unknown."""
    if annotation is str:
        return "text"
    if annotation is int:
        return "int"
    if annotation is bool:
        return "bool"
    if annotation is float:
        return "float"
    origin = typing.get_origin(annotation)
    if origin is typing.Union:
        args = typing.get_args(annotation)
        if len(args) == 2 and type(None) in args:
            inner = args[0] if args[1] is type(None) else args[1]
            return "text_or_none" if inner is str else None
        return None
    if dataclasses.is_dataclass(annotation) and isinstance(annotation, type):
        return ("record", annotation)
    if origin in (dict, list, tuple) or annotation in (dict, list, tuple):
        return "mapping" if origin is dict or annotation is dict else "sequence"
    return None


def _encodable(text):
    try:
        text.encode("utf-8")
    except UnicodeEncodeError:
        return False
    return True


def _refuse_text(op, target, field, why):
    raise OutboundGateRefused(
        op, target, TEXT_INVALID,
        f"argument {field!r} {why}; every argument of an outbound write is "
        f"scanned text or a checked value of a plain type", field=field)


def _walk_text(op, target, field, value):
    if type(value) is not str:
        _refuse_text(op, target, field, "is not a str")
    if not _encodable(value):
        _refuse_text(op, target, field, "cannot be encoded as UTF-8")
    return value, [(field, value)]


def _walk_scalar(op, target, field, value, kind):
    if kind == "int" and type(value) is not int:
        _refuse_text(op, target, field, "is not an int")
    if kind == "bool" and type(value) is not bool:
        _refuse_text(op, target, field, "is not a bool")
    if kind == "float" and type(value) is not float:
        _refuse_text(op, target, field, "is not a float")
    return value, []


def _walk_inferred(op, target, field, value):
    """Walk a value whose declared type is unknown: text, a plain value, or a container."""
    if type(value) is str:
        return _walk_text(op, target, field, value)
    if type(value) in (int, bool, float):
        return value, []
    if type(value) is dict:
        return _walk_mapping(op, target, field, value, None, None)
    if type(value) in (list, tuple):
        return _walk_sequence(op, target, field, value, None, None)
    if dataclasses.is_dataclass(value):
        return _walk_record(op, target, field, value, type(value))
    _refuse_text(op, target, field, f"is a {type(value).__name__}")


def _walk_mapping(op, target, field, value, key_kind, value_kind):
    if type(value) is not dict:
        _refuse_text(op, target, field, "is not a dict")
    out = {}
    found = []
    for key, item in value.items():
        if key_kind is None:
            snap_key, key_text = _walk_inferred(op, target, f"{field}.key", key)
        else:
            snap_key, key_text = _walk_value(op, target, f"{field}.key", key,
                                             key_kind)
        snap_item, item_text = ((_walk_inferred(op, target, f"{field}[{key!r}]",
                                               item)) if value_kind is None
                                else _walk_value(op, target,
                                                 f"{field}[{key!r}]", item,
                                                 value_kind))
        out[snap_key] = snap_item
        found.extend(key_text)
        found.extend(item_text)
    return out, found


def _walk_sequence(op, target, field, value, item_kind):
    if type(value) not in (list, tuple):
        _refuse_text(op, target, field, "is not a list or a tuple")
    out = []
    found = []
    for index, item in enumerate(value):
        if item_kind is None:
            snap, text = _walk_inferred(op, target, f"{field}[{index}]", item)
        else:
            snap, text = _walk_value(op, target, f"{field}[{index}]", item,
                                     item_kind)
        out.append(snap)
        found.extend(text)
    return type(value)(out), found


def _walk_record(op, target, field, value, record_type):
    if type(value) is not record_type:
        _refuse_text(op, target, field,
                     f"is a {type(value).__name__}, not {record_type.__name__}")
    values = {}
    found = []
    for record_field in dataclasses.fields(record_type):
        kind = _kind_of(record_field.type)
        if kind is None:
            _refuse_text(op, target, f"{field}.{record_field.name}",
                         "has no declared type the gate can check")
        snap, text = _walk_value(op, target, f"{field}.{record_field.name}",
                                 getattr(value, record_field.name), kind)
        values[record_field.name] = snap
        found.extend(text)
    return record_type(**values), found


def _walk_value(op, target, field, value, kind):
    """The scanned snapshot of one value, and the texts it carries."""
    if kind == "text":
        return _walk_text(op, target, field, value)
    if kind == "text_or_none":
        if value is None:
            return None, []
        return _walk_text(op, target, field, value)
    if kind in ("int", "bool", "float"):
        return _walk_scalar(op, target, field, value, kind)
    if isinstance(kind, tuple) and kind[0] == "record":
        return _walk_record(op, target, field, value, kind[1])
    if kind == "mapping":
        return _walk_mapping(op, target, field, value, None, None)
    if kind == "sequence":
        return _walk_sequence(op, target, field, value, None)
    _refuse_text(op, target, field, "has a type the gate cannot check")


def _parameters(interface, method):
    """The declared parameters of one frozen method, without `self`."""
    function = getattr(getattr(ifc, interface), method)
    return list(inspect.signature(function).parameters.values())[1:]


def _lane_problem(lane):
    """Why a lane string may not be handed to the store, or None.

    The store compares `row["lane"] == str(lane)` exactly, so a lane that differs
    in case, whitespace or a separator is a *different* lane and would read no
    incident. The gate refuses it instead.
    """
    if lane is None or (isinstance(lane, str) and not lane.strip()):
        return GATE_UNWIRED, "no lane named"
    if type(lane) is not str:
        return LANE_INVALID, f"the lane is a {type(lane).__name__}, not a str"
    if lane != lane.strip():
        return LANE_INVALID, "the lane carries leading or trailing whitespace"
    if any(character.isspace() for character in lane):
        return LANE_INVALID, "the lane carries whitespace"
    if "\\" in lane:
        return LANE_INVALID, "the lane carries a backslash"
    if lane.startswith("/") or lane.endswith("/") or "//" in lane:
        return LANE_INVALID, "the lane has an empty path segment"
    if ".." in lane.split("/"):
        return LANE_INVALID, "the lane has a '..' segment"
    return None


class OutboundGate:
    """The two checks, and the two proxies that put them in front of an adapter."""

    def __init__(self, conn=None, lane=None, policy=None, scanner=None,
                 scan_timeout=10.0, rehearsal=False):
        if isinstance(scan_timeout, bool) or not isinstance(scan_timeout,
                                                           (int, float)):
            raise ValueError("scan_timeout must be a number of seconds, not "
                             f"{scan_timeout!r}")
        timeout = float(scan_timeout)
        if not math.isfinite(timeout) or timeout <= 0:
            raise ValueError("scan_timeout must be a positive, finite number of "
                             f"seconds, not {scan_timeout!r}")
        #: AJ-1: the first tick on a copy is a rehearsal. Every tracker and
        #: code-host write goes through `check_write`, so this is the one door
        #: the remote writer and the direct tracker writes both use.
        self._rehearsal = bool(rehearsal)
        self._conn = conn
        self._lane = lane
        self._policy = policy
        self._scanner = scanner
        self._scan_timeout = timeout
        self._path = _UNSET
        self._verified = None

    # -- what has to be wired before anything can be written -------------------
    def _require_wired(self, op, target, field=None):
        if self._conn is None:
            raise OutboundGateRefused(
                op, target, GATE_UNWIRED,
                "no control.db connection: the incident gate cannot answer, so "
                "no outbound write is allowed", field=field)
        problem = _lane_problem(self._lane)
        if problem is not None:
            code, why = problem
            raise OutboundGateRefused(op, target, code,
                                      f"{why}; no outbound write is allowed",
                                      field=field)
        if self._policy is None:
            raise OutboundGateRefused(
                op, target, GATE_UNWIRED,
                "no data_policy: a project without one gets no outbound write "
                "(STO-6), whatever scanner is injected", field=field)
        try:
            outbound_scan.scanner_for(self._policy)
        except outbound_scan.ConfigRefused as exc:
            raise OutboundGateRefused(
                op, target, POLICY_REFUSED,
                f"the data_policy is not usable ({_scan_kind(str(exc))})",
                field=field) from None
        except Exception as exc:  # fail closed
            raise OutboundGateRefused(
                op, target, POLICY_REFUSED,
                f"the data_policy could not be checked "
                f"({type(exc).__name__})", field=field) from None

    def _store_path(self, op, target):
        """The control.db file behind the caller's connection, or None for memory."""
        if self._path is not _UNSET:
            return self._path
        try:
            rows = self._conn.execute("PRAGMA database_list").fetchall()
        except Exception as exc:
            raise OutboundGateRefused(
                op, target, LANE_BLOCKED,
                f"the incident store could not be located "
                f"({type(exc).__name__})") from None
        path = None
        for row in rows:
            if row[1] == "main" and row[2]:
                path = row[2]
        self._path = path
        return path

    def _open_read(self, path, op, target):
        """A read-only handle: no write lock, so a busy store does not block it."""
        try:
            conn = sqlite3.connect(
                Path(path).as_uri() + "?mode=ro", uri=True, timeout=5.0,
                isolation_level=None)
            conn.row_factory = sqlite3.Row
            return conn
        except Exception as exc:
            raise _store_refusal(op, target, None,
                                 "the incident store could not be read",
                                 exc) from None

    @staticmethod
    def _identity(path):
        info = os.stat(str(path))
        return (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns)

    def _cheap_signature(self, path, conn):
        """The store's identity and versions from an open handle; None if unreadable.

        `PRAGMA schema_version` is SQLite's own schema cookie: it moves when any
        connection changes the schema, including inside a WAL that the main
        file's identity does not show until a checkpoint. `schema_meta`'s
        recorded version moves only when the harness writes it, so both are read.
        """
        try:
            user_version = conn.execute("PRAGMA user_version").fetchone()[0]
            schema_cookie = conn.execute("PRAGMA schema_version").fetchone()[0]
            row = conn.execute("SELECT value FROM schema_meta WHERE "
                               "key='schema_version'").fetchone()
            identity = self._identity(path)
        except Exception:
            return None
        return (identity, user_version, schema_cookie,
                row[0] if row is not None else None)

    def _signature_of(self, path, op, target):
        """The cheap signature from a read handle of its own, or None."""
        conn = self._open_read(path, op, target)
        try:
            return self._cheap_signature(path, conn)
        finally:
            conn.close()

    def _verify(self, path, op, target):
        """The full verification, once per store.

        The signature is read **before** the verification and again from the
        verified connection: a store that changed while it was being verified
        (another process's DDL between the schema check and the signature) would
        otherwise be recorded with a signature that describes a store nobody
        checked. A difference starts again; a store that will not stay still is
        refused.
        """
        for _attempt in range(3):
            before = self._signature_of(path, op, target)
            try:
                verified = store.open_store(path)
            except Exception as exc:
                if _is_locked(exc):
                    raise _store_refusal(
                        op, target, None,
                        "the incident store could not be verified", exc) from None
                code = getattr(exc, "code", None) or type(exc).__name__
                raise OutboundGateRefused(
                    op, target, LANE_BLOCKED,
                    f"the incident store could not be verified ({code})") from None
            try:
                after = self._cheap_signature(path, verified)
            finally:
                verified.close()
            if after is not None and after == before:
                self._verified = after
                return
        raise OutboundGateRefused(
            op, target, LANE_BLOCKED,
            "the incident store kept changing while it was verified; nothing "
            "is recorded from a store twice moved")

    def _lane_on(self, conn, op, target, field):
        """The lane's answer from one open store: blocked, a case twin, or clear."""
        try:
            rows = store.open_incidents(conn)
        except Exception as exc:
            raise _store_refusal(op, target, field,
                                 "the incident store could not be read",
                                 exc) from None
        mine = [row for row in rows if row["lane"] == self._lane]
        if mine:
            ids = [row["id"] for row in mine]
            raise OutboundGateRefused(
                op, target, LANE_BLOCKED,
                f"lane {self._lane!r} is blocked: open incident(s) {ids}; only "
                f"the owner closes one", field=field, incident_ids=ids)
        # (the module's  asks the same question for the dispatch)
        twins = [row for row in rows
                 if row["lane"] != self._lane
                 and row["lane"].lower() == self._lane.lower()]
        if twins:
            twin = twins[0]["lane"]
            raise OutboundGateRefused(
                op, target, LANE_CASE,
                f"lane {self._lane!r} differs only in case from {twin!r}, which "
                f"has an open incident ({twins[0]['id']}); the store compares "
                f"the lane exactly, so this is refused rather than read as "
                f"another lane", field=field,
                incident_ids=[row["id"] for row in twins])

    def _require_lane(self, op, target, field=None):
        """One fresh read of the incident store; any error blocks.

        The signature and the incidents come from one read transaction, so the
        schema cookie and the rows the check sees are the same snapshot.
        """
        path = self._store_path(op, target)
        if path is None:
            self._lane_on(self._conn, op, target, field)
            return
        conn = self._open_read(path, op, target)
        try:
            conn.execute("BEGIN")
            signature = self._cheap_signature(path, conn)
            if signature is None or signature != self._verified:
                self._rollback(conn)
                conn.close()
                conn = None
                self._verify(path, op, target)
                conn = self._open_read(path, op, target)
                conn.execute("BEGIN")
            self._lane_on(conn, op, target, field)
        finally:
            if conn is not None:
                self._rollback(conn)
                conn.close()

    @staticmethod
    def _rollback(conn):
        try:
            conn.execute("ROLLBACK")
        except Exception:
            pass

    # -- the scan --------------------------------------------------------------
    def _scan(self, op, target, field, text):
        started = time.perf_counter()
        try:
            _run_with_timeout(
                lambda: outbound_scan.require_allowed(
                    WRITE, f"{target}.{field}", body=text,
                    policy=self._policy, scanner=self._scanner),
                self._scan_timeout)
        except outbound_scan.OutboundRefused as exc:
            raise OutboundGateRefused(
                op, target, POLICY_REFUSED,
                f"the data_policy scan refused field {field!r} "
                f"({_scan_kind(exc.reason)})", field=field) from None
        except _ScanTimeout as exc:
            raise OutboundGateRefused(
                op, target, POLICY_REFUSED,
                f"the data_policy scan refused field {field!r} "
                f"({SCAN_TIMEOUT}: {exc.reason})", field=field) from None
        except Exception as exc:  # fail closed; never the scanner's message
            raise OutboundGateRefused(
                op, target, POLICY_REFUSED,
                f"the data_policy scan refused field {field!r} "
                f"({outbound_scan.SCANNER_ERROR}: {type(exc).__name__})",
                field=field) from None
        elapsed = time.perf_counter() - started
        if elapsed > self._scan_timeout:
            raise OutboundGateRefused(
                op, target, POLICY_REFUSED,
                f"the data_policy scan refused field {field!r} "
                f"({SCAN_TIMEOUT}: it answered after {elapsed:.2f}s, over the "
                f"{self._scan_timeout:g}s budget)", field=field)

    # -- the one call every write makes ---------------------------------------
    def check_write(self, interface, method, args):
        """Refuse the write, or return the scanned snapshot of its arguments."""
        op = "%s.%s" % (interface, method)
        target = op
        if self._rehearsal:
            raise OutboundGateRefused(
                op, target, POLICY_REFUSED,
                "the first tick on a copy is a rehearsal: no remote write")
        self._require_wired(op, target)
        parameters = _parameters(interface, method)
        if len(args) != len(parameters):
            raise OutboundGateRefused(
                op, target, TEXT_INVALID,
                f"the call carries {len(args)} arguments where the interface "
                f"declares {len(parameters)}")
        self._require_lane(op, target)
        snapshot = []
        texts = []
        for parameter, value in zip(parameters, args):
            kind = _kind_of(parameter.annotation)
            if kind is None:
                _refuse_text(op, target, parameter.name,
                             "has no declared type the gate can check")
            snap, found = _walk_value(op, target, parameter.name, value, kind)
            snapshot.append(snap)
            texts.extend(found)
        for field, text in texts:
            self._scan(op, target, field, text)
        self._scan(op, target, "all", "\n".join(text for _field, text in texts))
        self._require_lane(op, target)
        return tuple(snapshot)

    # -- the proxies -----------------------------------------------------------
    def gated_tracker(self, inner):
        """A `TrackerAdapter` whose writes pass `check_write` first."""
        if inner is None:
            raise OutboundGateRefused(
                "bind", "tracker", GATE_UNWIRED,
                "no tracker adapter to gate; a bare adapter must not be used")
        return GatedTrackerAdapter(inner, self)

    def gated_code_host(self, inner):
        """A `CodeHost` whose writes pass `check_write` first."""
        if inner is None:
            raise OutboundGateRefused(
                "bind", "codehost", GATE_UNWIRED,
                "no code host to gate; a bare host must not be used")
        return GatedCodeHost(inner, self)


class GatedTrackerAdapter:
    """TRK-2's tracker surface; the three writes are gated, the reads are not."""

    #: The reads this proxy forwards beside the frozen interface, by name, and
    #: nothing else: `principal_account` is the account the credential is
    #: authenticated as, which `RemoteWriter.drift` asks to tell a keyless object
    #: of ours from another account's (LED-4#0); `lookup_on` reads one ticket's
    #: own comments for a key, the path that ends the search's lag for a write
    #: the ledger already knows the ticket of (r24 11). Reads, never gated.
    BESIDE = ("principal_account", "lookup_on", "platform_word", "moved_by_us",
              "moved_since")

    def __init__(self, inner, gate):
        self._inner = inner
        self._gate = gate

    def __getattr__(self, name):
        # a name outside `BESIDE` is not reachable through the gate at all,
        # which is what keeps an ungated write from being added by accident
        inner = self.__dict__.get("_inner")
        if name in type(self).BESIDE and inner is not None:
            return getattr(inner, name)
        raise AttributeError(name)

    def comment(self, key, body, intent_key):
        return self._inner.comment(
            *self._gate.check_write("TrackerAdapter", "comment",
                                    (key, body, intent_key)))

    def transition(self, key, state, source_id, intent_key):
        return self._inner.transition(
            *self._gate.check_write("TrackerAdapter", "transition",
                                    (key, state, source_id, intent_key)))

    def publish_plan(self, key, plan, expected_version, intent_key):
        return self._inner.publish_plan(
            *self._gate.check_write("TrackerAdapter", "publish_plan",
                                    (key, plan, expected_version, intent_key)))

    def set_field(self, key, field, value, expected_version, intent_key):
        return self._inner.set_field(
            *self._gate.check_write("TrackerAdapter", "set_field",
                                    (key, field, value, expected_version,
                                     intent_key)))

    def read_field(self, key, field):
        return self._inner.read_field(key, field)

    def read_ticket(self, key):
        return self._inner.read_ticket(key)

    def list_ready(self, query):
        return self._inner.list_ready(query)

    def lookup_by_key(self, intent_key):
        return self._inner.lookup_by_key(intent_key)

    def read_comments(self, key):
        return self._inner.read_comments(key)

    def read_plan(self, key):
        return self._inner.read_plan(key)

    def read_settings(self):
        return self._inner.read_settings()

    def validate_delivery(self, key, expected):
        return self._inner.validate_delivery(key, expected)


class GatedCodeHost:
    """TRK-2's code-host surface; writes gated, reads passed through."""

    #: The reads asked of the host beside the frozen interface: the bar's hook's
    #: own names (`bar_hook`, S5's C1 list) and the owner channel's `identity`
    #: (the account the credential writes as, for a PR item's channel state).
    #: They are forwarded by `__getattr__` so the proxy's public surface stays
    #: exactly the interface: a name not on this list is not reachable through
    #: the gate at all, which is what keeps an ungated write from being added by
    #: accident.
    BESIDE = ("approvals_at", "changed_paths", "check_authors",
              "commit_message", "comment_edited", "identity", "pr_text",
              "same_tree",
              "list_merged_prs", "commit_of", "text_limit", "answer_required",
              # AUT-2 R24: the scope gate asks the base's own history where the
              # owner's G0 manifest stands; a read, forwarded as the rest are
              "first_commit_with_path",
              # LED-4#0: an adoption asks which account these writes go as; a
              # read of the platform, forwarded as the others
              "principal_account",
              # MRG-3: the bar's own merged-side read (a merge made outside the
              # train). It was not on this list, so the hook's call raised
              # AttributeError inside the gate and every outside-train merge was
              # read as "the merged side cannot be read": a read, forwarded as
              # the rest are, and no write is reachable by it
              "merged_into")

    def __init__(self, inner, gate):
        self._inner = inner
        self._gate = gate

    def __getattr__(self, name):
        if name in self.BESIDE:
            return getattr(self._inner, name)
        raise AttributeError(name)

    def create_branch(self, name, rev, intent_key):
        return self._inner.create_branch(
            *self._gate.check_write("CodeHost", "create_branch",
                                    (name, rev, intent_key)))

    def update_branch(self, name, rev, expected_sha, intent_key):
        return self._inner.update_branch(
            *self._gate.check_write("CodeHost", "update_branch",
                                    (name, rev, expected_sha, intent_key)))

    def open_pr(self, head_ref, base_ref, title, body, intent_key):
        return self._inner.open_pr(
            *self._gate.check_write("CodeHost", "open_pr",
                                    (head_ref, base_ref, title, body,
                                     intent_key)))

    def merge(self, number, expected_head, expected_base, message, intent_key):
        return self._inner.merge(
            *self._gate.check_write("CodeHost", "merge",
                                    (number, expected_head, expected_base,
                                     message, intent_key)))

    def post_check(self, sha, name, state, summary, intent_key):
        return self._inner.post_check(
            *self._gate.check_write("CodeHost", "post_check",
                                    (sha, name, state, summary, intent_key)))

    def approve(self, number, expected_head, intent_key):
        return self._inner.approve(
            *self._gate.check_write("CodeHost", "approve",
                                    (number, expected_head, intent_key)))

    def revoke_approval(self, number, intent_key):
        return self._inner.revoke_approval(
            *self._gate.check_write("CodeHost", "revoke_approval",
                                    (number, intent_key)))

    def read_head(self, ref):
        return self._inner.read_head(ref)

    def tree_of(self, rev):
        return self._inner.tree_of(rev)

    def read_blob(self, rev, path):
        return self._inner.read_blob(rev, path)

    def compare(self, base_ref, head_ref):
        return self._inner.compare(base_ref, head_ref)

    def pr_state(self, number):
        return self._inner.pr_state(number)

    def lookup_by_key(self, intent_key):
        return self._inner.lookup_by_key(intent_key)

    def list_prs(self, base_ref):
        return self._inner.list_prs(base_ref)

    def read_pr_comments(self, number):
        return self._inner.read_pr_comments(number)

    def required_checks(self, ref):
        return self._inner.required_checks(ref)

    def read_settings(self, ref):
        return self._inner.read_settings(ref)

    def runs_for_commit(self, repo, sha):
        return self._inner.runs_for_commit(repo, sha)

    def read_run(self, run_id):
        return self._inner.read_run(run_id)

    def validate_delivery(self, repo, number, expected):
        return self._inner.validate_delivery(repo, number, expected)


# -- one scene, for a control seed ------------------------------------------
#
# The registry enters a module through its own `__main__`, so this is the one
# scene runner the bar's `gate` verb calls: one write, one answer.

SCENE_OK = 0
SCENE_REFUSED = 1


def scene(argv=None):
    """One write through the gate, from a scene file: `--scene <file>`.

    `busy` holds the store from another connection and `no_incidents` drops the
    incidents table, so the store's own answers are what a seed sees. A refusal
    prints its code and exits 1.
    """
    import argparse
    import receipt_store
    parser = argparse.ArgumentParser(description="one write through OutboundGate")
    parser.add_argument("--scene", required=True)
    args = parser.parse_args(argv)
    with open(args.scene, encoding="utf-8") as handle:
        body = json.load(handle)
    if not isinstance(body, dict):
        receipt_store.scene_emit({"ok": False, "code": "request_invalid"})
        return SCENE_REFUSED
    interface = str(body.get("interface") or "TrackerAdapter")
    method = str(body.get("method") or "comment")
    call_args = tuple(body.get("args") or ())
    folder, conn = receipt_store.scene_store()
    holder = None
    try:
        if body.get("no_incidents"):
            conn.execute("DROP TABLE incidents")
            conn.commit()
        if body.get("busy"):
            conn.execute("PRAGMA journal_mode=DELETE")
            holder = sqlite3.connect(os.path.join(folder, "control.db"),
                                     timeout=0.1, isolation_level=None)
            holder.execute("BEGIN EXCLUSIVE")
            holder.execute(
                "INSERT INTO events(id, seq, at, kind, entity_type, entity_id, "
                "actor, actor_role, revision_before, revision_after, payload, "
                "prev_hash, chain_hash) VALUES('hold',0,'2026-12-21T00:00:00Z',"
                "'hold','x','x','s5','governor',0,0,'{}','','')")
        gate = OutboundGate(conn=conn, lane=str(body.get("lane") or "s5/bar"),
                            policy=body.get("policy") or {})
        try:
            gate.check_write(interface, method, call_args)
        except OutboundGateRefused as exc:
            receipt_store.scene_emit({"ok": False, "code": exc.code,
                                      "detail": "%s: %s" % (exc.code,
                                                            exc.reason)})
            return SCENE_REFUSED
        except Exception as exc:                    # noqa: BLE001 - one refusal
            receipt_store.scene_emit(
                {"ok": False, "code": getattr(exc, "code", "adapter_unknown"),
                 "detail": "%s: %s" % (type(exc).__name__, str(exc)[:300])})
            return SCENE_REFUSED
        receipt_store.scene_emit({"ok": True,
                                  "call": "%s.%s" % (interface, method)})
        return SCENE_OK
    finally:
        if holder is not None:
            try:
                holder.execute("ROLLBACK")
            except Exception:                       # noqa: BLE001
                pass
            holder.close()
        conn.close()
        import shutil
        shutil.rmtree(folder, ignore_errors=True)


if __name__ == "__main__":
    sys.exit(scene())
