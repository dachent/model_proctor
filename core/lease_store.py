#!/usr/bin/env python3
"""lease_store — STO-2 and GOV-6 on `control.db`: run leases, slots, one writer.

The store behind the frozen `LeaseStore` protocol (`core/interfaces.py`) on the
`leases`, `lease_processes` and `slot_leases` tables (`core/state_schema.py`).
Nothing here invents a second rule:

  * **One holder per scope** is the schema's unique index and its
    `BEFORE INSERT` trigger (`leases_one_holder`), so a suite and an A/B run on
    one scope exclude each other, a repo key is case-insensitive, and the
    conflict is refused whatever statement or conflict clause a caller uses.
    This module never pre-checks and hopes: it inserts, and maps the conflict.
  * **Expired is a fact about `ends_at`, never a second stored state.** A lease
    past its end keeps `state='held'` (so the scope stays taken, which is what
    GOV-6 counts and what the sweeper's lease map needs) until `reclaim`,
    `release` or `release_overdue` ends it.
  * **Liveness is 4.3a item 6**: the Windows pid plus its creation time. A
    number that has been reused is another process; `created_at is None` never
    compares equal, which is how "unreadable = held" is expressed.
  * **A store that exists but cannot be read refuses.** Every open goes through
    `state_schema.open_control`, and the three tables are required at
    construction, so a store of another shape is refused rather than read as
    "no leases". A recorded end time that does not parse refuses the call; it is
    never read as "not expired".
  * **A path rule, not a delete.** `close_worktree` measures and removes only a
    tree inside the declared `wt` class root (`paths.resolve`, `paths.root_of`),
    through the sweeper's single removal path, which removes a reparse point as
    the link it is and never follows it. A worktree still on disk fails the
    close; the lease stays held.

Stdlib only, Python 3.10.
"""
import os
import sqlite3
import sys
import uuid
from contextlib import contextmanager
from datetime import datetime, timedelta
from pathlib import Path
from typing import List, Optional, Sequence

_HERE = os.path.dirname(os.path.abspath(__file__))
if _HERE not in sys.path:
    sys.path.insert(0, _HERE)

import interfaces as ifc  # noqa: E402
import paths  # noqa: E402
import state_schema as schema  # noqa: E402
import sweeper  # noqa: E402

INTERFACE = "LeaseStore"

# One time format: the one `state_schema` writes (local time, second
# resolution, no zone marker, as `_now` there). A recorded time outside it is
# refused, never compared as text or read as "not expired" (CARRY, S2-IF r4).
TIME_FORMAT = "%Y-%m-%dT%H:%M:%S"
TIME_EXAMPLE = "2030-01-01T00:00:00"

# A lease past its end pages after this long; a few seconds of skew between two
# ticks is not an incident (plan: "a lease past its end time pages", GOV-1's
# 15 min dead-man interval).
OVERDUE_GRACE_SECONDS = 900

# What the store needs from the file (the schema names it per requirement).
REQUIRED_TABLES = schema.REQUIRED_TABLES["sto-2"]

_SYNCHRONIZE = 0x00100000
_WAIT_TIMEOUT = 0x00000102
_ERROR_ACCESS_DENIED = 5


def wall_clock():
    """The wall clock in the one format the ledger and the schema write."""
    return datetime.now().strftime(TIME_FORMAT)


def _parse(value, call):
    """One recorded time; a value outside the format is refused, not guessed."""
    try:
        return datetime.strptime(str(value), TIME_FORMAT)
    except (TypeError, ValueError):
        raise ifc.InterfaceRefused(
            INTERFACE, call, ifc.LEASE_INVALID,
            f"the recorded time {value!r} is not {TIME_EXAMPLE} (one UTC "
            f"format); it is not read as 'not expired'") from None


