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
    A **worktree** is keyed by its folder as well (see below), because two
    leases that spell one folder differently are one folder.
  * **Expired is a fact about `ends_at`, never a second stored state.** A lease
    past its end keeps `state='held'` (so the scope stays taken, which is what
    GOV-6 counts and what the sweeper's lease map needs) until `reclaim`,
    `release`, `release_overdue` or `reclaim_slot` ends it.
  * **Liveness is 4.3a item 6**: the Windows pid plus its creation time. A
    number that has been reused is another process; `created_at is None` never
    compares equal, which is how "unreadable = held" is expressed; a creation
    time of the wrong shape for a running pid is unreadable too; and any
    `OpenProcess` failure other than "no such process" is unreadable, so an
    error never reads as "dead". A recorded process's **living descendants**
    count as living (a grandchild outlives its parent).
  * **One time format, UTC with an explicit `Z`.** No local time, so no
    daylight-saving change can move an expiry, and a clock set back does not
    free a lease. A recorded time outside that shape refuses the call.
  * **A store that exists but cannot be read refuses.** Every open goes through
    `state_schema.open_control`, and the three tables are required at
    construction, so a store of another shape is refused rather than read as
    "no leases". A busy store refuses `lock_held` (retryable), never a raw
    `sqlite3` error.
  * **A path rule, not a delete.** See `close_worktree` and `_path_key`.

Conventions this module fixes (P06 and S7a read them, `docs/steps/S2-P05.md`
records them):

  * a **worktree** lease records its folder as `tmp_dir`, normalised with
    `_path_key`; a second lease on the same folder, a parent of it or a child
    of it is refused `lease_held`;
  * a **remote-write** repo key is `owner/name`, lower case, without a URL, a
    trailing slash or `.git`; anything else is refused `lease_invalid`;
  * a **slot** records the id of the `session` lease it belongs to
    (`slot_leases.lease_id`): the held lease of kind `session` whose scope is
    the slot's session id, or the `lease_id` the caller names. `slot_link`
    exposes it, and `reclaim_slot` frees an ended slot whose session is gone.

Stdlib only, Python 3.10.
"""
import os
import re
import shutil
import sqlite3
import stat
import subprocess
import sys
import uuid
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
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

# One time format: UTC, second resolution, explicit `Z`. `state_schema` writes
# local time for the ledger; the lease table has no cross-module reader and a
# lease must not move when the workstation's clock or zone does, so this store
# mints and requires UTC and refuses anything else (never read as "not
# expired").
TIME_FORMAT = "%Y-%m-%dT%H:%M:%SZ"
TIME_EXAMPLE = "2030-01-01T00:00:00Z"

# A ceiling on a lease's life: ten years. Beyond it, and for infinity, NaN or a
# bool, the call refuses rather than overflowing a date.
MAX_TTL_SECONDS = 10 * 365 * 86400

# A lease past its end pages after this long (GOV-1's 15 min dead-man interval).
OVERDUE_GRACE_SECONDS = 900

# Where a close moves a tree before deleting it: inside the same class root, so
# the move is one rename on one volume and either happens or does not.
TRASH_NAME = ".trash"
TRASH_GLOB = None  # set below: "<lease id>-<uuid>"

# What the store needs from the file (the schema names it per requirement).
REQUIRED_TABLES = schema.REQUIRED_TABLES["sto-2"]

_MAX_PID = 0xFFFFFFFF
_SYNCHRONIZE = 0x00100000
_WAIT_TIMEOUT = 0x00000102
_ERROR_INVALID_PARAMETER = 87
_TH32CS_SNAPPROCESS = 0x00000002


def wall_clock():
    """The wall clock in the one format this store writes (UTC, `Z`)."""
    return datetime.now(timezone.utc).strftime(TIME_FORMAT)


def _parse(value, call):
    """One recorded time; a value outside the format is refused, not guessed."""
    try:
        return datetime.strptime(str(value), TIME_FORMAT)
    except (TypeError, ValueError):
        raise ifc.InterfaceRefused(
            INTERFACE, call, ifc.LEASE_INVALID,
            f"the recorded time {value!r} is not {TIME_EXAMPLE} (UTC, one "
            f"format); it is not read as 'not expired'") from None


# ---------------------------------------------------------------------------
# Paths: one spelling per folder, and the rule for what a close may touch.
# ---------------------------------------------------------------------------

def _text(value, call, what, paths_ok=False):
    """A string argument; a Path is accepted only where a path is asked for."""
    if paths_ok and isinstance(value, os.PathLike):
        return os.fspath(value)
    if not isinstance(value, str):
        raise ifc.InterfaceRefused(INTERFACE, call, ifc.ARGUMENT_MISSING,
                                   f"{what} must be a string, not "
                                   f"{type(value).__name__}")
    return value


def _long(path):
    """The long spelling of an existing path (8.3 expanded); links are not followed."""
    if os.name != "nt":
        return path
    import ctypes
    buffer = ctypes.create_unicode_buffer(32768)
    written = ctypes.windll.kernel32.GetLongPathNameW(
        ctypes.c_wchar_p(str(path)), buffer, len(buffer))
    return buffer.value if written else str(path)


def _path_key(value, call="acquire", paths_ok=True):
    """The one *spelling* two references to one folder share.

    8.3 names expanded, case folded, `\\\\?\\` and `/` folded, `.` and `..`
    collapsed, and the trailing dots and spaces Windows ignores removed per
    component — so `C:\\w\\a`, `c:/w/a/`, `\\\\?\\C:\\w\\a` and `C:\\w\\a.` are
    one key. A **link is not followed**: a folder reached through a junction is
    a different key, and `_first_link` refuses such a folder (B2). A relative
    or empty path has no key.
    """
    text = _text(value, call, "a worktree path", paths_ok=paths_ok).strip()
    if not text:
        raise ifc.InterfaceRefused(INTERFACE, call, ifc.LEASE_INVALID,
                                   "a worktree lease names a folder")
    if text.startswith("\\\\?\\"):
        text = text[4:]
        if text[:4].upper() == "UNC\\":
            text = "\\\\" + text[4:]
    text = text.replace("/", "\\")
    parts = text.split("\\")
    cleaned = []
    for index, part in enumerate(parts):
        if index == 0 and (part.endswith(":") or part == ""):
            cleaned.append(part)                      # a drive or UNC anchor
            continue
        stripped = part.rstrip(". ")
        cleaned.append(stripped if stripped else part)
    text = "\\".join(cleaned)
    if not os.path.isabs(text):
        raise ifc.InterfaceRefused(
            INTERFACE, call, ifc.LEASE_INVALID,
            f"{value!r} is not an absolute path; a worktree is one")
    text = os.path.normpath(text)
    return os.path.normcase(_long(text)).rstrip("\\")


def _within_key(child, root):
    """True when `child` is `root` or under it, on folded keys."""
    return child == root or child.startswith(root + os.sep)


def _under(child_key, other_key):
    """True when the two keys name one folder or one contains the other."""
    return _within_key(child_key, other_key) or _within_key(other_key, child_key)


def _first_link(root, tree):
    """The first component under `root` that is a reparse point, or None.

    `os.path.islink` is False for a junction; every component between the class
    root and the tree is tested with `sweeper.is_reparse_point`, which sees it.
    The comparison is case-folded, because a stored key is, and each component
    is matched to its real name in its folder's listing.
    Returns "outside" when the tree is not under the root as spelled.
    """
    root_path = Path(_path_key(root, "read"))
    tree_path = Path(_path_key(tree, "read"))
    root_key = os.path.normcase(str(root_path))
    tree_key = os.path.normcase(str(tree_path))
    if not (tree_key == root_key or tree_key.startswith(root_key + os.sep)):
        return "outside"
    cursor = root_path
    for part in [one for one in tree_key[len(root_key):].split(os.sep) if one]:
        try:
            names = os.listdir(sweeper.extended_path(cursor))
        except OSError:
            return None                       # a component that does not exist
        match = next((name for name in names
                      if os.path.normcase(name) == part), part)
        cursor = cursor / match
        if sweeper.is_reparse_point(cursor):
            return str(cursor)
    return None


def _repo_scope(value, call):
    """`owner/name`, lower case, from the spellings a caller may hand in."""
    text = _text(value, call, "a repo").strip()
    text = re.sub(r"^[a-z][a-z0-9+.-]*://[^/]+/", "", text, flags=re.I)
    text = re.sub(r"^(?:[^@/]+@)?[^:/]+:", "", text)    # git@host:owner/name
    text = text.replace("\\", "/").strip("/")
    if text.lower().endswith(".git"):
        text = text[:-4]
    text = text.lower()
    parts = text.split("/")
    if len(parts) != 2 or not all(parts):
        raise ifc.InterfaceRefused(
            INTERFACE, call, ifc.LEASE_INVALID,
            f"{value!r} is not owner/name; a repo key is that shape, lower case,"
            f" without a URL, a trailing slash or .git")
    return text


# ---------------------------------------------------------------------------
# Processes: liveness by pid plus creation time, and the tree below them.
# ---------------------------------------------------------------------------

def _running(pid):
    """True, False, or None when the id may exist but cannot be observed.

    `OpenProcess(SYNCHRONIZE)` needs no read right, and `WaitForSingleObject(0)`
    answers whether the process is still running. A terminated process whose
    handle is still open reads as *not running* here, which is why the creation
    time is only consulted after this call. Only "invalid parameter" (no such
    process) is False; access denied, a failed wait and an unknown error are
    None, so an error never frees a lease. Never `os.kill(pid, 0)`: on Windows
    that terminates the process.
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
        return False if ctypes.get_last_error() == _ERROR_INVALID_PARAMETER \
            else None
    try:
        result = kernel32.WaitForSingleObject(handle, 0)
    finally:
        kernel32.CloseHandle(handle)
    if result == _WAIT_TIMEOUT:
        return True
    if result == 0:
        return False
    return None


def _process_table():
    """{pid: ppid} for every process, by Toolhelp; {} where it cannot be read."""
    if os.name != "nt":
        return {}
    import ctypes
    from ctypes import wintypes

    class PROCESSENTRY32W(ctypes.Structure):
        _fields_ = (("dwSize", wintypes.DWORD),
                    ("cntUsage", wintypes.DWORD),
                    ("th32ProcessID", wintypes.DWORD),
                    ("th32DefaultHeapID", ctypes.c_size_t),
                    ("th32ModuleID", wintypes.DWORD),
                    ("cntThreads", wintypes.DWORD),
                    ("th32ParentProcessID", wintypes.DWORD),
                    ("pcPriClassBase", ctypes.c_long),
                    ("dwFlags", wintypes.DWORD),
                    ("szExeFile", wintypes.WCHAR * 260))

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.CreateToolhelp32Snapshot.argtypes = (wintypes.DWORD,
                                                  wintypes.DWORD)
    kernel32.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
    kernel32.Process32FirstW.argtypes = (wintypes.HANDLE,
                                         ctypes.POINTER(PROCESSENTRY32W))
    kernel32.Process32FirstW.restype = wintypes.BOOL
    kernel32.Process32NextW.argtypes = (wintypes.HANDLE,
                                        ctypes.POINTER(PROCESSENTRY32W))
    kernel32.Process32NextW.restype = wintypes.BOOL
    kernel32.CloseHandle.argtypes = (wintypes.HANDLE,)
    kernel32.CloseHandle.restype = wintypes.BOOL
    invalid = wintypes.HANDLE(-1).value
    snapshot = kernel32.CreateToolhelp32Snapshot(_TH32CS_SNAPPROCESS, 0)
    if not snapshot or snapshot == invalid:
        return {}
    table = {}
    try:
        entry = PROCESSENTRY32W()
        entry.dwSize = ctypes.sizeof(PROCESSENTRY32W)
        if not kernel32.Process32FirstW(snapshot, ctypes.byref(entry)):
            return {}
        while True:
            table[int(entry.th32ProcessID)] = int(entry.th32ParentProcessID)
            if not kernel32.Process32NextW(snapshot, ctypes.byref(entry)):
                break
    finally:
        kernel32.CloseHandle(snapshot)
    return table


def _descendants(pids, table=None, depth_cap=32):
    """Living descendants of `pids` by the parent links, as a sorted list.

    Windows keeps the parent id in the child after the parent exits, so this
    finds a grandchild that outlived its parent while that number is not reused.
    A reused number can make an unrelated process look like a child: that only
    *holds* a lease, which is the safe direction.
    """
    table = _process_table() if table is None else table
    children = {}
    for pid, parent in table.items():
        children.setdefault(parent, []).append(pid)
    found = []
    seen = set(int(one) for one in pids)
    queue = list(seen)
    depth = 0
    while queue and depth < depth_cap:
        later = []
        for parent in queue:
            for child in children.get(parent, ()):
                if child in seen:
                    continue
                seen.add(child)
                found.append(child)
                later.append(child)
        queue = later
        depth += 1
    return sorted(found)


def _creation_shape(value):
    """True for a Windows FILETIME rendered as decimal text."""
    return isinstance(value, str) and value.isdigit() and 0 < len(value) <= 20


# ---------------------------------------------------------------------------
# git: the lead's ruling on unsaved work.
# ---------------------------------------------------------------------------

def _git(exe, tree, *args, timeout=60):
    try:
        return subprocess.run([exe, "-C", str(tree), "-c", "core.fsmonitor=false"]
                              + list(args), capture_output=True, text=True,
                              timeout=timeout)
    except (OSError, subprocess.SubprocessError):
        return None


def _git_exe():
    return shutil.which("git")


def _unsaved(tree, exe=None):
    """What the ruling protects in this tree: None, or (kind, detail).

    An unreadable answer is ("git-unknown", detail) — a refusal, never a pass.
    """
    marker = Path(str(tree)) / ".git"
    if not os.path.lexists(sweeper.extended_path(marker)):
        return None                     # not a git tree: nothing to protect
    exe = exe or _git_exe()
    if exe is None:
        return ("git-unknown", "git is not on PATH, so the tree cannot be read")
    status = _git(exe, tree, "status", "--porcelain", "--untracked-files=all")
    if status is None or status.returncode != 0:
        detail = (status.stdout + status.stderr).strip()[:200] if status \
            else "git did not answer"
        return ("git-unknown", detail)
    dirty = [line for line in status.stdout.splitlines() if line.strip()]
    if dirty:
        return ("unsaved", "; ".join(dirty[:5]) +
                (f" (+{len(dirty) - 5} more)" if len(dirty) > 5 else ""))
    unpushed = _git(exe, tree, "rev-list", "--count", "HEAD", "--not",
                    "--remotes")
    if unpushed is None or unpushed.returncode != 0:
        detail = (unpushed.stdout + unpushed.stderr).strip()[:200] \
            if unpushed else "git did not answer"
        return ("git-unknown", detail)
    try:
        ahead = int(unpushed.stdout.strip() or "0")
    except ValueError:
        return ("git-unknown", f"git printed {unpushed.stdout.strip()!r}")
    if ahead > 0:
        return ("unpushed", f"{ahead} commit(s) on no remote-tracking branch")
    return None


def _git_registration(tree):
    """The common git dir of a *linked* worktree, or None (B2 of the ruling)."""
    marker = Path(str(tree)) / ".git"
    if not os.path.isfile(sweeper.extended_path(marker)):
        return None
    try:
        text = marker.read_text(encoding="utf-8", errors="replace").strip()
    except OSError:
        return None
    if not text.lower().startswith("gitdir:"):
        return None
    gitdir = text.split(":", 1)[1].strip()
    if not os.path.isabs(gitdir):
        gitdir = os.path.join(str(tree), gitdir)
    worktrees = Path(os.path.abspath(gitdir))
    if worktrees.parent.name != "worktrees":
        return None
    return worktrees.parent.parent


def _make_writable(tree):
    """Clear the read-only bit so the sweeper can remove (links are not walked).

    Read-only files are ordinary in a checkout (git objects are read-only), and
    a removal that stops on one leaves a lease no call could free.
    """
    stack = [str(tree)]
    while stack:
        current = stack.pop()
        extended = sweeper.extended_path(current)
        try:
            info = os.lstat(extended)
        except OSError:
            continue
        is_link = sweeper.is_reparse_point(current)
        mode = stat.S_IWRITE | stat.S_IREAD
        if stat.S_ISDIR(info.st_mode) and not is_link:
            mode |= stat.S_IEXEC
        try:
            os.chmod(extended, mode)
        except OSError:
            pass
        if not stat.S_ISDIR(info.st_mode) or is_link:
            continue
        try:
            with os.scandir(extended) as entries:
                for entry in entries:
                    if not sweeper.is_reparse_point(entry.path):
                        stack.append(entry.path)
        except OSError:
            continue


class LeaseStore:
    """The `LeaseStore` implementation; one `control.db`, opened by the schema.

    `clock` is a zero-argument callable returning the one UTC format, so a test
    can age a lease without writing to the table; production passes nothing.
    `environ` is the table `paths` resolves against (a test points `wt` at a
    temporary class root); production passes nothing. `git_exe` names the git
    binary, so a test can show the refusal when git cannot answer.
    """

    def __init__(self, path, create=False, clock=None, environ=None,
                 git_exe=None):
        self.path = Path(path)
        self._clock = clock or wall_clock
        self._environ = environ
        self._git_exe = git_exe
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

    @staticmethod
    def _operational(call, exc):
        """A busy store is a retryable refusal, never a raw sqlite3 error (B5)."""
        text = str(exc).lower()
        if "locked" in text or "busy" in text:
            return ifc.InterfaceRefused(
                INTERFACE, call, ifc.LOCK_HELD,
                "the store is busy; the call changed nothing and can be "
                f"retried ({exc})")
        return None

    @contextmanager
    def _writing(self, call):
        """One short transaction: a lease and its processes land together.

        Never holds the write lock across file work (B5): every caller does its
        file work before or after this block.
        """
        self._require_open(call)
        try:
            self._conn.execute("BEGIN IMMEDIATE")
        except sqlite3.OperationalError as exc:
            raise (self._operational(call, exc) or exc) from None
        try:
            yield self._conn
        except BaseException:
            try:
                self._conn.execute("ROLLBACK")
            except sqlite3.Error:
                pass
            raise
        else:
            try:
                self._conn.execute("COMMIT")
            except sqlite3.OperationalError as exc:
                try:
                    self._conn.execute("ROLLBACK")
                except sqlite3.Error:
                    pass
                raise (self._operational(call, exc) or exc) from None

    # -- small helpers ----------------------------------------------------
    def _now(self):
        return str(self._clock())

    def _ends_at(self, now, ttl_seconds, call):
        try:
            moment = datetime.strptime(now, TIME_FORMAT) + timedelta(
                seconds=int(ttl_seconds))
        except (TypeError, ValueError, OverflowError):
            raise ifc.InterfaceRefused(
                INTERFACE, call, ifc.ARGUMENT_MISSING,
                f"a lease of {ttl_seconds!r}s does not fit the clock "
                f"{now!r}") from None
        return moment.strftime(TIME_FORMAT)

    def _ttl(self, ttl_seconds, call):
        if isinstance(ttl_seconds, bool) or not isinstance(ttl_seconds,
                                                          (int, float)):
            raise ifc.InterfaceRefused(
                INTERFACE, call, ifc.ARGUMENT_MISSING,
                f"ttl_seconds {ttl_seconds!r} is not a number of seconds")
        number = float(ttl_seconds)
        if number != number or number in (float("inf"), float("-inf")):
            raise ifc.InterfaceRefused(
                INTERFACE, call, ifc.ARGUMENT_MISSING,
                f"ttl_seconds {ttl_seconds!r} is not a finite number")
        if number < 0:
            raise ifc.InterfaceRefused(INTERFACE, call, ifc.ARGUMENT_MISSING,
                                       "a lease may not end before it starts")
        if number > MAX_TTL_SECONDS:
            raise ifc.InterfaceRefused(
                INTERFACE, call, ifc.ARGUMENT_MISSING,
                f"ttl_seconds {ttl_seconds!r} is longer than "
                f"{MAX_TTL_SECONDS}s (ten years)")
        return int(number)

    def _pid(self, value, call):
        if isinstance(value, bool) or not isinstance(value, int):
            raise ifc.InterfaceRefused(
                INTERFACE, call, ifc.ARGUMENT_MISSING,
                f"a process id is a whole number, not {type(value).__name__}")
        if not 1 <= value <= _MAX_PID:
            raise ifc.InterfaceRefused(
                INTERFACE, call, ifc.ARGUMENT_MISSING,
                f"a process id is 1..{_MAX_PID}, not {value}")
        return value

    def _identity(self, process, call):
        if not isinstance(process, ifc.ProcessIdentity):
            raise ifc.InterfaceRefused(INTERFACE, call, ifc.ARGUMENT_MISSING,
                                       "a process is a ProcessIdentity")
        return self._pid(process.pid, call)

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

    def _record_process(self, conn, lease_id, process, role, call):
        pid = self._identity(process, call)
        existing = conn.execute(
            "SELECT created_at, role FROM lease_processes "
            "WHERE lease_id=? AND pid=?", (lease_id, pid)).fetchone()
        if existing is None:
            conn.execute(
                "INSERT INTO lease_processes(lease_id, pid, created_at, role) "
                "VALUES(?, ?, ?, ?)",
                (lease_id, pid, process.created_at, role))
            return
        if existing["created_at"] == process.created_at:
            return
        known = ifc.ProcessIdentity(pid, existing["created_at"])
        if self._state_of(known) == "alive":
            raise ifc.InterfaceRefused(
                INTERFACE, call, ifc.LEASE_INVALID,
                f"pid {pid} is alive as {known.as_dict()}; a live process is "
                f"not re-identified")
        conn.execute(
            "UPDATE lease_processes SET created_at=?, role=COALESCE(?, role) "
            "WHERE lease_id=? AND pid=?",
            (process.created_at, role, lease_id, pid))

    @staticmethod
    def _state_of(process):
        """alive / dead / unreadable for one identity (4.3a item 6)."""
        if not process.readable:
            return "unreadable"
        running = _running(int(process.pid))
        if running is None:
            return "unreadable"
        if not running:
            return "dead"
        if not _creation_shape(process.created_at):
            return "unreadable"
        current = ifc.process_creation_time(int(process.pid))
        if current is None:
            return "unreadable"
        return "alive" if current == process.created_at else "dead"

    def _children_alive(self, processes):
        """The first living descendant of any of `processes`, or None."""
        pids = [int(one.pid) for one in processes]
        if not pids:
            return None
        found = _descendants(pids)
        return found[0] if found else None

    def _expired(self, row, now, call):
        return _parse(row["ends_at"], call) <= _parse(now, call)

    # -- scope keys -------------------------------------------------------
    @staticmethod
    def _repo_or_none(text):
        try:
            return _repo_scope(text, "read")
        except ifc.InterfaceRefused:
            return None

    def _scope_matches(self, row, wanted):
        """One rule for `held(scope)`: the same spelling the key uses."""
        stored = row["scope"]
        if isinstance(wanted, os.PathLike):
            wanted = os.fspath(wanted)
        if not isinstance(wanted, str):
            return False
        if stored.lower() == wanted.strip().lower():
            return True
        if row["kind"] == "remote_write":
            left, right = self._repo_or_none(stored), self._repo_or_none(wanted)
            return left is not None and left == right
        if row["kind"] == "worktree" and row["tmp_dir"]:
            try:
                return _path_key(row["tmp_dir"], "read") == _path_key(wanted,
                                                                     "read")
            except ifc.InterfaceRefused:
                return False
        return False

    # -- worktree folder keys --------------------------------------------
    def _folder_key(self, row):
        if row["kind"] != "worktree" or not row["tmp_dir"]:
            return None
        try:
            return _path_key(row["tmp_dir"], "read")
        except ifc.InterfaceRefused:
            return None

    def _other_folders(self, key, exclude=None):
        """Held or expired worktree folders that are `key` or overlap it."""
        clashes = []
        for row in self._conn.execute(
                "SELECT * FROM leases WHERE state IN ('held', 'expired') "
                "AND kind='worktree' AND tmp_dir IS NOT NULL").fetchall():
            if exclude is not None and row["id"] == exclude:
                continue
            other = self._folder_key(row)
            if other is not None and _under(key, other):
                clashes.append((row["id"], row["tmp_dir"]))
        return clashes

    def _root(self, call):
        root = paths.get("wt", self._environ)
        try:
            sweeper.assert_sweepable(root, self._environ)
        except sweeper.SweepRefused as exc:
            raise ifc.InterfaceRefused(
                INTERFACE, call, ifc.LEASE_INVALID,
                f"the worktree class root {root} is not a root a sweep may "
                f"touch: {exc.reason}") from None
        return Path(root)

    # -- leases -----------------------------------------------------------
    def acquire(self, kind, scope, owner_id, processes=(),
                ttl_seconds=0, tmp_dir=None):
        """Take a lease.

        `lease_held` (a live or expired holder of the scope, or of the folder),
        `lease_invalid` (a kind outside the closed list, an empty scope, a repo
        key that is not owner/name, an unusable folder), `argument_missing`
        (no owner, a ttl that is not a finite number of seconds, a process that
        is not a ProcessIdentity, a non-string scope), `lock_held` (the store
        is busy: nothing changed, retry).
        """
        if not kind or kind not in schema.LEASE_KINDS:
            raise ifc.InterfaceRefused(INTERFACE, "acquire", ifc.LEASE_INVALID,
                                       f"{kind!r} is not one of "
                                       f"{list(schema.LEASE_KINDS)}")
        scope = _text(scope, "acquire", "a scope")
        if not scope.strip():
            raise ifc.InterfaceRefused(INTERFACE, "acquire", ifc.LEASE_INVALID,
                                       "a lease names its scope")
        if not owner_id:
            raise ifc.InterfaceRefused(INTERFACE, "acquire",
                                       ifc.ARGUMENT_MISSING)
        owner_id = _text(owner_id, "acquire", "an owner")
        ttl = self._ttl(ttl_seconds, "acquire")
        folder = None
        if tmp_dir is not None:
            folder = _path_key(tmp_dir, "acquire")
        if kind == "worktree" and folder is not None:
            root = self._root("acquire")
            root_key = _path_key(root, "acquire")
            if not _within_key(folder, root_key) or folder == root_key:
                raise ifc.InterfaceRefused(
                    INTERFACE, "acquire", ifc.LEASE_INVALID,
                    f"{tmp_dir!r} is not a tree inside the worktree class "
                    f"root {root}")
            link = _first_link(root, tmp_dir)
            if link is not None:
                raise ifc.InterfaceRefused(
                    INTERFACE, "acquire", ifc.LEASE_INVALID,
                    f"{folder if link == 'outside' else link} is a link "
                    f"between the worktree root and the folder; a folder "
                    f"reached through a link is not leased")
            clashes = self._other_folders(folder)
            if clashes:
                raise ifc.InterfaceRefused(
                    INTERFACE, "acquire", ifc.LEASE_HELD,
                    f"another lease holds an overlapping folder: "
                    f"{clashes[0][1]} ({clashes[0][0]})")
        now = self._now()
        lease_id = "lease-" + uuid.uuid4().hex
        with self._writing("acquire") as conn:
            try:
                conn.execute(
                    "INSERT INTO leases(id, kind, scope, owner_id, tmp_dir, "
                    "granted_at, ends_at, state) VALUES(?, ?, ?, ?, ?, ?, ?, "
                    "'held')",
                    (lease_id, kind, scope, owner_id, folder, now,
                     self._ends_at(now, ttl, "acquire")))
            except sqlite3.IntegrityError as exc:
                raise (self._conflict("acquire", exc) or exc) from None
            for process in processes or ():
                self._record_process(conn, lease_id, process, None, "acquire")
        return self._lease(lease_id)

    def add_process(self, lease_id, process, role=None):
        """Record one more process under a held lease.

        `lease_not_held` (no such held lease), `argument_missing`, `lease_invalid`
        (the pid is already on the lease as a *different* identity and that
        process is alive), `lock_held`.
        """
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
        """Release a held lease by its owner.

        `lease_not_held` (not a held lease of this owner, or a worktree whose
        folder is still on disk), `argument_missing`, `lock_held`. The checks
        run with no transaction open and the update is one conditional
        statement, so a race with another close ends as `lease_not_held`.
        """
        if not lease_id or not owner_id:
            raise ifc.InterfaceRefused(INTERFACE, "release",
                                       ifc.ARGUMENT_MISSING)
        row = self._row(lease_id)
        if row is None or row["state"] != "held" or row["owner_id"] != owner_id:
            raise ifc.InterfaceRefused(INTERFACE, "release", ifc.LEASE_NOT_HELD,
                                       "not a held lease of this owner")
        self._refuse_leftover(row, "release")
        now = self._now()
        with self._writing("release") as conn:
            cursor = conn.execute(
                "UPDATE leases SET state='released', released_at=?, "
                "release_owner_id=?, release_reason=? "
                "WHERE id=? AND state='held' AND owner_id=?",
                (now, owner_id, reason, lease_id, owner_id))
            if cursor.rowcount != 1:
                raise ifc.InterfaceRefused(
                    INTERFACE, "release", ifc.LEASE_NOT_HELD,
                    "the lease ended while it was checked")
        return self._lease(lease_id)

    def release_overdue(self, lease_id, lead_id, reason, process_list):
        """The lead's release of a lease past its end, always possible.

        The recorded processes are kept and the supplied ones added, as
        evidence; a worktree folder that is still on disk is *recorded* in the
        release reason and the note, and is not deleted (B4).
        `lease_not_held` (no such held lease), `lease_not_expired`,
        `argument_missing`, `lock_held`.
        """
        if not lease_id or not lead_id or not reason:
            raise ifc.InterfaceRefused(INTERFACE, "release_overdue",
                                       ifc.ARGUMENT_MISSING)
        row = self._row(lease_id)
        if row is None or row["state"] != "held":
            raise ifc.InterfaceRefused(INTERFACE, "release_overdue",
                                       ifc.LEASE_NOT_HELD)
        now = self._now()
        if not self._expired(row, now, "release_overdue"):
            raise ifc.InterfaceRefused(INTERFACE, "release_overdue",
                                       ifc.LEASE_NOT_EXPIRED,
                                       f"the lease ends at {row['ends_at']}")
        for process in process_list or ():
            self._identity(process, "release_overdue")
        leftover = self._leftover(row)
        note = f"leftover at release: {leftover}" if leftover else None
        with self._writing("release_overdue") as conn:
            for process in process_list or ():
                self._record_process(conn, lease_id, process, None,
                                     "release_overdue")
            cursor = conn.execute(
                "UPDATE leases SET state='released', released_at=?, "
                "release_owner_id=?, release_reason=?, note=COALESCE(?, note) "
                "WHERE id=? AND state='held'",
                (now, lead_id, reason, note, lease_id))
            if cursor.rowcount != 1:
                raise ifc.InterfaceRefused(
                    INTERFACE, "release_overdue", ifc.LEASE_NOT_HELD,
                    "the lease ended while it was checked")
        return self._lease(lease_id)

    def held(self, scope=None):
        """Held leases, never None; `[]` is a legitimate answer.

        `scope` matches by the same spelling the licence key uses: a repo is
        compared as owner/name in either case, a worktree folder as a real
        normalised path, anything else by folded text.
        """
        self._require_open("held")
        rows = self._conn.execute(
            "SELECT * FROM leases WHERE state='held' "
            "ORDER BY granted_at, id").fetchall()
        return [self._lease(row["id"]) for row in rows
                if scope is None or self._scope_matches(row, scope)]

    def reclaim(self, lease_id, live):
        """Reclaim an expired lease whose processes are gone.

        `lease_not_held` (no such held lease, or a worktree folder still on
        disk), `lease_not_expired`, `lease_child_alive` (a recorded process, a
        supplied one, or a living descendant of either), `lease_child_unreadable`
        (an identity without a usable creation time, an unobservable process),
        `argument_missing`, `lock_held`.
        """
        if not lease_id:
            raise ifc.InterfaceRefused(INTERFACE, "reclaim",
                                       ifc.ARGUMENT_MISSING)
        row = self._row(lease_id)
        if row is None or row["state"] != "held":
            raise ifc.InterfaceRefused(INTERFACE, "reclaim", ifc.LEASE_NOT_HELD)
        now = self._now()
        if not self._expired(row, now, "reclaim"):
            raise ifc.InterfaceRefused(INTERFACE, "reclaim",
                                       ifc.LEASE_NOT_EXPIRED,
                                       f"the lease ends at {row['ends_at']}")
        recorded = [ifc.ProcessIdentity(one["pid"], one["created_at"])
                    for one in self._conn.execute(
                        "SELECT pid, created_at FROM lease_processes "
                        "WHERE lease_id=?", (lease_id,)).fetchall()]
        self._refuse_living(recorded, live, "reclaim")
        self._refuse_leftover(row, "reclaim")
        with self._writing("reclaim") as conn:
            cursor = conn.execute(
                "UPDATE leases SET state='reclaimed' "
                "WHERE id=? AND state='held'", (lease_id,))
            if cursor.rowcount != 1:
                raise ifc.InterfaceRefused(
                    INTERFACE, "reclaim", ifc.LEASE_NOT_HELD,
                    "the lease ended while it was checked")
        return self._lease(lease_id)

    def _refuse_living(self, recorded, supplied, call):
        seen = set()
        for process in list(recorded) + list(supplied or ()):
            self._identity(process, call)
            key = (int(process.pid), process.created_at)
            if key in seen:
                continue
            seen.add(key)
            state = self._state_of(process)
            if state == "alive":
                raise ifc.InterfaceRefused(
                    INTERFACE, call, ifc.LEASE_CHILD_ALIVE,
                    f"pid {process.pid} is alive")
            if state == "unreadable":
                raise ifc.InterfaceRefused(
                    INTERFACE, call, ifc.LEASE_CHILD_UNREADABLE,
                    f"pid {process.pid}: its creation time cannot be read, so "
                    f"a dead process cannot be told from it")
        descendant = self._children_alive(list(recorded) + list(supplied or ()))
        if descendant is not None:
            raise ifc.InterfaceRefused(
                INTERFACE, call, ifc.LEASE_CHILD_ALIVE,
                f"pid {descendant} is a living descendant of a recorded "
                f"process")

    def acquire_remote_write(self, repo, owner_id, processes, ttl_seconds):
        """The one remote-write holder for a repo; the key is `owner/name`.

        `lease_held`, `lease_invalid` (a repo that is not owner/name),
        `argument_missing`, `lock_held`.
        """
        if not repo:
            raise ifc.InterfaceRefused(INTERFACE, "acquire_remote_write",
                                       ifc.LEASE_INVALID,
                                       "a remote-write lease names its repo")
        key = _repo_scope(repo, "acquire_remote_write")
        return self.acquire("remote_write", key, owner_id, processes,
                            ttl_seconds, None)

    # -- worktrees --------------------------------------------------------
    def _trash_root(self, root):
        return Path(root) / TRASH_NAME

    def _trash_entries(self, root, lease_id):
        folder = self._trash_root(root)
        if not os.path.isdir(sweeper.extended_path(folder)):
            return []
        try:
            names = os.listdir(sweeper.extended_path(folder))
        except OSError:
            return []
        return sorted(folder / name for name in names
                      if name.startswith(lease_id + "-"))

    def _leftover(self, row):
        """The path a close still has to deal with for this lease, or None."""
        if row["kind"] != "worktree" or not row["tmp_dir"]:
            return None
        if os.path.lexists(sweeper.extended_path(row["tmp_dir"])):
            return row["tmp_dir"]
        root = self._root("close_worktree")
        entries = self._trash_entries(root, row["id"])
        return str(entries[0]) if entries else None

    def _refuse_leftover(self, row, call):
        """A worktree whose folder is on disk is closed, never released (B4)."""
        leftover = self._leftover(row)
        if leftover is None:
            return
        raise ifc.InterfaceRefused(
            INTERFACE, call, ifc.LEASE_NOT_HELD,
            f"leftover worktree at {leftover}: it is still on disk, so the "
            f"scope is not freed under it; close_worktree removes it, and the "
            f"lead's release_overdue frees the lease and records it")

    def close_worktree(self, lease_id, owner_id, reason=None,
                       discard_unsaved=False):
        """Close a worktree lease: check, move the tree aside, release, delete.

        `lease_not_held` (not a held lease of this owner; a recorded process is
        alive; the folder could not be moved aside; the tree holds unsaved work
        or a commit on no remote-tracking branch), `lease_invalid` (the folder
        is the class root itself or outside it, a link lies between the root and
        the tree, the folder overlaps another lease's, git cannot answer),
        `argument_missing` (`discard_unsaved` without a reason), `lock_held`.

        The order is the one that makes a kill repeatable: every check runs
        with no transaction open; the tree is then **renamed** into
        `<root>/.trash/<lease id>-<uuid>` — one rename on one volume, which
        fails cleanly while any process holds the tree, so nothing is ever
        half-deleted at the leased path; the git registration of a linked
        worktree is pruned; the renamed tree is deleted outside any
        transaction; and the lease is released in one short transaction that
        records a remaining trash entry in `note`.

        **The window that remains:** between the component check and the
        rename, another writer could replace a component with a link and
        redirect the rename. The two calls are adjacent, the tree must be a
        strict child of the class root, and the harness's own processes do not
        write the worktree root (3.1); a link found at either moment is
        refused. That is a stated limit, not a defence.
        """
        if not lease_id or not owner_id:
            raise ifc.InterfaceRefused(INTERFACE, "close_worktree",
                                       ifc.ARGUMENT_MISSING)
        if discard_unsaved and not (isinstance(reason, str) and reason.strip()):
            raise ifc.InterfaceRefused(
                INTERFACE, "close_worktree", ifc.ARGUMENT_MISSING,
                "discarding unsaved work needs an explicit reason, which is "
                "recorded")
        row = self._row(lease_id)
        if row is None or row["state"] != "held" or row["owner_id"] != owner_id:
            raise ifc.InterfaceRefused(INTERFACE, "close_worktree",
                                       ifc.LEASE_NOT_HELD,
                                       "not a held lease of this owner")
        tree = row["tmp_dir"]
        if not tree or row["kind"] != "worktree":
            # a lease of another kind has no tree this call may remove; closing
            # it is releasing it
            return self._finish_close(lease_id, owner_id, reason, None)
        root = self._root("close_worktree")
        key = _path_key(tree, "close_worktree")
        root_key = _path_key(root, "close_worktree")
        if key == root_key:
            raise ifc.InterfaceRefused(
                INTERFACE, "close_worktree", ifc.LEASE_INVALID,
                f"{tree} is the worktree class root itself, not a tree in it")
        if not _within_key(key, root_key):
            raise ifc.InterfaceRefused(
                INTERFACE, "close_worktree", ifc.LEASE_INVALID,
                f"{tree} is not inside the worktree class root {root}")
        found = paths.root_of(Path(key), environ=self._environ)
        if found is None or found[0] != "wt":
            raise ifc.InterfaceRefused(
                INTERFACE, "close_worktree", ifc.LEASE_INVALID,
                f"{tree} resolves outside the worktree class root "
                f"({found[0] if found else 'no declared root'})")
        link = _first_link(root, tree)
        if link == "outside":
            raise ifc.InterfaceRefused(
                INTERFACE, "close_worktree", ifc.LEASE_INVALID,
                f"{tree} is not under the worktree class root {root} as spelled")
        if link is not None:
            raise ifc.InterfaceRefused(
                INTERFACE, "close_worktree", ifc.LEASE_INVALID,
                f"{link} is a link between the worktree root and {tree}; a "
                f"close never removes through one")
        clashes = self._other_folders(key, exclude=lease_id)
        if clashes:
            raise ifc.InterfaceRefused(
                INTERFACE, "close_worktree", ifc.LEASE_INVALID,
                f"{tree} is one folder with another held lease's tree: "
                f"{clashes[0][1]} ({clashes[0][0]})")
        recorded = [ifc.ProcessIdentity(one["pid"], one["created_at"])
                    for one in self._conn.execute(
                        "SELECT pid, created_at FROM lease_processes "
                        "WHERE lease_id=?", (lease_id,)).fetchall()]
        self._refuse_living(recorded, (), "close_worktree")

        # what has to move: the leased tree, or what a killed close left behind
        source = None
        if os.path.lexists(sweeper.extended_path(tree)):
            source = Path(tree)
        else:
            entries = self._trash_entries(root, lease_id)
            if entries:
                source = entries[0]
        registration = None
        if source is not None:
            unsaved = _unsaved(source, self._git_exe)
            if unsaved is not None:
                kind, detail = unsaved
                if kind == "git-unknown":
                    raise ifc.InterfaceRefused(
                        INTERFACE, "close_worktree", ifc.LEASE_INVALID,
                        f"git cannot answer for {source}: {detail}; the tree is "
                        f"not deleted on an unknown")
                if not discard_unsaved:
                    found = ("unsaved work" if kind == "unsaved"
                             else "a commit on no remote-tracking branch")
                    raise ifc.InterfaceRefused(
                        INTERFACE, "close_worktree", ifc.LEASE_NOT_HELD,
                        f"{source} holds {found}: {detail}. The lead may "
                        f"discard it with an explicit reason")
            registration = _git_registration(source)
            trash = self._trash_root(root)
            try:
                os.makedirs(sweeper.extended_path(trash), exist_ok=True)
            except OSError as exc:
                raise ifc.InterfaceRefused(
                    INTERFACE, "close_worktree", ifc.LEASE_NOT_HELD,
                    f"no trash folder under {root}: {exc}; nothing was moved"
                ) from None
            moved = trash / ("%s-%s" % (lease_id, uuid.uuid4().hex))
            # the check again, immediately before the move
            again = _first_link(root, source)
            if again is not None:
                raise ifc.InterfaceRefused(
                    INTERFACE, "close_worktree", ifc.LEASE_INVALID,
                    f"{source if again == 'outside' else again} is a link at "
                    f"the moment of the move; nothing was moved")
            try:
                os.rename(sweeper.extended_path(source),
                          sweeper.extended_path(moved))
            except OSError as exc:
                raise ifc.InterfaceRefused(
                    INTERFACE, "close_worktree", ifc.LEASE_NOT_HELD,
                    f"{source} could not be moved aside ({type(exc).__name__}: "
                    f"{exc}); it is held open or on another volume, and "
                    f"nothing was changed") from None
            source = moved
        if registration is not None:
            self._prune_registration(registration)
        note = None
        if source is not None:
            _make_writable(source)
            sweeper.apply({"removed": [{"path": str(source)}]})
            if os.path.lexists(sweeper.extended_path(source)):
                note = (f"trash remainder at {source}: the sweeper removes it "
                        f"on its next pass")
        return self._finish_close(lease_id, owner_id, reason, note,
                                  discarded=bool(discard_unsaved))

    def _prune_registration(self, common):
        exe = self._git_exe or _git_exe()
        if exe is None:
            raise ifc.InterfaceRefused(
                INTERFACE, "close_worktree", ifc.LEASE_INVALID,
                f"the tree is moved aside but git is not on PATH, so its "
                f"registration under {common} cannot be removed")
        try:
            proc = subprocess.run([exe, "--git-dir", str(common), "worktree",
                                   "prune"], capture_output=True, text=True,
                                  timeout=120)
        except (OSError, subprocess.SubprocessError) as exc:
            raise ifc.InterfaceRefused(
                INTERFACE, "close_worktree", ifc.LEASE_INVALID,
                f"git worktree prune did not run: {exc}") from None
        if proc.returncode != 0:
            raise ifc.InterfaceRefused(
                INTERFACE, "close_worktree", ifc.LEASE_INVALID,
                f"git worktree prune failed: "
                f"{(proc.stdout + proc.stderr).strip()[:200]}")

    def _finish_close(self, lease_id, owner_id, reason, note, discarded=False):
        now = self._now()
        if discarded and reason:
            reason = f"discarded unsaved work: {reason}"
        with self._writing("close_worktree") as conn:
            row = conn.execute("SELECT state, owner_id FROM leases WHERE id=?",
                               (lease_id,)).fetchone()
            if row is None or row["state"] != "held" or row["owner_id"] != owner_id:
                # another close released it while this one moved the tree; the
                # tree is already gone, so only the lease row is left alone
                return self._lease(lease_id)
            conn.execute(
                "UPDATE leases SET state='released', released_at=?, "
                "release_owner_id=?, release_reason=?, note=COALESCE(?, note) "
                "WHERE id=?", (now, owner_id,
                               reason if reason is not None
                               else "worktree closed", note, lease_id))
        return self._lease(lease_id)

    # -- slots ------------------------------------------------------------
    def acquire_slot(self, lane, session_id, agent, ttl_seconds, lease_id=None):
        """One slot of the dynamic cap (GOV-6).

        `lease_held` (this session holds a slot), `argument_missing`,
        `lock_held`. The slot records the `session` lease it belongs to: the
        `lease_id` the caller names, or the held lease of kind `session` whose
        scope is this session id. P06 reads it with `slot_link`.
        """
        if not lane or not session_id:
            raise ifc.InterfaceRefused(INTERFACE, "acquire_slot",
                                       ifc.ARGUMENT_MISSING,
                                       "a slot names its lane and its session")
        lane = _text(lane, "acquire_slot", "a lane")
        session_id = _text(session_id, "acquire_slot", "a session")
        ttl = self._ttl(ttl_seconds, "acquire_slot")
        if lease_id is None:
            row = self._conn.execute(
                "SELECT id FROM leases WHERE kind='session' AND scope=? "
                "AND state='held' ORDER BY granted_at, id", (session_id,)
            ).fetchone()
            lease_id = row["id"] if row else None
        now = self._now()
        slot_id = "slot-" + uuid.uuid4().hex
        with self._writing("acquire_slot") as conn:
            try:
                conn.execute(
                    "INSERT INTO slot_leases(id, lane, session_id, agent, "
                    "lease_id, taken_at, ends_at, state) VALUES(?, ?, ?, ?, ?, "
                    "?, ?, 'held')",
                    (slot_id, lane, session_id, agent, lease_id, now,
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

    def slot_link(self, slot_id):
        """The lease a slot belongs to, or None (the frozen SlotLease has no
        field for it; `slot_leases.lease_id` carries it)."""
        self._require_open("slot_link")
        row = self._conn.execute("SELECT lease_id FROM slot_leases WHERE id=?",
                                 (slot_id,)).fetchone()
        if row is None:
            raise ifc.InterfaceRefused(INTERFACE, "slot_link",
                                       ifc.LEASE_NOT_HELD)
        return row["lease_id"]

    def reclaim_slot(self, slot_id, live=()):
        """Free an ended slot whose session is gone (GOV-6).

        `lease_not_held` (no such held slot), `lease_not_expired` (its end time
        has not passed; a slot without one is released, never reclaimed),
        `lease_child_alive` / `lease_child_unreadable` (the session lease it is
        linked to, or a supplied process, is alive or unreadable),
        `argument_missing`, `lock_held`.
        """
        if not slot_id:
            raise ifc.InterfaceRefused(INTERFACE, "reclaim_slot",
                                       ifc.ARGUMENT_MISSING)
        row = self._conn.execute("SELECT * FROM slot_leases WHERE id=?",
                                 (slot_id,)).fetchone()
        if row is None or row["state"] != "held":
            raise ifc.InterfaceRefused(INTERFACE, "reclaim_slot",
                                       ifc.LEASE_NOT_HELD)
        if not row["ends_at"]:
            raise ifc.InterfaceRefused(
                INTERFACE, "reclaim_slot", ifc.LEASE_NOT_EXPIRED,
                "a slot with no end time is released, never reclaimed")
        if _parse(row["ends_at"], "reclaim_slot") > _parse(self._now(),
                                                           "reclaim_slot"):
            raise ifc.InterfaceRefused(
                INTERFACE, "reclaim_slot", ifc.LEASE_NOT_EXPIRED,
                f"the slot ends at {row['ends_at']}")
        recorded = []
        if row["lease_id"]:
            recorded = [ifc.ProcessIdentity(one["pid"], one["created_at"])
                        for one in self._conn.execute(
                            "SELECT pid, created_at FROM lease_processes "
                            "WHERE lease_id=?", (row["lease_id"],)).fetchall()]
        self._refuse_living(recorded, live, "reclaim_slot")
        with self._writing("reclaim_slot") as conn:
            cursor = conn.execute(
                "UPDATE slot_leases SET state='reclaimed' "
                "WHERE id=? AND state='held'", (slot_id,))
            if cursor.rowcount != 1:
                raise ifc.InterfaceRefused(
                    INTERFACE, "reclaim_slot", ifc.LEASE_NOT_HELD,
                    "the slot ended while it was checked")
        return self._slot(slot_id)

    def release_slot(self, slot_id, session_id):
        """Release a slot; `lease_not_held` when the caller is not the holder."""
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
        """Held slots, never None; `[]` is a legitimate answer.

        A slot whose end time has passed is still `held` until `release_slot` or
        `reclaim_slot` ends it, so the caller that pages on slots sees it.
        """
        self._require_open("held_slots")
        rows = self._conn.execute(
            "SELECT * FROM slot_leases WHERE state='held' "
            "ORDER BY taken_at, id").fetchall()
        slots = [ifc.SlotLease(row["id"], row["lane"], row["session_id"],
                               row["agent"], row["taken_at"], row["ends_at"],
                               row["state"]) for row in rows]
        return [slot for slot in slots if lane is None or slot.lane == lane]

    # -- the page source --------------------------------------------------
    def overdue(self, now=None, grace_seconds=OVERDUE_GRACE_SECONDS):
        """Leases held past their end beyond the grace, as page rows (STO-2).

        One row per held lease: `page="lease_overdue"` with
        `overdue_seconds`, or `page="lease_unreadable"` when that row's end
        time cannot be read — one bad row is reported as such and never hides
        the others. The delivery is S7a's (4.3a item 2); this is the fact.
        `[]` is a legitimate answer and is never `None`.
        """
        self._require_open("overdue")
        current = _parse(now if now is not None else self._now(), "overdue")
        grace = self._ttl(grace_seconds, "overdue")
        rows = self._conn.execute(
            "SELECT * FROM leases WHERE state='held' ORDER BY granted_at, id"
        ).fetchall()
        pages = []
        for row in rows:
            base = {"lease_id": row["id"], "kind": row["kind"],
                    "scope": row["scope"], "owner_id": row["owner_id"],
                    "ends_at": row["ends_at"]}
            try:
                past = (current - _parse(row["ends_at"], "overdue")
                        ).total_seconds()
            except ifc.InterfaceRefused as exc:
                base.update({"page": "lease_unreadable", "overdue_seconds": None,
                             "detail": exc.detail})
                pages.append(base)
                continue
            if past > grace:
                base.update({"page": "lease_overdue",
                             "overdue_seconds": int(past)})
                pages.append(base)
        return pages