def _running(pid):
    """True, False, or None when the id may exist but cannot be observed.

    `OpenProcess(SYNCHRONIZE)` needs no read right, and `WaitForSingleObject(0)`
    answers whether the process is still running. A terminated process whose
    handle is still open reads as *not running* here, which is why the creation
    time is only consulted after this call. Access denied means a process with
    this id exists and this caller cannot see it: None, so the lease is held.
    Never `os.kill(pid, 0)`: on Windows that terminates the process.
    """
    if os.name != "nt":
        return None
    import ctypes
    from ctypes import wintypes

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL,
                                     wintypes.DWORD)
    kernel32.OpenProcess.restype = wintypes.HANDLE
    kernel32.WaitForSingleObject.argtypes = (wintypes.HANDLE, wintypes.DWORD)
    kernel32.WaitForSingleObject.restype = wintypes.DWORD
    kernel32.CloseHandle.argtypes = (wintypes.HANDLE,)
    kernel32.CloseHandle.restype = wintypes.BOOL
    handle = kernel32.OpenProcess(_SYNCHRONIZE, False, int(pid))
    if not handle:
        return None if ctypes.get_last_error() == _ERROR_ACCESS_DENIED else False
    try:
        result = kernel32.WaitForSingleObject(handle, 0)
    finally:
        kernel32.CloseHandle(handle)
    if result == _WAIT_TIMEOUT:
        return True
    if result == 0:
        return False
    return None


class LeaseStore:
    """The `LeaseStore` implementation; one `control.db`, opened by the schema.

    `clock` is a zero-argument callable returning the one UTC format, so a test
    can age a lease without writing to the table; production passes nothing.
    `environ` is the table `paths` resolves against (a test points `wt` at a
    temporary class root); production passes nothing.
    """

    def __init__(self, path, create=False, clock=None, environ=None):
        self.path = Path(path)
        self._clock = clock or wall_clock
        self._environ = environ
        self._conn = schema.open_control(self.path, create=create)
        try:
            schema.require_tables(self._conn, REQUIRED_TABLES)
        except Exception:
            self._conn.close()
            self._conn = None
            raise

    # -- lifecycle --------------------------------------------------------
    def close(self):
        """Close the connection; a closed store refuses every call."""
        if self._conn is not None:
            self._conn.close()
            self._conn = None

    def _require_open(self, call):
        if self._conn is None:
            raise ifc.InterfaceRefused(INTERFACE, call, ifc.LEASE_INVALID,
                                       "the store is closed")

    @contextmanager
    def _writing(self, call):
        """One transaction, so a lease and its processes land together."""
        self._require_open(call)
        self._conn.execute("BEGIN IMMEDIATE")
        try:
            yield self._conn
        except BaseException:
            self._conn.execute("ROLLBACK")
            raise
        else:
            self._conn.execute("COMMIT")

    # -- small helpers ----------------------------------------------------
    def _now(self):
        return str(self._clock())

    def _ends_at(self, now, ttl_seconds, call):
        return (datetime.strptime(now, TIME_FORMAT)
                + timedelta(seconds=int(ttl_seconds))).strftime(TIME_FORMAT)

    def _ttl(self, ttl_seconds, call):
        try:
            ttl = int(ttl_seconds)
        except (TypeError, ValueError):
            raise ifc.InterfaceRefused(INTERFACE, call, ifc.ARGUMENT_MISSING,
                                       f"ttl_seconds {ttl_seconds!r} is not a "
                                       "number of seconds") from None
        if ttl < 0:
            raise ifc.InterfaceRefused(INTERFACE, call, ifc.ARGUMENT_MISSING,
                                       "a lease may not end before it starts")
        return ttl

    @staticmethod
    def _conflict(call, exc):
        """The schema's refusal codes, mapped; anything else stays a bug."""
        text = str(exc)
        if "lease_held" in text or "UNIQUE constraint failed" in text:
            return ifc.InterfaceRefused(INTERFACE, call, ifc.LEASE_HELD,
                                        "the scope has a holder")
        if "lease_final" in text:
            return ifc.InterfaceRefused(INTERFACE, call, ifc.LEASE_NOT_HELD,
                                        "the lease is already ended")
        return None

    def _row(self, lease_id):
        self._require_open("read")
        return self._conn.execute("SELECT * FROM leases WHERE id=?",
                                  (lease_id,)).fetchone()

    def _lease(self, lease_id):
        row = self._row(lease_id)
        if row is None:
            raise ifc.InterfaceRefused(INTERFACE, "read", ifc.LEASE_NOT_HELD,
                                       f"{lease_id!r} is not a lease")
        processes = tuple(
            ifc.ProcessIdentity(one["pid"], one["created_at"])
            for one in self._conn.execute(
                "SELECT pid, created_at FROM lease_processes WHERE lease_id=? "
                "ORDER BY pid", (lease_id,)).fetchall())
        return ifc.Lease(row["id"], row["kind"], row["scope"], row["owner_id"],
                         processes, row["tmp_dir"], row["granted_at"],
                         row["ends_at"], row["state"], row["release_owner_id"],
                         row["release_reason"], row["note"])

    @staticmethod
    def _identity(process, call):
        if not isinstance(process, ifc.ProcessIdentity):
            raise ifc.InterfaceRefused(INTERFACE, call, ifc.ARGUMENT_MISSING,
                                       "a process is a ProcessIdentity")
        try:
            pid = int(process.pid)
        except (TypeError, ValueError):
            raise ifc.InterfaceRefused(INTERFACE, call, ifc.ARGUMENT_MISSING,
                                       "a process id is a number") from None
        if pid < 0:
            raise ifc.InterfaceRefused(INTERFACE, call, ifc.ARGUMENT_MISSING,
                                       "a process id is not negative")
        return pid

    def _record_process(self, conn, lease_id, process, role, call):
        pid = self._identity(process, call)
        existing = conn.execute(
            "SELECT created_at FROM lease_processes WHERE lease_id=? AND pid=?",
            (lease_id, pid)).fetchone()
        if existing is None:
            conn.execute(
                "INSERT INTO lease_processes(lease_id, pid, created_at, role) "
                "VALUES(?, ?, ?, ?)",
                (lease_id, pid, process.created_at, role))
            return
        if existing["created_at"] != process.created_at:
            # the number now names another process (or its creation time became
            # readable): the row follows the process that is there now
            conn.execute(
                "UPDATE lease_processes SET created_at=?, role=COALESCE(?, role)"
                " WHERE lease_id=? AND pid=?",
                (process.created_at, role, lease_id, pid))

    @staticmethod
    def _state_of(process):
        """alive / dead / unreadable for one identity (4.3a item 6)."""
        if not process.readable:
            return "unreadable"
        pid = int(process.pid)
        running = _running(pid)
        if running is None:
            return "unreadable"
        if not running:
            # an exited process whose handle is still open reports its creation
            # time; the number no longer holds anything
            return "dead"
        current = ifc.process_creation_time(pid)
        if current is None:
            return "unreadable"
        return "alive" if current == process.created_at else "dead"

    def _expired(self, row, now, call):
        return _parse(row["ends_at"], call) <= _parse(now, call)

    def _worktree(self, tree):
        """The tree, only inside the declared `wt` class root; else refused."""
        self._require_open("close_worktree")
        root = paths.get("wt", self._environ)
        try:
            sweeper.assert_sweepable(root, self._environ)
        except sweeper.SweepRefused as exc:
            raise ifc.InterfaceRefused(
                INTERFACE, "close_worktree", ifc.LEASE_INVALID,
                f"the worktree class root {root} is not a root a sweep may "
                f"touch: {exc.reason}") from None
        try:
            resolved = paths.resolve("delete", Path(tree), role=paths.ROLE_GOVERNOR,
                                     environ=self._environ)
        except paths.PathRefused as exc:
            raise ifc.InterfaceRefused(
                INTERFACE, "close_worktree", ifc.LEASE_INVALID,
                f"{tree} is refused by the path rule: {exc.reason}") from None
        found = paths.root_of(resolved, environ=self._environ)
        if found is None or found[0] != "wt":
            raise ifc.InterfaceRefused(
                INTERFACE, "close_worktree", ifc.LEASE_INVALID,
                f"{tree} is not inside the worktree class root {root}")
        return Path(resolved)

    @staticmethod
    def _present(tree):
        return os.path.lexists(sweeper.extended_path(tree))

    @staticmethod
    def _leftovers(tree):
        """The top-level entries left; a reparse point is listed, not walked."""
        if not LeaseStore._present(tree):
            return []
        try:
            return sorted(os.listdir(sweeper.extended_path(tree)))[:10]
        except OSError as exc:
            return [f"<unreadable: {type(exc).__name__}>"]

    def _refuse_leftover(self, row, call):
        tree = row["tmp_dir"]
        if not tree or not self._present(tree):
            return
        raise ifc.InterfaceRefused(
            INTERFACE, call, ifc.LEASE_NOT_HELD,
            f"leftover worktree at {tree}: close_worktree removes it through the "
            f"sweeper's path, and a release or reclaim behind a tree on disk "
            f"would free the scope under it")

    # -- leases -----------------------------------------------------------
    def acquire(self, kind, scope, owner_id, processes=(),
                ttl_seconds=0, tmp_dir=None):
        if not kind or kind not in schema.LEASE_KINDS:
            raise ifc.InterfaceRefused(INTERFACE, "acquire", ifc.LEASE_INVALID,
                                       f"{kind!r} is not one of "
                                       f"{list(schema.LEASE_KINDS)}")
        if not scope:
            raise ifc.InterfaceRefused(INTERFACE, "acquire", ifc.LEASE_INVALID,
                                       "a lease names its scope")
        if not owner_id:
            raise ifc.InterfaceRefused(INTERFACE, "acquire",
                                       ifc.ARGUMENT_MISSING)
        ttl = self._ttl(ttl_seconds, "acquire")
        now = self._now()
        lease_id = "lease-" + uuid.uuid4().hex
        with self._writing("acquire") as conn:
            try:
                conn.execute(
                    "INSERT INTO leases(id, kind, scope, owner_id, tmp_dir, "
                    "granted_at, ends_at, state) VALUES(?, ?, ?, ?, ?, ?, ?, "
                    "'held')",
                    (lease_id, kind, scope, owner_id, tmp_dir, now,
                     self._ends_at(now, ttl, "acquire")))
            except sqlite3.IntegrityError as exc:
                raise (self._conflict("acquire", exc) or exc) from None
            for process in processes or ():
                self._record_process(conn, lease_id, process, None, "acquire")
        return self._lease(lease_id)

    def add_process(self, lease_id, process, role=None):
        if not lease_id:
            raise ifc.InterfaceRefused(INTERFACE, "add_process",
                                       ifc.ARGUMENT_MISSING)
        with self._writing("add_process") as conn:
            row = conn.execute("SELECT state FROM leases WHERE id=?",
                               (lease_id,)).fetchone()
            if row is None or row["state"] != "held":
                raise ifc.InterfaceRefused(INTERFACE, "add_process",
                                           ifc.LEASE_NOT_HELD)
            self._record_process(conn, lease_id, process, role, "add_process")
        return self._lease(lease_id)

    def release(self, lease_id, owner_id, reason=None):
        if not lease_id or not owner_id:
            raise ifc.InterfaceRefused(INTERFACE, "release",
                                       ifc.ARGUMENT_MISSING)
        now = self._now()
        with self._writing("release") as conn:
            row = conn.execute("SELECT * FROM leases WHERE id=?",
                               (lease_id,)).fetchone()
            if row is None or row["state"] != "held" or row["owner_id"] != owner_id:
                raise ifc.InterfaceRefused(INTERFACE, "release",
                                           ifc.LEASE_NOT_HELD,
                                           "not a held lease of this owner")
            self._refuse_leftover(row, "release")
            conn.execute(
                "UPDATE leases SET state='released', released_at=?, "
                "release_owner_id=?, release_reason=? WHERE id=?",
                (now, owner_id, reason, lease_id))
        return self._lease(lease_id)

    def release_overdue(self, lease_id, lead_id, reason, process_list):
        if not lease_id or not lead_id or not reason:
            raise ifc.InterfaceRefused(INTERFACE, "release_overdue",
                                       ifc.ARGUMENT_MISSING)
        now = self._now()
        with self._writing("release_overdue") as conn:
            row = conn.execute("SELECT * FROM leases WHERE id=?",
                               (lease_id,)).fetchone()
            if row is None or row["state"] != "held":
                raise ifc.InterfaceRefused(INTERFACE, "release_overdue",
                                           ifc.LEASE_NOT_HELD)
            if not self._expired(row, now, "release_overdue"):
                raise ifc.InterfaceRefused(INTERFACE, "release_overdue",
                                           ifc.LEASE_NOT_EXPIRED,
                                           f"the lease ends at {row['ends_at']}")
            self._refuse_leftover(row, "release_overdue")
            conn.execute("DELETE FROM lease_processes WHERE lease_id=?",
                         (lease_id,))
            for process in process_list or ():
                self._record_process(conn, lease_id, process, None,
                                     "release_overdue")
            conn.execute(
                "UPDATE leases SET state='released', released_at=?, "
                "release_owner_id=?, release_reason=? WHERE id=?",
                (now, lead_id, reason, lease_id))
        return self._lease(lease_id)

    def held(self, scope=None):
        self._require_open("held")
        sql = "SELECT id FROM leases WHERE state='held'"
        params = ()
        if scope is not None:
            sql += " AND scope=?"
            params = (scope,)
        sql += " ORDER BY granted_at, id"
        return [self._lease(row["id"])
                for row in self._conn.execute(sql, params).fetchall()]

    def reclaim(self, lease_id, live):
        if not lease_id:
            raise ifc.InterfaceRefused(INTERFACE, "reclaim",
                                       ifc.ARGUMENT_MISSING)
        now = self._now()
        with self._writing("reclaim") as conn:
            row = conn.execute("SELECT * FROM leases WHERE id=?",
                               (lease_id,)).fetchone()
            if row is None or row["state"] != "held":
                raise ifc.InterfaceRefused(INTERFACE, "reclaim",
                                           ifc.LEASE_NOT_HELD)
            if not self._expired(row, now, "reclaim"):
                raise ifc.InterfaceRefused(INTERFACE, "reclaim",
                                           ifc.LEASE_NOT_EXPIRED,
                                           f"the lease ends at {row['ends_at']}")
            recorded = [ifc.ProcessIdentity(one["pid"], one["created_at"])
                        for one in conn.execute(
                            "SELECT pid, created_at FROM lease_processes "
                            "WHERE lease_id=?", (lease_id,)).fetchall()]
            seen = set()
            for process in list(recorded) + list(live or ()):
                pid = self._identity(process, "reclaim")
                key = (pid, process.created_at)
                if key in seen:
                    continue
                seen.add(key)
                state = self._state_of(process)
                if state == "alive":
                    raise ifc.InterfaceRefused(
                        INTERFACE, "reclaim", ifc.LEASE_CHILD_ALIVE,
                        f"pid {process.pid} is alive")
                if state == "unreadable":
                    raise ifc.InterfaceRefused(
                        INTERFACE, "reclaim", ifc.LEASE_CHILD_UNREADABLE,
                        f"pid {process.pid}: the creation time could not be "
                        f"read, so a dead process cannot be told from it")
            self._refuse_leftover(row, "reclaim")
            conn.execute("UPDATE leases SET state='reclaimed' WHERE id=?",
                         (lease_id,))
        return self._lease(lease_id)

    def acquire_remote_write(self, repo, owner_id, processes, ttl_seconds):
        if not repo:
            raise ifc.InterfaceRefused(INTERFACE, "acquire_remote_write",
                                       ifc.LEASE_INVALID,
                                       "a remote-write lease names its repo")
        return self.acquire("remote_write", repo, owner_id, processes,
                            ttl_seconds, None)

    # -- worktrees --------------------------------------------------------
    def close_worktree(self, lease_id, owner_id, reason=None):
        """Close a worktree lease: remove the tree, then release (STO-2, #55).

        LEASE_NOT_HELD when the caller is not the holder, when it is not held,
        and when the worktree is still on disk after the removal (the detail
        names what is left); LEASE_INVALID when the recorded path is not inside
        the declared `wt` class root. The removal is the sweeper's single path:
        a reparse point is removed as the link it is and never followed.
        """
        if not lease_id or not owner_id:
            raise ifc.InterfaceRefused(INTERFACE, "close_worktree",
                                       ifc.ARGUMENT_MISSING)
        now = self._now()
        with self._writing("close_worktree") as conn:
            row = conn.execute("SELECT * FROM leases WHERE id=?",
                               (lease_id,)).fetchone()
            if row is None or row["state"] != "held" or row["owner_id"] != owner_id:
                raise ifc.InterfaceRefused(INTERFACE, "close_worktree",
                                           ifc.LEASE_NOT_HELD,
                                           "not a held lease of this owner")
            tree = row["tmp_dir"]
            if tree:
                target = self._worktree(tree)
                if self._present(target):
                    sweeper.apply({"removed": [{"path": str(target)}]})
                    left = self._leftovers(target)
                    if left:
                        raise ifc.InterfaceRefused(
                            INTERFACE, "close_worktree", ifc.LEASE_NOT_HELD,
                            f"leftover worktree at {target}: {', '.join(left)} "
                            f"could not be removed; the lease stays held")
            conn.execute(
                "UPDATE leases SET state='released', released_at=?, "
                "release_owner_id=?, release_reason=? WHERE id=?",
                (now, owner_id, reason if reason is not None
                 else "worktree closed", lease_id))
        return self._lease(lease_id)

    # -- slots ------------------------------------------------------------
    def acquire_slot(self, lane, session_id, agent, ttl_seconds):
        if not lane or not session_id:
            raise ifc.InterfaceRefused(INTERFACE, "acquire_slot",
                                       ifc.ARGUMENT_MISSING,
                                       "a slot names its lane and its session")
        ttl = self._ttl(ttl_seconds, "acquire_slot")
        now = self._now()
        slot_id = "slot-" + uuid.uuid4().hex
        with self._writing("acquire_slot") as conn:
            try:
                conn.execute(
                    "INSERT INTO slot_leases(id, lane, session_id, agent, "
                    "taken_at, ends_at, state) VALUES(?, ?, ?, ?, ?, ?, 'held')",
                    (slot_id, lane, session_id, agent, now,
                     self._ends_at(now, ttl, "acquire_slot") if ttl else None))
            except sqlite3.IntegrityError as exc:
                raise (self._conflict("acquire_slot", exc) or exc) from None
        return self._slot(slot_id)

    def _slot(self, slot_id):
        row = self._conn.execute("SELECT * FROM slot_leases WHERE id=?",
                                 (slot_id,)).fetchone()
        if row is None:
            raise ifc.InterfaceRefused(INTERFACE, "read", ifc.LEASE_NOT_HELD,
                                       f"{slot_id!r} is not a slot")
        return ifc.SlotLease(row["id"], row["lane"], row["session_id"],
                             row["agent"], row["taken_at"], row["ends_at"],
                             row["state"])

    def release_slot(self, slot_id, session_id):
        if not slot_id or not session_id:
            raise ifc.InterfaceRefused(INTERFACE, "release_slot",
                                       ifc.ARGUMENT_MISSING)
        with self._writing("release_slot") as conn:
            cursor = conn.execute(
                "UPDATE slot_leases SET state='released' "
                "WHERE id=? AND session_id=? AND state='held'",
                (slot_id, session_id))
            if cursor.rowcount != 1:
                raise ifc.InterfaceRefused(INTERFACE, "release_slot",
                                           ifc.LEASE_NOT_HELD,
                                           "not a held slot of this session")
        return self._slot(slot_id)

    def held_slots(self, lane=None):
        self._require_open("held_slots")
        sql = "SELECT id FROM slot_leases WHERE state='held'"
        params = ()
        if lane is not None:
            sql += " AND lane=?"
            params = (lane,)
        sql += " ORDER BY taken_at, id"
        return [self._slot(row["id"])
                for row in self._conn.execute(sql, params).fetchall()]

    # -- the page source --------------------------------------------------
    def overdue(self, now=None, grace_seconds=OVERDUE_GRACE_SECONDS):
        """Leases held past their end beyond the grace, as page rows (STO-2).

        The page is delivered by S7a (4.3a item 2); this is the fact that is
        paged: one row per lease, with how long it has been past its end.
        `[]` is a legitimate answer and is never `None`.
        """
        self._require_open("overdue")
        current = _parse(now if now is not None else self._now(), "overdue")
        grace = int(grace_seconds)
        rows = self._conn.execute(
            "SELECT * FROM leases WHERE state='held' ORDER BY granted_at, id"
        ).fetchall()
        pages = []
        for row in rows:
            past = (current - _parse(row["ends_at"], "overdue")).total_seconds()
            if past > grace:
                pages.append({"lease_id": row["id"], "kind": row["kind"],
                              "scope": row["scope"], "owner_id": row["owner_id"],
                              "ends_at": row["ends_at"],
                              "overdue_seconds": int(past),
                              "page": "lease_overdue"})
        return pages
