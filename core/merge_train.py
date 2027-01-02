#!/usr/bin/env python3
"""merge_train - the MRG-3 merge train: compose, test once, land nothing else.

Seven rules (entry run, order, compose, derived files, one run per SHA,
bisect with a base probe and a repeated red prefix, compare-and-swap
landing with a read-back), a result check before anything runs, a dry run
that writes nothing, and a record reconciled after a restart. The derived
command is `python -I -B T/<script>` with its cwd in the data folder: only the
base code runs and only declared outputs come back. Stdlib only, 3.10.
"""
import argparse
import hashlib
import json
import os
import queue
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Iterable, List, Mapping, Optional, Tuple

DERIVED_RULE_PATH = "derived.json"
KNOWN_LIMITS = {"rename_edit": (
    "a rename plus an edit of the same file can be named as a lost change for the "
    "wrong PR, because the comparison is per path and a renamed path has two"),
    "shared_path": (
        "a path two or more PRs changed, or one the base changed since a PR forked, "
        "is git's text merge: a change it drops is not found and not named "
        "(docs/steps/S2-MT.md, S8)")}
ATTRIBUTE_FILE = ".gitattributes"
GREEN = "success"
RED = "failure"

# What a command from the composed tree is told about the machine: nothing
# that carries a credential, an SSH agent, a git config or the host's profile.
SAFE_ENV = ("PATH", "SYSTEMROOT", "WINDIR", "COMSPEC", "PATHEXT", "TEMP", "TMP",
            "NUMBER_OF_PROCESSORS", "PROCESSOR_ARCHITECTURE", "PROCESSOR_ARCHITEW6432",
            "OS", "LANG", "PYTHONIOENCODING", "PYTHONUTF8")
DEFAULT_TIMEOUT_S = 300
HOOKS_PATH = Path(tempfile.gettempdir()) / "bvh-train-hooks-empty"

_DEVICE_NAME = re.compile(r"^(con|prn|aux|nul|com[1-9]|lpt[1-9])(\..*)?$", re.IGNORECASE)


class TrainRefused(RuntimeError):
    """The train refuses to land. Never read as an empty batch or a green one."""


class HostUnreadable(RuntimeError):
    """A head, a run or a PR the host could not read (raised by an adapter)."""


class HostGone(HostUnreadable):
    """The host says it is not there (a 404): the entry is left out by name."""


class EntryGone(TrainRefused):
    """A head or run the host says is gone: that PR is left out, the rest land."""


class NoCommonHistory(TrainRefused):
    """A branch that shares no history with the base: that PR is left out."""


class BaseMoved(RuntimeError):
    """The host refused the merge: the integration head is not the composed base."""

    def __init__(self, expected, found):
        self.expected = expected
        self.found = found
        super().__init__(f"base moved: composed on {expected}, found {found}")


@dataclass(frozen=True)
class RunState:
    run_id: str
    sha: str
    status: str
    log: str = ""

    @property
    def green(self):
        return self.status == GREEN


@dataclass(frozen=True)
class PrState:
    number: int
    ref: str
    head_sha: str
    base_ref: str
    state: str = "open"


@dataclass(frozen=True)
class Resolution:
    """A hand resolution of a composition conflict.

    `take` keeps one side of a conflicted path wholesale (`"batch"` or `"pr"`),
    `patch` applies a unified diff after the conflicted merge, and `dropped`
    declares, per path, the reason a change from one of the two parents is
    dropped; every dropped change must be declared or the batch stops (R23,
    5.1: a lost change is named, never lost silently).
    """

    patch: Optional[str] = None
    take: Mapping[str, str] = field(default_factory=dict)
    dropped: Mapping[str, str] = field(default_factory=dict)


@dataclass(frozen=True)
class QueueEntry:
    number: int
    ref: str
    depends_on: Tuple[int, ...] = ()
    ready_at: float = 0.0
    entry_run: Optional[str] = None
    head_sha: Optional[str] = None
    resolution: Optional[Resolution] = None
    invalid: str = ""


@dataclass(frozen=True)
class DerivedRule:
    """One generated file: a python script in the base, its data, its outputs.

    The command has exactly one form, `["python", "<repo path>.py", args...]`;
    the train runs `[sys.executable, "-I", "-B", T/<path>, args...]` with its cwd
    in the data folder. `tools` are the files and folders (a trailing "/") that
    are code, not data: the script's own folder is always one of them.
    """
    path: str
    command: Tuple[str, ...]
    regenerate: bool = True
    outputs: Tuple[str, ...] = ()
    timeout_s: float = DEFAULT_TIMEOUT_S
    inputs: Tuple[str, ...] = ()
    tools: Tuple[str, ...] = ()

    @property
    def script(self):
        return _safe_repo_path(self.command[1])


def _safe_repo_path(path):
    """One normalised, repo-relative plain file path; anything else refuses.

    Rejected: a non-string, NUL, an empty or dotted path, an absolute path or a
    drive, a `.git` segment, a segment ending in a dot or a space, and a
    Windows device name (`NUL`, `con.txt`, `COM1`, ...). A valid non-ASCII name
    is accepted; the result is the form used everywhere after this.
    """
    if not isinstance(path, str):
        raise TrainRefused(f"derived rule: path {path!r} is not a string")
    if "\0" in path:
        raise TrainRefused(f"derived rule: path {path!r} holds NUL")
    text = path.replace("\\", "/")
    if not text or text in (".", ".."):
        raise TrainRefused(f"derived rule: path {path!r} is empty or dotted")
    if text.startswith("/") or os.path.splitdrive(text)[0]:
        raise TrainRefused(f"derived rule: absolute path {path!r}")
    parts = text.split("/")
    for part in parts:
        if part in ("", ".", ".."):
            raise TrainRefused(f"derived rule: path {path!r} has an empty or "
                               f"dotted segment")
        if part.lower() == ".git":
            raise TrainRefused(f"derived rule: path {path!r} is inside .git")
        if part.endswith(".") or part.endswith(" "):
            raise TrainRefused(f"derived rule: path {path!r} has a segment that "
                               f"ends in a dot or a space")
        if _DEVICE_NAME.match(part):
            raise TrainRefused(f"derived rule: path {path!r} names a device")
    return "/".join(parts)


def read_derived(repo, base_sha, path=DERIVED_RULE_PATH):
    """The derived rules at `base_sha`; () only when the file is absent.

    A present declaration that cannot be read, parsed or understood refuses: a
    rule read as "none" would land a stale generated file.
    """
    raw = repo.read(base_sha, path)
    if raw is None:
        return ()
    try:
        doc = json.loads(raw.decode("utf-8-sig"))
    except (UnicodeDecodeError, ValueError) as exc:
        raise TrainRefused(f"{path} at {base_sha[:12]} is not readable JSON: {exc}")
    if not isinstance(doc, dict) or set(doc) != {"derived"}:
        raise TrainRefused(f"{path} at {base_sha[:12]} is not an object with one "
                           f"'derived' key")
    entries = doc["derived"]
    if not isinstance(entries, list):
        raise TrainRefused(f"{path}: 'derived' is not a list")
    rules, seen = [], set()
    for entry in entries:
        if not isinstance(entry, dict):
            raise TrainRefused(f"{path}: a derived entry is not an object")
        unknown = set(entry) - {"path", "command", "regenerate", "outputs",
                                "timeout_s", "inputs", "tools"}
        if unknown:
            raise TrainRefused(f"{path}: unknown derived keys {sorted(unknown)}")
        for key in ("path", "command"):
            if key not in entry:
                raise TrainRefused(f"{path}: a derived entry has no {key!r}")
        rule_path = _safe_repo_path(entry["path"])
        command = entry["command"]
        if (not isinstance(command, list) or not command
                or not all(isinstance(part, str) and part for part in command)):
            raise TrainRefused(f"{path}: {rule_path} has no non-empty command list")
        # one command form: python, then a .py file the base holds, then args
        interpreter = command[0].replace("\\", "/").rsplit("/", 1)[-1].lower()
        if interpreter not in _PYTHON_NAMES:
            raise TrainRefused(
                f"{path}: {rule_path} runs {command[0]!r}: a derived command is "
                f"['python', '<repo path>.py', args...] and nothing else")
        if len(command) < 2:
            raise TrainRefused(f"{path}: {rule_path} names no script")
        try:
            script = _safe_repo_path(command[1])
        except TrainRefused as exc:
            raise TrainRefused(f"{path}: {rule_path} script: {exc}")
        if not script.endswith(".py"):
            raise TrainRefused(f"{path}: {rule_path} script {script!r} is not a "
                               f".py file")
        if not repo.blobs(base_sha, [script]):
            raise TrainRefused(f"{path}: {rule_path} script {script!r} is not in "
                               f"the base tree")
        command = (command[0], script) + tuple(command[2:])
        regenerate = entry.get("regenerate", True)
        if not isinstance(regenerate, bool):
            raise TrainRefused(f"{path}: {rule_path} 'regenerate' is not a boolean")
        outputs = entry.get("outputs") or [rule_path]
        if not isinstance(outputs, list) or not outputs:
            raise TrainRefused(f"{path}: {rule_path} 'outputs' is not a non-empty list")
        outputs = tuple(_safe_repo_path(item) for item in outputs)
        if rule_path not in outputs:
            raise TrainRefused(f"{path}: {rule_path} is not among its own outputs")
        timeout = entry.get("timeout_s", DEFAULT_TIMEOUT_S)
        if (not isinstance(timeout, (int, float)) or isinstance(timeout, bool)
                or timeout <= 0):
            raise TrainRefused(f"{path}: {rule_path} 'timeout_s' is not a positive "
                               f"number")
        inputs = entry.get("inputs") or []
        if not isinstance(inputs, list) or not all(isinstance(item, str) and item
                                                   for item in inputs):
            raise TrainRefused(f"{path}: {rule_path} 'inputs' is not a list of paths")
        inputs = tuple(_safe_repo_path(item[:-1]) + "/" if item.endswith("/")
                       else _safe_repo_path(item) for item in inputs)
        tools = entry.get("tools") or []
        if not isinstance(tools, list) or not all(isinstance(item, str) and item
                                                  for item in tools):
            raise TrainRefused(f"{path}: {rule_path} 'tools' is not a list of paths")
        tools = tuple(_safe_repo_path(item[:-1]) + "/" if item.endswith("/")
                      else _safe_repo_path(item) for item in tools)
        folder = script.rpartition("/")[0]
        tools = tuple(sorted(set(tools) | {folder + "/" if folder else ""}))
        for kind, named in (("input", inputs), ("output", outputs)):
            for one in named:
                hit = [tool for tool in tools if _overlaps(one, tool)]
                if hit:
                    raise TrainRefused(
                        f"{path}: {rule_path} {kind} {one!r} is inside the tools "
                        f"{hit[0]!r}: code is not data")
        if rule_path in seen:
            raise TrainRefused(f"{path}: {rule_path} is declared twice")
        seen.add(rule_path)
        rules.append(DerivedRule(rule_path, command, regenerate, outputs,
                                 float(timeout), inputs, tools))
    return tuple(rules)


def _chunks(paths, limit=6000):
    """`paths` in command-line-sized parts: a Windows command line is 32k.

    Two hundred short names fit one `ls-tree`; two hundred long ones do not
    (WinError 206), so the parts are cut by total length, never by count alone.
    """
    parts, current, size = [], [], 0
    for path in sorted(dict.fromkeys(paths)):
        step = len(path) + 3
        if current and (size + step > limit or len(current) >= 200):
            parts.append(current)
            current, size = [], 0
        current.append(path)
        size += step
    if current:
        parts.append(current)
    return parts


def _extended(path):
    """The extended-length absolute path on Windows, for a path over MAX_PATH."""
    text = os.path.abspath(str(path))
    if os.name != "nt":
        return str(path)
    prefix = chr(92) + chr(92) + "?" + chr(92)
    return text if text.startswith(prefix) else prefix + text


def _hash_dir(root):
    """{relative path: sha256 of the plain bytes} for every file under `root`."""
    prefix = _extended(root).replace(chr(92), "/").rstrip("/") + "/"
    digests = {}
    for current, dirs, files in os.walk(_extended(root)):
        dirs.sort()
        for name in sorted(files):
            full = Path(current) / name
            text = full.as_posix()
            if not text.startswith(prefix):
                raise TrainRefused(f"the data folder holds a path outside it: {text}")
            rel = text[len(prefix):]
            try:
                with open(_extended(full), "rb") as handle:
                    digests[rel] = hashlib.sha256(handle.read()).hexdigest()
            except OSError as exc:
                raise TrainRefused(f"the data folder holds an unreadable {rel}: {exc}")
    return digests


_PYTHON_NAMES = ("python", "python3", "python.exe", "python3.exe",
                 "pythonw", "pythonw.exe")


def _overlaps(path, tool):
    """True when `path` is `tool` or below it (`tool` may be a folder)."""
    if not tool:
        return True
    if tool.endswith("/"):
        return path == tool[:-1] or path.startswith(tool)
    return path == tool


def _hooks_dir(path=None):
    """A fresh empty hooks folder; `path` when a train owns one."""
    folder = Path(path) if path is not None else HOOKS_PATH
    folder.mkdir(parents=True, exist_ok=True)
    return str(folder)


def _git(args, cwd=None, git_dir=None, timeout=DEFAULT_TIMEOUT_S, extra_env=None,
         hooks=None):
    command = ["git"]
    if git_dir:
        command += ["--git-dir", str(git_dir)]
    command += ["-c", "core.autocrlf=false", "-c", "commit.gpgsign=false",
                "-c", "diff.renameLimit=2000",
                "-c", "advice.detachedHead=false",
                "-c", "core.longpaths=true",
                "-c", f"core.hooksPath={_hooks_dir(hooks)}",
                "-c", "user.name=bvh-train", "-c", "user.email=train@example.invalid"]
    command += list(args)
    env = dict(os.environ)
    env["GIT_TERMINAL_PROMPT"] = "0"
    env.update(extra_env or {})
    proc = subprocess.Popen(command, cwd=str(cwd) if cwd else None,
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env)
    try:
        out, err = proc.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        _kill_tree(proc.pid)
        try:
            out, err = proc.communicate(timeout=30)
        except subprocess.TimeoutExpired:
            proc.kill()
            out, err = b"", b""
        raise TrainRefused(f"git {' '.join(str(a) for a in args)[:80]} timed out")
    return subprocess.CompletedProcess(command, proc.returncode,
                                       out.decode("utf-8", "surrogateescape"),
                                       err.decode("utf-8", "surrogateescape"))


@dataclass(frozen=True)
class MergeOutcome:
    ok: bool
    conflict: bool
    paths: Tuple[str, ...] = ()
    note: str = ""


def _refs_of(repository):
    """Every ref of a repository, read from its files: no process.

    A repository's refs are its `packed-refs` file plus one file per loose ref;
    that is exactly what `show-ref` reads, so a state check costs nothing.
    """
    root = Path(repository)
    if root.name != ".git" and (root / ".git").is_dir():
        root = root / ".git"
    refs = {}
    packed = root / "packed-refs"
    try:
        for line in packed.read_text(encoding="utf-8", errors="replace").splitlines():
            if not line or line.startswith(("#", "^")):
                continue
            sha, _, name = line.partition(" ")
            if sha and name:
                refs[name] = sha
    except OSError:
        pass
    loose = root / "refs"
    if loose.is_dir():
        for path in sorted(loose.rglob("*")):
            if path.is_file() and not path.name.endswith(".lock"):
                try:
                    refs[path.relative_to(root).as_posix()] = (
                        path.read_text(encoding="utf-8", errors="replace").strip())
                except OSError:
                    continue
    head = root / "HEAD"
    try:
        refs["HEAD"] = head.read_text(encoding="utf-8", errors="replace").strip()
    except OSError:
        refs["HEAD"] = ""
    return refs


def _pid_created(pid):
    """A Windows process's creation time; None when it cannot be read."""
    if os.name != "nt" or not isinstance(pid, int) or pid <= 0:
        return None
    import ctypes
    from ctypes import wintypes

    kernel32 = ctypes.windll.kernel32
    handle = kernel32.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
    if not handle:
        return None
    created, exited, kernel, user = (wintypes.FILETIME(), wintypes.FILETIME(),
                                     wintypes.FILETIME(), wintypes.FILETIME())
    try:
        if not kernel32.GetProcessTimes(handle, ctypes.byref(created),
                                        ctypes.byref(exited), ctypes.byref(kernel),
                                        ctypes.byref(user)):
            return None
        return (created.dwHighDateTime << 32) | created.dwLowDateTime
    finally:
        kernel32.CloseHandle(handle)


def _running(pid):
    """True, False or None when a pid cannot be observed, by lease_store's rule.

    `core/lease_store.py` owns this decision (STO-2): "invalid parameter" (the
    process is gone, error 87 on Windows) is dead, access denied is unreadable
    and therefore alive, and a failed wait is unreadable too.
    """
    try:
        sys.path.insert(0, str(Path(__file__).resolve().parent))
        import lease_store
        return lease_store._running(pid)
    except Exception:
        pass
    if os.name == "nt":
        return None
    try:
        os.kill(pid, 0)
    except PermissionError:
        return True
    except OSError:
        return False
    return True


def _pid_alive(pid, created=None):
    """True while the process lives; a process this login cannot open is alive.

    A number alone is not identity: ids are reused, so a holder that recorded
    the process's creation time is only alive while that time still matches.
    """
    if not isinstance(pid, int) or pid <= 0:
        return True
    running = _running(pid)
    if running is False:
        return False
    if running is None:
        return True
    if created:
        return _pid_created(pid) == created
    return True


def _kill_tree(pid):
    """Kill a process and its children; an expired timeout never leaves one."""
    try:
        if os.name == "nt":
            subprocess.run(["taskkill", "/F", "/T", "/PID", str(pid)],
                           capture_output=True, timeout=30)
        else:
            os.killpg(pid, 9)
    except (OSError, subprocess.SubprocessError):
        pass


def untrusted_env(home, temp=None):
    """The allowlisted environment for code from the composed tree.

    Nothing that carries a credential, an SSH agent or a git config is passed
    on, and no `GIT_*` variable survives: the sandbox is no repository, so the
    environment cannot point the command at the train's clone. `TEMP` lies
    beside the sandbox, never inside it, and no bytecode is written back.
    """
    env = {}
    for key, value in os.environ.items():
        upper = key.upper()
        if upper in SAFE_ENV and not upper.startswith("GIT_"):
            env[key] = value
    home = Path(home)
    (home / "tmp").mkdir(parents=True, exist_ok=True)
    env["HOME"] = str(home)
    env["USERPROFILE"] = str(home)
    scratch = Path(temp) if temp is not None else home / "tmp"
    scratch.mkdir(parents=True, exist_ok=True)
    env["TMP"] = env["TEMP"] = str(scratch)
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    return env


def run_untrusted(command, cwd, home, timeout_s=DEFAULT_TIMEOUT_S, temp=None):
    """Run a command from the composed tree in an allowlisted environment.

    Returns (code, output, reason): `code` is None when it could not start (a
    missing executable is a refusal that names it) or timed out, and the
    process tree is killed on expiry.
    """
    env = untrusted_env(home, temp)
    try:
        proc = subprocess.Popen(list(command), cwd=str(cwd), env=env,
                                stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                text=True, encoding="utf-8", errors="replace",
                                start_new_session=True)
    except OSError as exc:
        return None, "", f"cannot start {command[0]!r}: {exc}"
    try:
        out, _ = proc.communicate(timeout=timeout_s)
    except subprocess.TimeoutExpired:
        _kill_tree(proc.pid)
        try:
            out, _ = proc.communicate(timeout=30)
        except subprocess.TimeoutExpired:
            proc.kill()
            out = ""
        return None, out or "", f"timed out after {timeout_s}s"
    return proc.returncode, out or "", ""


class LandingGate:
    """One place where a remote write or a run is allowed or refused.

    A dry run refuses both on every path (bisect probes included). A landing
    run must hold the remote-write lease, and every remote write re-checks it.
    """

    def __init__(self, land, lease=None):
        self.land = bool(land)
        self.lease = lease
        self.owner = None

    def acquire(self):
        if not self.land:
            return
        if self.lease is None:
            raise TrainRefused("no remote-write holder: the train does not land "
                               "without one")
        owner = f"train:{os.getpid()}:{uuid.uuid4().hex[:8]}"
        if not self.lease.acquire(owner):
            raise TrainRefused("the remote-write holder is busy")
        self.owner = owner

    def release(self):
        if self.owner is not None:
            try:
                self.lease.release(self.owner)
            finally:
                self.owner = None

    def holds(self):
        return (self.owner is not None and self.lease is not None
                and self.lease.holds(self.owner))

    def remote_write(self, kind):
        if not self.land:
            raise TrainRefused(f"dry run: no remote write ({kind})")
        if not self.holds():
            raise TrainRefused(f"no remote-write holder for {kind}")

    def run(self, label):
        if not self.land:
            raise TrainRefused(f"dry run: no run ({label})")
        if not self.holds():
            raise TrainRefused(f"no remote-write holder for the run {label}")


class _CatFile:
    """One long-lived `git cat-file --batch` per clone: no process per question.

    The protocol language is object ids and nothing else. A path put on that
    line is an injection -- `<id>:a\n<id>:b` asks two questions and every later
    answer is shifted by one -- so `ask` accepts a full id (40 or 64 hex
    digits, optionally `^{commit}` or `^{tree}`) and refuses anything else
    before writing. Answers are checked (the id asked is the id answered, the
    length is read whole, the closing byte is a line feed), a dead process is
    started again, and one that does not answer within its deadline is killed
    and refused by name. A broken answer kills the process rather than leaving
    it running and holding the folder.
    """

    ID = re.compile(r"^[0-9a-fA-F]{40}$|^[0-9a-fA-F]{64}$")
    SPEC = re.compile(r"^[0-9a-fA-F]{40}$|^[0-9a-fA-F]{64}$"
                      r"|^[0-9a-fA-F]{40}\^\{commit\}$|^[0-9a-fA-F]{40}\^\{tree\}$"
                      r"|^[0-9a-fA-F]{64}\^\{commit\}$|^[0-9a-fA-F]{64}\^\{tree\}$")

    def __init__(self, cwd, timeout_s=DEFAULT_TIMEOUT_S, argv=None):
        self.cwd = str(cwd)
        self.timeout_s = timeout_s
        self.argv = list(argv or ["git", "cat-file", "--batch"])
        self.proc = None
        self.answers = None
        self.reader = None

    def _start(self):
        self.proc = subprocess.Popen(self.argv, cwd=self.cwd,
                                     stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                     stderr=subprocess.DEVNULL)
        answers = queue.Queue()
        self.answers = answers

        def pump(stream, sink):
            while True:
                header = stream.readline()
                if not header:
                    sink.put(("closed", b"", b"", 0, b""))
                    return
                if header.rstrip().endswith(b" missing"):
                    sink.put(("missing", b"", b"", 0, b""))
                    continue
                fields = header.split()
                if len(fields) != 3:
                    sink.put(("broken", header, b"", 0, b""))
                    return
                try:
                    size = int(fields[2])
                except ValueError:
                    sink.put(("broken", header, b"", 0, b""))
                    return
                body = stream.read(size)
                tail = stream.read(1)
                sink.put((fields[0].decode("ascii", "replace"),
                          fields[1].decode("ascii", "replace"), body, size, tail))

        thread = threading.Thread(target=pump, args=(self.proc.stdout, answers),
                                  daemon=True)
        thread.start()
        self.reader = thread

    def _kill(self):
        """Kill the process, never only forget it: it holds the clone's folder."""
        proc, self.proc, self.answers = self.proc, None, None
        thread, self.reader = self.reader, None
        if proc is None:
            return
        _kill_tree(proc.pid)
        try:
            proc.stdin.close()
        except OSError:
            pass
        try:
            proc.wait(timeout=10)
        except (OSError, subprocess.TimeoutExpired):
            pass
        if thread is not None:
            thread.join(timeout=10)
        try:
            proc.stdout.close()
        except OSError:
            pass

    def ask(self, spec):
        """(sha, type, bytes) for a full object id, or None when it is missing."""
        if not isinstance(spec, str) or not self.SPEC.fullmatch(spec):
            raise TrainRefused(f"cat-file takes an object id, not {str(spec)[:60]!r}")
        if self.proc is not None and self.proc.poll() is not None:
            self._kill()
        if self.proc is None:
            self._start()
        try:
            self.proc.stdin.write(spec.encode("ascii") + b"\n")
            self.proc.stdin.flush()
        except OSError as exc:
            self._kill()
            raise TrainRefused(f"the clone cannot be read: {exc}")
        try:
            answer = self.answers.get(timeout=self.timeout_s)
        except queue.Empty:
            self._kill()
            raise TrainRefused(f"cat-file did not answer {spec[:12]} within "
                               f"{self.timeout_s}s: the process was killed")
        if answer[0] == "missing":
            return None
        if answer[0] in ("broken", "closed"):
            self._kill()
            raise TrainRefused(f"cat-file answered nothing usable to {spec[:12]}")
        sha, kind, body, size, tail = answer
        if len(body) != size or tail != b"\n":
            self._kill()
            raise TrainRefused(f"cat-file's answer to {spec[:12]} is truncated")
        if self.ID.fullmatch(spec) and sha.lower() != spec.lower():
            self._kill()
            raise TrainRefused(f"cat-file answered {sha[:12]} to {spec[:12]}")
        if not self.ID.fullmatch(sha):
            self._kill()
            raise TrainRefused(f"cat-file answered a non-id {sha[:12]!r}")
        return sha, kind, body

    def close(self):
        proc, self.proc, self.answers = self.proc, None, None
        thread, self.reader = self.reader, None
        if proc is None:
            return
        try:
            proc.stdin.close()
        except OSError:
            pass
        try:
            proc.wait(timeout=10)
        except (OSError, subprocess.TimeoutExpired):
            _kill_tree(proc.pid)
            try:
                proc.wait(timeout=10)
            except (OSError, subprocess.TimeoutExpired):
                pass
        # the pump ends when the pipe closes: join it before closing the pipe,
        # or the two threads race on the same buffered reader
        if thread is not None:
            thread.join(timeout=10)
        try:
            proc.stdout.close()
        except OSError:
            pass


class ScratchRepo:
    """The train's own clone: composition, the derived commands and the push."""

    def __init__(self, remote, path):
        self.remote = str(remote)
        self.path = Path(path)
        self._index_cache = {}
        self._tree_cache = {}
        self._base_cache = {}
        self._bases_cache = {}
        self._known = set()
        self._cats = None
        self._dirty = True  # a new process cleans its clone before it works
        # one fresh empty folder for this train's git calls (S1)
        self.hooks = Path(tempfile.mkdtemp(prefix="bvh-train-hooks-"))
        if not (self.path / ".git").exists():
            self.path.parent.mkdir(parents=True, exist_ok=True)
            out = self._git(["clone", "--quiet", "--local", self.remote, str(self.path)])
            if out.returncode != 0:
                raise TrainRefused(f"scratch clone of {self.remote} failed: "
                                   f"{out.stderr.strip()[:400]}")

    def _git(self, args, **kwargs):
        kwargs.setdefault("hooks", self.hooks)
        return _git(args, **kwargs)

    # -- reading -------------------------------------------------------

    def fetch(self):
        out = self._git(["fetch", "--quiet", "--prune", "origin"], cwd=self.path)
        if out.returncode != 0:
            raise TrainRefused(f"fetch failed: {out.stderr.strip()[:400]}")

    def has_object(self, sha):
        resolved = self.resolve(sha)
        if resolved is not None and resolved in self._known:
            return True
        return resolved is not None and bool(
            self._cat().ask(f"{resolved}^{{commit}}"))

    def resolve(self, spec):
        """A full object id for `spec`: an id passes through, a name is resolved.

        Nothing but an id may be cached or put on the cat-file line, so a
        branch name or `HEAD` is resolved by `rev-parse` every time: a moved
        HEAD must never answer from the old tree.
        """
        if isinstance(spec, str) and _CatFile.ID.fullmatch(spec):
            return spec
        if not isinstance(spec, str) or not spec:
            return None
        out = self._git(["rev-parse", "--verify", str(spec)], cwd=self.path)
        sha = out.stdout.strip()
        if out.returncode != 0 or not _CatFile.ID.fullmatch(sha):
            return None
        return sha

    def _cat(self):
        if self._cats is None:
            self._cats = _CatFile(self.path)
        return self._cats

    def close(self):
        if self._cats is not None:
            self._cats.close()
            self._cats = None

    def __del__(self):
        try:
            if sys.is_finalizing():
                # At interpreter shutdown the pump thread and the buffered pipe
                # are being torn down: closing the pipe aborts the process
                # (_enter_buffered_busy), and spawning taskkill hangs it (seen
                # as a suite that never ends). Touch nothing; the run closes
                # its clone in `finally`, and a leftover is the OS's to reap.
                return
            self.close()
        except Exception:
            pass

    def _present(self, shas):
        """Every one of `shas` present as a commit: one question each, no process."""
        cat = self._cat()
        return all(cat.ask(f"{sha}^{{commit}}") is not None for sha in shas)

    def ensure(self, sha):
        self.ensure_many([sha])

    def ensure_many(self, shas):
        """One batch for every head a composition needs, not one process per head."""
        wanted = []
        for sha in dict.fromkeys(shas):
            if not sha:
                continue
            wanted.append(sha if _CatFile.ID.fullmatch(str(sha)) else str(sha))
        pending = [sha for sha in wanted if sha not in self._known]
        if not pending:
            return
        present = [self.resolve(sha) for sha in pending]
        if any(one is None for one in present):
            self.fetch()
            present = [self.resolve(sha) for sha in pending]
            if any(one is None for one in present):
                raise TrainRefused(f"head {pending[0][:12]} is not on the host")
        if not self._present(present):
            self.fetch()
            if not self._present(present):
                raise TrainRefused(f"head {pending[0][:12]} is not on the host")
        self._known.update(present)

    def head(self):
        """HEAD without a process when it is detached; `rev-parse` otherwise."""
        try:
            text = (self.path / ".git" / "HEAD").read_text(encoding="utf-8").strip()
        except OSError:
            text = ""
        if text and not text.startswith("ref:"):
            return text
        return self._git(["rev-parse", "HEAD"], cwd=self.path).stdout.strip()

    def tree(self, rev="HEAD"):
        """The tree id of `rev`: a name is resolved first, an id asked directly.

        A commit's tree id cannot change, so it is kept by id.
        """
        resolved = self.resolve(rev)
        if resolved is not None and resolved in self._tree_cache:
            return self._tree_cache[resolved]
        found = (self._cat().ask(f"{resolved}^{{tree}}")
                 if resolved is not None else None)
        if found is None:
            raise TrainRefused(f"tree of {str(rev)[:12]} cannot be read")
        self._tree_cache[resolved] = found[0]
        return found[0]

    def merge_base(self, left, right):
        """The merge base of two commits, kept by pair: it cannot change.

        `git merge-base` exits 1 when the two share no history; that is a fact
        about the branch (left out by name), not a read failure.
        """
        key = (str(left), str(right))
        if key in self._base_cache:
            return self._base_cache[key]
        out = self._git(["merge-base", left, right], cwd=self.path)
        if out.returncode != 0:
            if out.returncode == 1:
                raise NoCommonHistory(f"no common history between "
                                      f"{str(left)[:12]} and {str(right)[:12]}")
            raise TrainRefused(f"no merge base for {left[:12]} and {right[:12]}")
        value = out.stdout.strip()
        self._base_cache[key] = value
        self._base_cache[(str(right), str(left))] = value
        return value

    def merge_bases(self, left, right):
        """Every merge base of two commits, kept by pair: they cannot change.

        A PR that merged the base into itself shares more than one merge base
        with it; `git merge-base --all` is what says so.
        """
        key = (str(left), str(right))
        if key in self._bases_cache:
            return self._bases_cache[key]
        out = self._git(["merge-base", "--all", left, right], cwd=self.path)
        if out.returncode != 0:
            if out.returncode == 1:
                raise NoCommonHistory(f"no common history between "
                                      f"{str(left)[:12]} and {str(right)[:12]}")
            raise TrainRefused(f"no merge base for {str(left)[:12]} and "
                               f"{str(right)[:12]}")
        value = tuple(sorted(out.stdout.split()))
        self._bases_cache[key] = value
        self._bases_cache[(str(right), str(left))] = value
        return value

    def own_changes(self, base_sha, head):
        """[(status, path)] of what this PR brought, against every merge base.

        `git diff base...head` picks one merge base, so for a stacked PR that
        merged the base into itself the other base's files (a regenerated
        `counts.txt`, a script folder, `.gitattributes`) look like the PR's own
        change. A path is the PR's own only when it differs from every merge
        base; the status is the one against the first.
        """
        bases = self.merge_bases(base_sha, head)
        if not bases:
            raise TrainRefused(f"no merge base for {str(base_sha)[:12]} and "
                               f"{str(head)[:12]}")
        own = self.diff_paths(bases[0], head)
        for other in bases[1:]:
            seen = {path for _status, path in self.diff_paths(other, head)}
            own = [(status, path) for status, path in own if path in seen]
        return own

    def is_ancestor(self, maybe_ancestor, rev):
        """True, False, or None when the question cannot be answered.

        `maybe_ancestor` is on `rev`'s history exactly when their merge base is
        `maybe_ancestor` itself, so an ancestry question and a fork share one
        process (and one cache). A commit that is nowhere in the clone after a
        fetch is None, not an exception: the caller names what it was asking
        about and goes on.
        """
        right = self.resolve(maybe_ancestor)
        left = self.resolve(rev)
        if right is None or left is None:
            for sha in (maybe_ancestor, rev):
                if not self.has_object(sha):
                    self.fetch()
            right, left = self.resolve(maybe_ancestor), self.resolve(rev)
            if right is None or left is None:
                return None
        try:
            fork = self.merge_base(left, right)
        except TrainRefused:
            return None
        return fork == right

    def read(self, rev, path):
        """The bytes of `path` at `rev`, or None only when the path is absent.

        The path never enters the cat-file protocol: the blob id comes from the
        tree index and only that id is asked for, so a path holding a line
        break or a space is just a different key.
        """
        index = self.tree_index(rev)
        found = index.get(path)
        if found is None:
            return None
        answer = self._cat().ask(found[1])
        if answer is None:
            raise TrainRefused(f"{path} at {str(rev)[:12]} is a blob the clone "
                               f"cannot read")
        _sha, kind, body = answer
        if kind != "blob":
            raise TrainRefused(f"{path} at {str(rev)[:12]} is not a blob")
        return body

    def diff_tree_raw(self, left, right):
        """{path: (old_mode, new_mode, old_blob, new_blob)} for `left..right`."""
        out = self._git(["diff-tree", "-r", "-z", "--no-renames", "--no-commit-id",
                         left, right], cwd=self.path)
        if out.returncode != 0:
            raise TrainRefused(f"diff-tree {left[:12]}..{right[:12]} cannot be read")
        changes = {}
        tokens = out.stdout.split("\0")
        index = 0
        while index + 1 < len(tokens):
            meta, path = tokens[index], tokens[index + 1]
            index += 2
            parts = meta.lstrip(":").split()
            if len(parts) >= 5 and path:
                changes[path] = (parts[0], parts[1], parts[2], parts[3])
        return changes

    def hash_object(self, rel, file_path):
        """The blob id git would store for `file_path` under the path `rel`."""
        out = self._git(["hash-object", f"--path={rel}", str(file_path)],
                        cwd=self.path)
        if out.returncode != 0 or not out.stdout.strip():
            raise TrainRefused(f"the regeneration of {rel} cannot be hashed: "
                               f"{out.stderr.strip()[:200]}")
        return out.stdout.strip()

    def blobs(self, rev, paths):
        """{path: (mode, blob)} for the paths present at `rev`; absent ones left out.

        Mode and blob together, because a change of mode alone is a change
        (B4). The tree is read once and cached by its id, so asking for a few
        paths costs nothing more than asking for one. A tree that cannot be
        read refuses: an empty answer would read as "every path is absent
        there", which is also what a tree that lost them looks like.
        """
        paths = [p for p in dict.fromkeys(paths) if p]
        if not paths:
            return {}
        index = self.tree_index(rev)
        return {path: index[path] for path in paths if path in index}

    def tree_index(self, rev):
        """{path: (mode, blob sha)} over the whole tree at `rev`, cached by id.

        Only a full id is a cache key: `HEAD` or a branch name is resolved
        first, so a moved HEAD can never answer from the old tree.
        """
        resolved = self.resolve(rev)
        if resolved is None:
            raise TrainRefused(f"the tree at {str(rev)[:12]} cannot be read")
        if resolved in self._index_cache:
            return self._index_cache[resolved]
        self.ensure(resolved)
        out = self._git(["ls-tree", "-r", "-z", "--full-name", resolved],
                        cwd=self.path)
        if out.returncode != 0:
            raise TrainRefused(f"the tree at {str(rev)[:12]} cannot be read")
        index = {}
        for record in out.stdout.split("\0"):
            if not record:
                continue
            meta, _, path = record.partition("\t")
            parts = meta.split()
            if len(parts) == 3:
                index[path] = (parts[0], parts[2])
        self._index_cache[resolved] = index
        return index

    def diff_paths(self, left, right, three_dot=False):
        """[(status, path)] with `-z`; `three_dot` lets git find the merge base."""
        spec = f"{left}...{right}" if three_dot else f"{left}..{right}"
        out = self._git(["diff", "--no-renames", "--name-status", "-z", spec],
                        cwd=self.path)
        if out.returncode != 0:
            raise TrainRefused(f"diff {spec[:60]} cannot be read")
        tokens = out.stdout.split(chr(0))
        pairs, index = [], 0
        while index + 1 < len(tokens):
            status, path = tokens[index], tokens[index + 1]
            index += 2
            if status and path:
                pairs.append((status.strip(), path))
        return pairs

    # -- writing -------------------------------------------------------

    def reset(self, sha, clean=False):
        """Put the clone on `sha` with a clean index and work tree, every time.

        "HEAD is already `sha`" says nothing: a failed merge leaves HEAD where
        it was and the conflicted index, the `MERGE_HEAD` and the files a
        killed process left behind stay in the clone. The checkout and the
        clean happen on every reset; the clone is the train's own.
        """
        self.ensure(sha)
        self._clear_merge_state()
        out = self._git(["checkout", "--quiet", "--force", "--detach", sha], cwd=self.path)
        if out.returncode != 0:
            raise TrainRefused(f"scratch checkout of {sha[:12]} failed: "
                               f"{out.stderr.strip()[:400]}")
        if clean or self._dirty:
            out = self._git(["clean", "--quiet", "-ffdx"], cwd=self.path)
            if out.returncode != 0:
                raise TrainRefused(f"scratch clean failed: {out.stderr.strip()[:400]}")
            self._dirty = False

    def _clear_merge_state(self):
        """Forget a merge, cherry-pick or revert a killed process left behind.

        The work tree may hold anything a merge left: the dirty flag makes the
        clean in `reset` unconditional, so it can only add work, never skip it.
        """
        git_dir = self.path / ".git"
        self._dirty = True
        for name in ("MERGE_HEAD", "MERGE_MSG", "MERGE_MODE", "CHERRY_PICK_HEAD",
                     "REVERT_HEAD", "AUTO_MERGE"):
            try:
                (git_dir / name).unlink()
            except OSError:
                pass

    def merge(self, sha, message):
        self.ensure(sha)
        out = self._git(["merge", "--no-ff", "--no-edit", "-m", message, sha], cwd=self.path)
        if out.returncode == 0:
            return MergeOutcome(True, False)
        return MergeOutcome(False, bool(self.conflict_paths()), self.conflict_paths(),
                            (out.stdout + out.stderr).strip()[-400:])

    def conflict_paths(self):
        out = self._git(["diff", "--name-only", "-z", "--diff-filter=U"], cwd=self.path)
        return tuple(sorted(p for p in out.stdout.split("\0") if p))

    def take_side(self, path, side):
        if side not in ("batch", "pr"):
            raise TrainRefused(f"resolution: take {side!r} is not batch or pr")
        flag = "--ours" if side == "batch" else "--theirs"
        out = self._git(["checkout", flag, "--", path], cwd=self.path)
        if out.returncode != 0:
            raise TrainRefused(f"resolution: cannot take {side} of {path}: "
                               f"{out.stderr.strip()[:300]}")
        add = self._git(["add", "--", path], cwd=self.path)
        if add.returncode != 0:
            raise TrainRefused(f"resolution: cannot stage {path}")

    def apply_patch(self, patch_path):
        """Apply a patch to the conflicted work tree; say what it touched.

        Returns (applied, note, the paths the patch names). The paths are the
        caller's to check for conflict markers: no state is kept between one
        merge and the next.
        """
        # the path is unmerged: `git apply --index` refuses it, so the patch is
        # applied to the working tree and staged afterwards, like a hand edit
        try:
            text = Path(patch_path).read_text(encoding="utf-8", errors="replace")
        except OSError as exc:
            return False, f"the patch cannot be read: {exc}", []
        touched = []
        for line in text.splitlines():
            if line.startswith("diff --git "):
                for name in line[len("diff --git "):].split(" ")[-1:]:
                    if name[:2] in ("a/", "b/"):
                        name = name[2:]
                    if name and name not in touched:
                        touched.append(name)
                continue
            for marker in ("--- ", "+++ "):
                if not line.startswith(marker):
                    continue
                name = line[len(marker):].split("\t", 1)[0].strip()
                if name[:2] in ("a/", "b/"):
                    name = name[2:]
                if name and name != "/dev/null" and name not in touched:
                    touched.append(name)
        for extra in (["--index"], [], ["--3way"]):
            check = self._git(["apply", "--check"] + extra + [str(patch_path)], cwd=self.path)
            if check.returncode != 0:
                continue
            out = self._git(["apply"] + extra + [str(patch_path)], cwd=self.path)
            if out.returncode != 0:
                return False, (out.stderr or "").strip()[:400], touched
            if "--index" not in extra:
                # the worktree half of the resolution: stage what it touched
                if not touched:
                    return False, "the patch names no path to stage", []
                add = self._git(["add", "--"] + touched, cwd=self.path)
                if add.returncode != 0:
                    return False, (add.stderr or "").strip()[:400], touched
            return True, "", touched
        return False, (check.stderr or "").strip()[:400], touched

    def conflict_marker_paths(self, paths):
        """The paths of `paths` that still hold the complete set of conflict markers (S6).

        A line `=======` alone is a markdown underline, not a conflict; only a
        file holding `<<<<<<< `, `=======` and `>>>>>>> ` together is marked.
        """
        marked = []
        for rel in paths:
            path = self.path / rel
            try:
                lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
            except OSError:
                continue
            opened = any(line.startswith("<<<<<<< ") for line in lines)
            closed = any(line.startswith(">>>>>>> ") for line in lines)
            middle = any(line.rstrip() == "=======" for line in lines)
            if opened and middle and closed:
                marked.append(rel)
        return marked

    def commit_all(self, message, add=True):
        if add:
            out = self._git(["add", "-A", "."], cwd=self.path)
            if out.returncode != 0:
                raise TrainRefused(f"git add failed: {out.stderr.strip()[:400]}")
        flags = ["commit", "--quiet", "--no-verify"]
        if not add:
            flags.append("-a")
        out = self._git(flags + ["-m", message], cwd=self.path)
        if out.returncode != 0:
            if "nothing to commit" in (out.stdout + out.stderr):
                # the repository stores what is already there: its own filters
                # turned the bytes back into the committed blob, so no commit
                self._dirty = False
                return self.head()
            raise TrainRefused(
                f"commit failed: {(out.stderr or out.stdout).strip()[:400]}")
        self._dirty = False
        return self.head()

    def commit_resolution(self, message):
        conflicts = self.conflict_paths()
        if conflicts:
            return False, list(conflicts)
        return True, self.commit_all(message)

    def status_paths(self):
        out = self._git(["status", "--porcelain", "-z", "-uall", "--no-renames"],
                   cwd=self.path)
        if out.returncode != 0:
            raise TrainRefused(f"git status failed: {out.stderr.strip()[:300]}")
        paths, index, tokens = [], 0, out.stdout.split("\0")
        while index < len(tokens):
            entry = tokens[index]
            index += 1
            if len(entry) >= 4:
                paths.append(entry[3:])
        return sorted(set(paths))

    def export(self, rev, dest, paths=None):
        """Write `rev`'s files into `dest` as their stored bytes.

        A raw read of the tree's blobs: no checkout, no index, no attributes,
        no filters, so what lands on disk is exactly what git stores, and the
        composed tree's `.gitattributes` cannot change the bytes the sandbox
        sees. `paths` limits it to those paths (a declared input set); a link
        (`120000`) among them is refused, because a link is code that points
        somewhere else, and a link in a whole-tree export is skipped; a
        gitlink (`160000`) is skipped either way, since a submodule's content
        is not in this repository.
        """
        dest = Path(dest)
        dest.mkdir(parents=True, exist_ok=True)
        if paths is not None:
            paths = sorted(dict.fromkeys(paths))
            if not paths:
                return dest
        listing = []
        chunks = [None] if paths is None else _chunks(paths)
        for chunk in chunks:
            args = ["ls-tree", "-r", "-z", "--full-name", rev]
            if chunk is not None:
                args += ["--"] + chunk
            out = self._git(args, cwd=self.path)
            if out.returncode != 0:
                raise TrainRefused(f"the tree at {str(rev)[:12]} cannot be read: "
                                   f"{out.stderr.strip()[:200]}")
            for record in out.stdout.split("\0"):
                if not record:
                    continue
                meta, _, rel = record.partition("\t")
                fields = meta.split()
                if len(fields) != 3:
                    continue
                mode, blob = fields[0], fields[2]
                if mode == "120000":
                    if paths is not None:
                        raise TrainRefused(f"a declared input is a link, not a "
                                           f"regular file: {rel}")
                    continue
                if mode == "160000":
                    continue
                listing.append((blob, rel))
        wanted = sorted({blob for blob, _rel in listing})
        if not wanted:
            return dest
        env = dict(os.environ, GIT_TERMINAL_PROMPT="0")
        payload = "".join(sha + chr(10) for sha in wanted).encode()
        proc = subprocess.run(["git", "cat-file", "--batch"], cwd=str(self.path),
                              input=payload, capture_output=True, env=env)
        if proc.returncode != 0:
            raise TrainRefused(f"the tree at {str(rev)[:12]} cannot be read: "
                               f"{proc.stderr.decode('utf-8', 'replace')[:200]}")
        bodies, rest = {}, proc.stdout
        for _blob in wanted:
            header, _, rest = rest.partition(b"\n")
            fields = header.decode("utf-8", "surrogateescape").split()
            if len(fields) != 3:
                raise TrainRefused(f"the tree at {str(rev)[:12]} cannot be read")
            size = int(fields[2])
            bodies[fields[0]] = rest[:size]
            rest = rest[size + 1:]
        for blob, rel in listing:
            target = dest / rel
            written = _extended(target)
            os.makedirs(_extended(target.parent), exist_ok=True)
            with open(written, "wb") as handle:
                handle.write(bodies[blob])
        return dest

    def write_bytes(self, rel, data):
        target = self.path / rel
        if target.is_symlink() or target.exists():
            target.unlink()
        os.makedirs(_extended(target.parent), exist_ok=True)
        with open(_extended(target), "wb") as handle:
            handle.write(data)
        self._dirty = True

    def remove_path(self, rel):
        target = self.path / rel
        if target.is_symlink() or target.is_file():
            target.unlink()
        self._dirty = True

    def push(self, ref, sha, message):
        self.ensure(sha)
        out = self._git(["push", "--quiet", "--force", "origin", f"{sha}:refs/heads/{ref}"],
                   cwd=self.path)
        if out.returncode != 0:
            raise TrainRefused(f"push of {sha[:12]} to {ref} failed: "
                               f"{out.stderr.strip()[:400]}")


def dropped_changes(repo, batch_side, pr_side, result):
    """Changes one parent made that the resolved result does not carry."""
    base_sha = repo.merge_base(batch_side, pr_side)
    sides = (("batch", batch_side), ("pr", pr_side))
    changes = {}
    paths = set()
    for name, side in sides:
        changes[name] = {path for _status, path in repo.diff_paths(base_sha, side, three_dot=True)}
        paths |= changes[name]
    if not paths:
        return []
    side_index = {name: repo.blobs(side, paths) for name, side in sides}
    result_index = repo.blobs(result, paths)
    dropped = []
    for path in sorted(paths):
        final = result_index.get(path)
        for name, _side in sides:
            if path not in changes[name]:
                continue
            if side_index[name].get(path) != final:
                dropped.append({"path": path, "side": name, "status": "M"})
    return dropped


class LocalGitHost:
    """A bare repository on this machine, standing in for the code host.

    The adapter the tests and the CLI use. Not the GitHub host: that one is
    S5's, behind the same reads and the same three writes. Its merge is a
    compare-and-swap: `update-ref <ref> <new> <old>` refuses a moved base.
    """

    def __init__(self, remote, refs=None, runs_dir=None, base_ref=None):
        self.remote = str(remote)
        self.refs = dict(refs or {})
        self.runs_dir = Path(runs_dir) if runs_dir else None
        self.base_ref = base_ref
        self.prs = {}
        self.opens = []
        self.merges = []
        # the host's own empty hooks folder: a hook planted in a shared one must
        # not run for the host's writes, as it must not for the train's
        self.hooks = Path(tempfile.mkdtemp(prefix="bvh-host-hooks-"))

    def read_head(self, ref):
        out = _git(["rev-parse", "--verify", f"refs/heads/{ref}^{{commit}}"],
                   git_dir=self.remote, hooks=self.hooks)
        sha = out.stdout.strip()
        if out.returncode != 0 or not sha:
            raise HostGone(f"no head for {ref!r} on the host")
        return sha

    def tree_of(self, rev):
        out = _git(["rev-parse", "--verify", f"{rev}^{{tree}}"], git_dir=self.remote,
                   hooks=self.hooks)
        sha = out.stdout.strip()
        if out.returncode != 0 or not sha:
            raise HostUnreadable(f"no tree for {rev[:12]}")
        return sha

    def read_run(self, run_id):
        if not run_id or self.runs_dir is None:
            raise HostUnreadable(f"no run {run_id!r}")
        path = self.runs_dir / f"{run_id}.json"
        try:
            doc = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise HostUnreadable(f"run {run_id!r} cannot be read: {exc}")
        try:
            return RunState(doc["run_id"], doc["sha"], doc["status"], doc.get("log", ""))
        except (KeyError, TypeError) as exc:
            raise HostUnreadable(f"run {run_id!r} has the wrong shape: {exc}")

    def open_pr(self, head_ref, base_ref, title, body):
        number = len(self.opens) + 1
        self.base_ref = base_ref
        state = PrState(number, head_ref, self.read_head(head_ref), base_ref)
        self.prs[number] = state
        self.opens.append({"number": number, "head_ref": head_ref, "base_ref": base_ref,
                           "title": title, "body": body})
        return number

    def open_pr_state(self, number):
        if number not in self.prs:
            raise HostUnreadable(f"no PR {number}")
        return self.prs[number]

    def merge(self, number, *, expected_head, expected_base, message):
        state = self.open_pr_state(number)
        if state.head_sha != expected_head:
            raise BaseMoved(expected_head, state.head_sha)
        out = _git(["update-ref", f"refs/heads/{state.base_ref}", expected_head,
                    expected_base], git_dir=self.remote, hooks=self.hooks)
        if out.returncode != 0:
            current = _git(["rev-parse", "--verify",
                            f"refs/heads/{state.base_ref}^{{commit}}"],
                           git_dir=self.remote, hooks=self.hooks).stdout.strip()
            raise BaseMoved(expected_base, current or "unreadable")
        self.merges.append({"pr": number, "head": expected_head, "base": expected_base,
                            "message": message})
        return expected_head


class LocalRunHost:
    """A stub CI: clone the composed head, point the base ref at it, run a command.

    The clone the command runs in has no origin: a command that tries to push
    there has nothing to push to.
    """

    def __init__(self, remote, runs_dir, command, base_ref="integration/s1"):
        self.remote = str(remote)
        self.runs_dir = Path(runs_dir)
        self.runs_dir.mkdir(parents=True, exist_ok=True)
        self.command = list(command)
        self.base_ref = base_ref
        self.calls = []
        self.hooks = Path(tempfile.mkdtemp(prefix="bvh-host-hooks-"))

    def run(self, sha, *, base_ref=None, base_sha=None, label=""):
        base_ref = base_ref or self.base_ref
        run_id = f"run-{int(time.time() * 1000)}-{os.getpid()}-{uuid.uuid4().hex[:6]}"
        if not base_sha:
            raise TrainRefused(f"the run {run_id} has no base SHA: a run is for the "
                               f"composed head and its base ref")
        status, log = RED, ""
        workdir = Path(tempfile.mkdtemp(dir=str(self.runs_dir), prefix="ci-"))
        try:
            # the composed commit is new: the clone must be made after it exists
            out = _git(["clone", "--quiet", "--local", "--no-checkout", self.remote,
                        str(workdir / "tree")], hooks=self.hooks)
            if out.returncode != 0:
                raise TrainRefused(f"the run {run_id} cannot clone: "
                                   f"{out.stderr.strip()[:300]}")
            tree = workdir / "tree"
            out = _git(["checkout", "--quiet", "--force", "--detach", sha], cwd=tree,
                 hooks=self.hooks)
            if out.returncode != 0:
                raise TrainRefused(f"the run {run_id}: {sha[:12]} is not on the host")
            out = _git(["remote", "remove", "origin"], cwd=tree, hooks=self.hooks)
            if out.returncode != 0:
                raise TrainRefused(f"the run {run_id}: the clone keeps a pushable origin")
            out = _git(["update-ref", f"refs/remotes/origin/{base_ref}", base_sha],
                       cwd=tree, hooks=self.hooks)
            if out.returncode != 0:
                raise TrainRefused(f"the run {run_id} cannot set the base ref")
            home = workdir / "home"
            home.mkdir(parents=True, exist_ok=True)
            child = subprocess.Popen(self.command, cwd=str(tree),
                                     stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                     text=True, encoding="utf-8", errors="replace",
                                     env=untrusted_env(home, temp=workdir / "temp"))
            try:
                text, _ = child.communicate(timeout=DEFAULT_TIMEOUT_S)
                proc = subprocess.CompletedProcess(self.command, child.returncode,
                                                   text, "")
            except subprocess.TimeoutExpired:
                _kill_tree(child.pid)
                try:
                    child.communicate(timeout=30)
                except subprocess.TimeoutExpired:
                    child.kill()
                status, log = RED, f"the stub CI timed out after {DEFAULT_TIMEOUT_S}s"
            else:
                status = GREEN if proc.returncode == 0 else RED
                log = (proc.stdout or "") + (proc.stderr or "")
        finally:
            shutil.rmtree(workdir, ignore_errors=True)
        record = {"run_id": run_id, "sha": sha, "status": status, "log": log,
                  "base_ref": base_ref, "base_sha": base_sha or sha, "label": label}
        (self.runs_dir / f"{run_id}.json").write_text(
            json.dumps(record, indent=2, sort_keys=True), encoding="utf-8")
        self.calls.append(dict(record, command=list(self.command)))
        return RunState(run_id, sha, status, log)


class RemoteWriteLease:
    """One remote-write holder at a time, in this process.

    The file-backed `FileLease` does the same between processes; STO-2 owns the
    shipped one.
    """

    def __init__(self):
        self.held_by = None

    def acquire(self, owner):
        if self.held_by is not None:
            return False
        self.held_by = owner
        return True

    def release(self, owner):
        if self.held_by == owner:
            self.held_by = None

    def holds(self, owner):
        return self.held_by == owner


class FileLease:
    """A cross-process lease: an exclusive file naming the owner and its pid.

    A live holder refuses; a holder whose process is gone is reclaimed; an
    unreadable holder is held (never read as free).
    """

    def __init__(self, path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)

    def _read(self):
        try:
            return json.loads(self.path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return None
        except (OSError, ValueError):
            return {"owner": "unreadable", "pid": None}

    def acquire(self, owner):
        for _attempt in range(2):
            try:
                handle = os.open(str(self.path), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            except FileExistsError:
                holder = self._read()
                if holder is None:
                    continue
                if holder.get("owner") == owner:
                    return True
                if _pid_alive(holder.get("pid"), holder.get("pid_created")):
                    return False
                try:
                    self.path.unlink()
                except OSError:
                    return False
                continue
            with os.fdopen(handle, "w", encoding="utf-8") as stream:
                json.dump({"owner": owner, "pid": os.getpid(),
                           "pid_created": _pid_created(os.getpid()),
                           "created": time.time()}, stream)
            return True
        return False

    def release(self, owner):
        holder = self._read()
        if holder is None or holder.get("owner") != owner:
            return
        try:
            self.path.unlink()
        except OSError:
            pass

    def holds(self, owner):
        holder = self._read()
        return bool(holder) and holder.get("owner") == owner


class RecordStore:
    """Batch records on disk: written before the merge, completed after it."""

    def __init__(self, directory):
        self.dir = Path(directory)
        self.dir.mkdir(parents=True, exist_ok=True)

    def begin(self, record):
        path = self.dir / f"batch-{record['batch']}-{uuid.uuid4().hex[:8]}.json"
        record["record_path"] = str(path)
        record["seq"] = self._next_seq()
        self._write(path, record)
        return path

    def _next_seq(self):
        """One number for the whole folder, growing: the last word is the newest.

        Batch numbers restart in every run, so a record cannot be ordered by
        them; a creation time is for people. A record written before this
        number existed has none and sorts first.
        """
        highest = 0
        for path in self.dir.glob("batch-*.json"):
            doc = self._read(path)
            seq = doc.get("seq")
            if seq is None:
                continue
            try:
                highest = max(highest, int(seq))
            except (TypeError, ValueError):
                raise TrainRefused(f"the record {path} has no usable seq")
        return highest + 1

    def complete(self, record, **fields):
        if not isinstance(record.get("record_path"), str) or not record["record_path"]:
            raise TrainRefused("the record does not name its own file: it cannot "
                               "be completed and is not read as landed")
        record.update(fields)
        self._write(Path(record["record_path"]), record)

    def _read(self, path):
        try:
            doc = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            raise TrainRefused(f"the record {path} cannot be read")
        if not isinstance(doc, dict):
            raise TrainRefused(f"the record {path} is not an object")
        if not isinstance(doc.get("record_path"), str) or not doc["record_path"]:
            # a written record names its file; one that does not is unreadable
            raise TrainRefused(f"the record {path} does not name its own file")
        return doc

    def _write(self, path, record):
        path = Path(path)
        temp = path.with_suffix(".tmp")
        temp.write_text(json.dumps(record, indent=2, sort_keys=True, default=str),
                        encoding="utf-8")
        os.replace(temp, path)

    FINAL = ("not_landed", "void", "readback_mismatch")

    def pending(self):
        """Every record that is not final: pending, merged, unconfirmed, or landed
        without its read-back."""
        out = []
        for path in sorted(self.dir.glob("batch-*.json")):
            doc = self._read(path)
            state = doc.get("state")
            if state in self.FINAL:
                continue
            if state == "landed" and doc.get("readback"):
                continue
            out.append(doc)
        return out

    def all_records(self):
        """Every record on disk, in the order they were written; unreadable refuses.

        The order is the running `seq` where a record has one -- a record from
        before that number existed sorts first, and among those without one the
        file name decides -- so the last word on a PR and head is the newest
        record, whatever its batch number.
        """
        docs = []
        for path in sorted(self.dir.glob("batch-*.json")):
            docs.append((path, self._read(path)))

        def key(item):
            seq = item[1].get("seq")
            try:
                number = int(seq)
            except (TypeError, ValueError):
                number = -1
            return (number, item[0].name)

        return [doc for _path, doc in sorted(docs, key=key)]

    def unsettled(self):
        return self.pending()


def _call(target, name, *args, **kwargs):
    method = getattr(target, name, None)
    if not callable(method):
        raise TrainRefused(f"{type(target).__name__} cannot {name.replace('_', ' ')}")
    try:
        return method(*args, **kwargs)
    except HostGone as exc:
        raise EntryGone(f"{name}: {exc}")
    except HostUnreadable as exc:
        raise TrainRefused(f"{name}: {exc}")


def _is_test_path(path):
    normal = path.replace("\\", "/")
    return normal.startswith("tests/") or "/tests/" in normal


def _is_attribute_path(path):
    return path.replace("\\", "/").rsplit("/", 1)[-1].lower() == ATTRIBUTE_FILE


@dataclass
class Composition:
    items: List[Tuple[QueueEntry, str]] = field(default_factory=list)
    composed_sha: Optional[str] = None
    composed_tree: Optional[str] = None
    merges: List[dict] = field(default_factory=list)
    left_out: List[dict] = field(default_factory=list)
    dropped: List[dict] = field(default_factory=list)
    lost_changes: List[dict] = field(default_factory=list)
    regeneration: Optional[str] = None
    red: Optional[str] = None
    derived_scripts: List[str] = field(default_factory=list)
    derived_tool_changed: List[dict] = field(default_factory=list)
    changes: List[Tuple[QueueEntry, str, set]] = field(default_factory=list)
    statuses: dict = field(default_factory=dict)

    @property
    def numbers(self):
        return [entry.number for entry, _head in self.items]


class MergeTrain:
    def __init__(self, host, runner, repo, base_ref, *, land=False, lease=None,
                 clock=time.time, derived_path=DERIVED_RULE_PATH, max_batches=8,
                 records_dir=None, timeout_s=DEFAULT_TIMEOUT_S,
                 reconcile_only=False):
        self.host = host
        self.runner = runner
        self.repo = repo
        self.base_ref = base_ref
        self.land = bool(land)
        #: The form that only settles: the records that are not final are read
        #: back against the base and nothing is composed or merged. A batch that
        #: is not settled gets settled, also when the queue is empty.
        self.reconcile_only = bool(reconcile_only)
        self.gate = LandingGate(self.land, lease)
        self.lease = lease
        self.clock = clock
        self.derived_path = derived_path
        self.max_batches = max_batches
        self.records = RecordStore(records_dir or (repo.path.parent / "records"))
        self.timeout_s = timeout_s
        self.runs = 0
        self.pushes: List[dict] = []
        self.gone: set = set()
        self.landed_numbers: set = set()
        self.blocked_bases: set = set()
        self.held_prs: set = set()
        self.run_id = uuid.uuid4().hex[:16]

    # -- the pass ------------------------------------------------------

    def run(self, queue):
        """Run batches until nothing eligible lands; returns the report.

        `queue` is a callable returning QueueEntry objects, read at the start of
        every batch, so a PR that arrives while a batch composes joins the next.
        """
        report = {"base_ref": self.base_ref, "dry_run": not self.land, "batches": [],
                  "landed": [], "ejected": [], "pages": [], "refused": None,
                  "runs": 0, "pushes": [], "idle": [], "recovered": [],
                  "records": []}
        if self.reconcile_only:
            report["reconcile_only"] = True
        try:
            if self.land:
                self.gate.acquire()
                self._reconcile(report)
            for batch in range(1, self.max_batches + 1):
                if self.reconcile_only:
                    break
                record = self._batch(batch, queue, report)
                if record is None:
                    break
                if record.get("idle"):
                    report["idle"].append(record)
                    break
                report["batches"].append(record)
                if not self.land:
                    break
                if record.get("void") and record.get("void_kind") == "base_moved":
                    continue
                if not record["landed"]:
                    break
        except TrainRefused as exc:
            report["refused"] = str(exc)
        finally:
            self.gate.release()
            # the clone's cat-file process holds the folder on Windows: the
            # run closes it, so a caller may clean or delete the clone next
            self.repo.close()
        report["runs"] = self.runs
        report["pushes"] = list(self.pushes)
        return report

    def _reconcile(self, report):
        """Settle every record that is not final, against the base it names.

        A record is settled after a fetch: its merge commit is an ancestor of
        that base's head (landed) or it is not (not landed). A landed record
        then gets the read-back and the tree check it never got. A host that
        cannot be read leaves the record open, blocks landings on that base for
        this run, and is tried again at the next start.
        """
        heads = {}
        for record in self.records.unsettled():
            base = record.get("base_ref") or self.base_ref
            if base != self.base_ref:
                continue  # another base's record is not this run's to settle
            if base not in heads:
                try:
                    self.repo.fetch()
                    heads[base] = _call(self.host, "read_head", base)
                except TrainRefused as exc:
                    heads[base] = None
                    report["pages"].append(f"record {record.get('record_path')}: "
                                           f"{base} cannot be read: {exc}")
            head = heads[base]
            if head is None:
                self.records.complete(record, state="unconfirmed", recovered=True,
                                      recovered_at=time.time())
                report["recovered"].append({"record": record.get("record_path"),
                                            "state": "unconfirmed", "base": base,
                                            "composed_sha": record.get("composed_sha")})
                self.blocked_bases.add(base)
                continue
            composed = record.get("composed_sha")
            answer = None
            if composed:
                answer = (head == composed)
                if not answer:
                    answer = self.repo.is_ancestor(composed, head)
            else:
                answer = False
            if answer is None:
                # the record names a commit that is nowhere: name the record,
                # hold its PRs for this run, and let the others go on
                self.records.complete(record, state="unconfirmed", recovered=True,
                                      recovered_at=time.time())
                report["recovered"].append({"record": record.get("record_path"),
                                            "state": "unconfirmed", "base": base,
                                            "composed_sha": composed})
                report["pages"].append(
                    f"record {record.get('record_path')}: {str(composed)[:12]} is "
                    f"nowhere, so whether it is on {base} cannot be decided: a person "
                    f"settles it -- land or discard that batch by hand, then run the "
                    f"train again")
                for number in record.get("would_merge") or ():
                    self.held_prs.add(int(number))
                continue
            landed = answer
            if not landed:
                self.records.complete(record, state="not_landed", recovered=True,
                                      recovered_at=time.time())
                report["recovered"].append({"record": record.get("record_path"),
                                            "state": "not_landed", "base": base,
                                            "composed_sha": composed})
                continue
            tree = _call(self.host, "tree_of", composed)
            # a settle names the read-back `_land` names: the tested commit is an
            # ancestor of this base, so it is on the base -- without that fact a
            # recovered landing is invisible to the bar's own reader (decision C)
            record["readback"] = {"head": head, "tree": tree, "recovered": True,
                                  "on_base": True}
            state = ("landed" if tree == record.get("composed_tree")
                     else "readback_mismatch")
            if state != "landed":
                report["pages"].append(f"record {record.get('record_path')}: the tree "
                                       f"at {composed[:12]} is not the tested tree")
            self.records.complete(record, state=state, recovered=True,
                                  recovered_at=time.time(),
                                  landed=(state == "landed"))
            report["recovered"].append({"record": record.get("record_path"),
                                        "state": state, "base": base,
                                        "composed_sha": composed})

    def _batch(self, batch, queue, report):
        entries = [entry for entry in queue() if entry.number not in self.gone]
        if entries and all(entry.number in self.landed_numbers for entry in entries):
            return self._idle(batch, "every PR already landed in this run")
        base_sha = _call(self.host, "read_head", self.base_ref)
        rules = read_derived(self.repo, base_sha, self.derived_path)
        record = {"batch": batch, "base_ref": self.base_ref, "base_sha": base_sha,
                  "derived_rules": [rule.path for rule in rules], "prs": [],
                  "composed_sha": None, "composed_tree": None, "run": None,
                  "regeneration_commit": None, "landed": False, "void": False,
                  "void_reason": None, "ejects": [], "dropped_changes": [],
                  "lost_changes": [], "merges": [], "readback": None, "pages": [],
                  "dry_run": not self.land, "would_merge": [], "intent": None,
                  "attempts": [], "state": None, "derived_scripts": [],
                  "derived_tool_changed": [], "base_red": False, "flake": None,
                  "derived_workdir": None,
                  "known_limits": [KNOWN_LIMITS["rename_edit"],
                                   KNOWN_LIMITS["shared_path"]]}
        eligible, rows, heads = self._eligible(entries, base_sha)
        record["prs"] = rows
        ordered = (self._order(eligible, heads, base_sha, record, rows)
                   if eligible else [])
        if not ordered:
            record["note"] = "no eligible PR"
            record["idle"] = True
            return record
        remaining = ordered
        while remaining:
            composition = self._compose(remaining, base_sha, rules, record)
            record["composed_sha"] = composition.composed_sha
            record["composed_tree"] = composition.composed_tree
            record["merges"] = composition.merges
            record["dropped_changes"] = composition.dropped
            record["lost_changes"] = composition.lost_changes
            record["regeneration_commit"] = composition.regeneration
            record["would_merge"] = composition.numbers
            record["derived_scripts"] = composition.derived_scripts
            known = {item["number"] for item in record["derived_tool_changed"]}
            record["derived_tool_changed"] += [
                item for item in composition.derived_tool_changed
                if item["number"] not in known]
            attempt = {"composed_sha": composition.composed_sha,
                       "composed_tree": composition.composed_tree,
                       "numbers": composition.numbers, "run_id": None, "status": None,
                       "red": composition.red}
            record["attempts"].append(attempt)
            if composition.left_out:
                for item in composition.left_out:
                    self.gone.add(item["number"])
                left_out = {entry.number for entry, _head in remaining} - {
                    entry.number for entry, _head in composition.items}
                self.gone |= left_out
                remaining = composition.items
                if not remaining:
                    record["note"] = "every PR was left out"
                    record["idle"] = True
                    return record
                continue
            red, state = composition.red, None
            head_ref = f"train/{self.base_ref.replace('/', '-')}-{batch}"
            if not red:
                lost = self._result_check(composition, base_sha, rules, record, report)
                if lost:
                    by_number = {entry.number: head for entry, head in remaining}
                    for number, paths in sorted(lost.items()):
                        record.setdefault("change_lost", []).append(
                            {"number": number, "paths": sorted(paths),
                             "head": by_number.get(number)})
                        lost_head = by_number.get(number)
                        def stacked_with(other_head):
                            return bool(other_head and lost_head) and (
                                self.repo.is_ancestor(lost_head, other_head) is True
                                or self.repo.is_ancestor(other_head, lost_head) is True)
                        stacked = any(stacked_with(other_head)
                                      for other, other_head in by_number.items()
                                      if other != number)
                        tail = ("queue the two one after the other" if stacked
                                else "it needs a run of its own")
                        self._note(record, number,
                                   f"left out: change lost: {sorted(paths)} ({tail})")
                        self.gone.add(number)
                    before = {entry.number for entry, _head in remaining}
                    remaining = self._drop_dependents(remaining, set(lost), record,
                                                      prefix="left out")
                    self.gone |= before - {entry.number
                                           for entry, _head in remaining}
                    if not remaining:
                        record["note"] = "every PR lost a change"
                        record["idle"] = True
                        return record
                    continue
            if not red and self.land:
                self._publish(head_ref, composition.composed_sha, "batch")
                state = self._run_composed(composition.composed_sha, f"batch-{batch}")
                record["run"] = {"id": state.run_id, "sha": state.sha,
                                 "status": state.status, "log": state.log[-2000:]}
                if state.status == RED:
                    red = f"the composed run {state.run_id} is red"
                attempt["run_id"] = state.run_id
                attempt["status"] = state.status
            if red and not self.land:
                record["note"] = f"dry run: the composition is red: {red}"
                return record
            if red:
                kept = self._bisect_and_eject(remaining, base_sha, rules, red, state,
                                              record, report)
                if kept is None:
                    return record
                remaining = kept
                continue
            if not self.land:
                return record
            self._land(record, composition, base_sha, batch, head_ref, report)
            return record
        record["note"] = record.get("note") or "every PR was ejected"
        if not record["merges"] and not record["ejects"]:
            record["idle"] = True
        return record

    # -- entry and order ----------------------------------------------

    @staticmethod
    def _idle(batch, note):
        """A batch record with the same shape as a composed one, for nothing to do."""
        return {"batch": batch, "base_ref": None, "base_sha": None, "prs": [],
                "derived_rules": [], "composed_sha": None, "composed_tree": None,
                "run": None, "regeneration_commit": None, "landed": False,
                "void": False, "void_reason": None, "ejects": [],
                "dropped_changes": [], "lost_changes": [], "merges": [],
                "readback": None, "pages": [], "dry_run": None, "would_merge": [],
                "intent": None, "attempts": [], "state": None, "derived_scripts": [],
                "derived_tool_changed": [], "base_red": False, "flake": None,
                "note": note, "idle": True}

    def _eligible(self, entries, base_sha):
        """Entry tickets and the head of every queued PR, read once."""
        eligible, rows, heads = [], [], {}
        for entry in entries:
            row = {"number": entry.number, "ref": entry.ref, "head_sha": None,
                   "entry_run": entry.entry_run, "decision": None}
            rows.append(row)
            if entry.invalid:
                row["decision"] = f"not composed: {entry.invalid}"
                continue
            if entry.number in self.landed_numbers:
                row["decision"] = "already merged"
                continue
            if entry.number in self.held_prs:
                row["decision"] = ("held: an earlier record of its batch cannot be "
                                   "settled (see the record in the pages)")
                continue
            if entry.ready_at > self.clock():
                row["decision"] = "held: not ready"
                continue
            try:
                head = _call(self.host, "read_head", entry.ref)
            except EntryGone as exc:
                row["decision"] = f"not composed: {exc}"
                row["head_gone"] = True
                continue
            row["head_sha"] = head
            heads[entry.number] = head
            if entry.head_sha and entry.head_sha != head:
                raise TrainRefused(f"PR {entry.number}: the host's head {head[:12]} is "
                                   f"not the named head {entry.head_sha[:12]}")
            self.repo.ensure(head)
            standing = self._stands(entry.number, head, base_sha)
            if standing is None:
                no_history = None
                try:
                    self.repo.merge_base(base_sha, head)
                except NoCommonHistory as exc:
                    no_history = exc
                except (AttributeError, TrainRefused):
                    pass  # the ancestry cannot be read at all: refuse below
                if no_history is not None:
                    # the branch is no history of this base: that PR is left
                    # out by name, and the train goes on
                    row["decision"] = f"not composed: {no_history}"
                    continue
                raise TrainRefused(f"PR {entry.number}: whether {head[:12]} is on "
                                   f"the base cannot be decided")
            if standing == "lost":
                row["decision"] = (
                    "its head is on the base but a record names its change lost "
                    "for this head: not counted as landed")
                continue
            if standing == "standing":
                row["decision"] = "already merged"
                self.landed_numbers.add(entry.number)
                continue
            if not entry.entry_run:
                row["decision"] = "not entered: no entry run"
                continue
            try:
                state = _call(self.host, "read_run", entry.entry_run)
            except EntryGone as exc:
                row["decision"] = f"not entered: {exc}"
                continue
            row["entry_run_sha"] = state.sha
            row["entry_run_status"] = state.status
            if state.sha != head:
                row["decision"] = "not entered: the entry run is for another head"
                continue
            if state.status == RED:
                row["decision"] = "not entered: red on its own head"
                continue
            if not state.green:
                row["decision"] = f"not entered: run {state.status}"
                continue
            row["decision"] = "queued"
            eligible.append((entry, head))
        return eligible, rows, heads

    def _lost_by_record(self, number, head=None):
        """True when the newest record on this PR says its change was lost.

        `head` limits the question to rows about that head; without it (a
        dependency that is not in the queue has no head to ask about) any row
        naming the PR counts. A row that does not say which head it means
        refuses, because it cannot be tied to the PR's head.
        """
        lost = False
        for record in self.records.all_records():
            named = False
            for item in record.get("change_lost") or ():
                if item.get("number") != number:
                    continue
                if head is None:
                    named = True
                    continue
                named_head = item.get("head")
                if named_head is None:
                    named_head = (record.get("pr_heads") or {}).get(str(number))
                if named_head is None:
                    raise TrainRefused(
                        f"a record names PR {number}'s change lost but does not say "
                        f"for which head: it cannot be read")
                if named_head == head:
                    named = True
            if named:
                lost = True
            elif (lost and record.get("state") in ("landed", "merged")
                  and number in (record.get("would_merge") or ())):
                lost = False
        return lost

    def _stands(self, number, head, base_sha):
        """Where this PR's change stands: 'standing', 'lost', 'absent', or None.

        One question for every caller, so a PR never counts as landed in one
        place and lost in another. `lost` is an ancestry answer plus the
        record's word: the head is on the base but its change is not there.
        `absent` is a head the base does not hold, and it can still land.
        """
        merged = self.repo.is_ancestor(head, base_sha)
        if merged is None:
            return None
        if merged is not True:
            return "absent"
        return "lost" if self._lost_by_record(number, head) else "standing"

    def _head_from_records(self, number):
        """The newest head a record says the PR landed or was lost with, or None.

        Only a record in which the PR landed (`state` landed/merged and the
        number among the merged) or was lost (a `change_lost` row) speaks for
        it; one that merely names it -- left it out, composed it and never
        landed -- says nothing about where its change went.
        """
        for record in reversed(self.records.all_records()):
            heads = record.get("pr_heads") or {}
            if (record.get("state") in ("landed", "merged")
                    and str(number) in heads
                    and number in (record.get("would_merge") or ())):
                return heads[str(number)]
            for item in record.get("change_lost") or ():
                if item.get("number") == number and item.get("head"):
                    return item["head"]
        return None

    def _order(self, eligible, heads, base_sha, record, rows=None):
        """Dependency placement; anything not placed takes its dependents with it.

        A dependency is met when it is placed earlier in this batch or its head
        is an ancestor of the base (merged in this process or an earlier one).
        A dependency that is neither holds the PR, and so does a PR removed for
        another reason; a cycle holds only the PRs in it. The records answer a
        dependency that is not in this queue entry set only when it is not in
        the queue at all, or its branch is gone: a PR still in the queue has a
        head of its own, and, not being composed, holds its dependents. A PR
        this run already left out (ejected, or removed at composition) is still
        in the queue, so it holds its dependents too -- the filter that drops it
        from the entries must not hand them an old record's head instead.
        """
        by_number = dict((entry.number, (entry, head)) for entry, head in eligible)
        queued = {row.get("number") for row in rows or () if isinstance(row.get("number"), int)}
        queued |= self.gone
        gone = {row.get("number") for row in rows or () if row.get("head_gone")}
        merged = {}

        def dep_merged(dep):
            if dep in merged:
                return merged[dep]
            if dep in self.landed_numbers:
                merged[dep] = True
                return True
            head = heads.get(dep)
            if head is None:
                if dep in queued and dep not in gone:
                    merged[dep] = False
                    return False
                # a dependency that left the queue, or whose branch is gone:
                # the records name the head its change landed with
                head = self._head_from_records(dep)
            answer = bool(head) and self._stands(dep, head, base_sha) == "standing"
            merged[dep] = answer
            return answer

        placed, placed_numbers = [], set()
        remaining = [(entry, head) for entry, head in eligible]
        while remaining:
            progress = False
            for item in list(remaining):
                deps = set(item[0].depends_on)
                if all(dep in placed_numbers or dep_merged(dep) for dep in deps):
                    placed.append(item)
                    placed_numbers.add(item[0].number)
                    remaining.remove(item)
                    progress = True
            if not progress:
                break
        for entry, _head in remaining:
            unmet = [dep for dep in entry.depends_on
                     if dep not in placed_numbers and not dep_merged(dep)]
            outside = [dep for dep in unmet if dep not in by_number]
            if outside:
                dep = outside[0]
                self._note(record, entry.number,
                           (f"not composed: dependency {dep} is in the queue and "
                            f"not composed in this batch: held"
                            if dep in queued and dep not in gone else
                            f"not composed: dependency {dep} is neither merged "
                            f"nor in the batch"))
            elif self._in_cycle(entry, by_number):
                self._note(record, entry.number,
                           f"not composed: dependency cycle with {sorted(set(unmet))}")
            else:
                self._note(record, entry.number,
                           f"not composed: dependency {sorted(unmet)[0]} is not "
                           f"composed in this batch")
        ordered = sorted(placed, key=lambda item: (self._depth(item[0], by_number),
                                                   item[0].ready_at, item[0].number))
        for entry, _head in ordered:
            self._note(record, entry.number, "composed")
        return ordered

    def _in_cycle(self, entry, by_number):
        """True when `entry` can reach itself through declared dependencies."""
        stack, seen = list(entry.depends_on), set()
        while stack:
            number = stack.pop()
            if number == entry.number:
                return True
            if number in seen or number not in by_number:
                continue
            seen.add(number)
            stack.extend(by_number[number][0].depends_on)
        return False

    def _depth(self, entry, by_number, seen=None):
        seen = set() if seen is None else seen
        if entry.number in seen:
            return 0
        seen.add(entry.number)
        levels = [self._depth(by_number[dep][0], by_number, set(seen)) + 1
                  for dep in entry.depends_on if dep in by_number]
        return max(levels) if levels else 0

    # -- composition ---------------------------------------------------

    def _compose(self, items, base_sha, rules, record, final=True):
        """Compose `items` onto `base_sha`, restarting after a left-out PR."""
        composition = Composition()
        live = list(items)
        declared = {self.derived_path} | {rule.path for rule in rules}
        for rule in rules:
            declared |= set(rule.outputs)
        tools = [tool for rule in rules for tool in rule.tools]
        declared_inputs = [item for rule in rules for item in rule.inputs]
        base_index = self.repo.tree_index(base_sha)
        base_paths = set(base_index)
        while True:
            self.repo.reset(base_sha)
            casefolded = self._casefolded(base_paths)
            composition.merges = []
            composition.dropped = []
            composition.changes = []
            composition.statuses = {}
            aborted = None
            self.repo.ensure_many([head for _entry, head in live])
            for entry, head in live:
                own = self.repo.own_changes(base_sha, head)
                composition.changes.append((entry, head, {path for _status, path in own}))
                composition.statuses[entry.number] = {path: status
                                                      for status, path in own}
                own_added = [path for status, path in own if status.startswith("A")]
                hit = sorted({path for _status, path in own if path in declared})
                if hit:
                    aborted = (entry, f"touches a declared derived path: {hit}",
                               "left out: touches a derived path")
                    break
                runs = sorted({path for _status, path in own
                               if any(_overlaps(path, tool) for tool in tools)})
                if runs:
                    composition.derived_tool_changed.append(
                        {"number": entry.number, "paths": runs})
                    aborted = (entry, f"changes a file the derived command runs: "
                                      f"{runs}",
                               "left out: changes a file the derived command runs "
                               "(it needs a run of its own)")
                    break
                twins = sorted(path for status, path in own
                               if status.startswith("A")
                               and self._case_twin(path, casefolded))
                if twins:
                    aborted = (entry, f"adds {twins}, a case twin of a path the base "
                                      f"already holds",
                               "left out: a case twin of a base path")
                    break
                # every changed path, whatever its status: a PR that turns an
                # existing declared input into a link (T) or rewrites one (M)
                # hands the sandbox a link just as an added one would
                under_inputs = sorted({path for _status, path in own
                                       if any(_overlaps(path, item)
                                              for item in declared_inputs)})
                if under_inputs:
                    modes = self.repo.blobs(head, under_inputs)
                    links = [path for path in under_inputs
                             if (modes.get(path) or ("", ""))[0] == "120000"]
                    if links:
                        named = sorted({rule.path for rule in rules
                                        for item in rule.inputs
                                        if any(_overlaps(link, item)
                                               for link in links)})
                        where = ", ".join(named) or "an unnamed rule"
                        aborted = (entry, f"a link under a declared input: {links} "
                                          f"(rule {where})",
                                   f"left out: a link under a declared input "
                                   f"(rule {where})")
                        break
                attr = sorted({path for _status, path in own if _is_attribute_path(path)})
                if attr:
                    aborted = (entry, f"edits {ATTRIBUTE_FILE}: merge behaviour comes "
                                      f"from the base",
                               "left out: edits .gitattributes")
                    break
                parent = self.repo.head()
                try:
                    outcome = self.repo.merge(head, self._merge_message(entry, head))
                except TrainRefused as exc:
                    aborted = (entry, f"cannot compose this PR: {exc}",
                               "left out: the path cannot be written")
                    break
                if not outcome.ok:
                    if entry.resolution is None:
                        aborted = (entry, f"conflict: {list(outcome.paths)}",
                                   "left out: conflict (no run spent)")
                        break
                    applied, note, touched = True, "", []
                    for path, side in (entry.resolution.take or {}).items():
                        try:
                            self.repo.take_side(path, side)
                        except TrainRefused as exc:
                            applied, note = False, str(exc)
                            break
                    if entry.resolution.patch:
                        applied, note, touched = self.repo.apply_patch(
                            entry.resolution.patch)
                    if not applied:
                        aborted = (entry, f"resolution did not apply: {note}",
                                   "left out: resolution did not apply")
                        break
                    marked = self.repo.conflict_marker_paths(touched)
                    if marked:
                        aborted = (entry, f"the patch leaves conflict markers in "
                                          f"{marked}",
                                   "left out: the patch leaves conflict markers")
                        break
                    ok, detail = self.repo.commit_resolution(
                        self._merge_message(entry, head))
                    if not ok:
                        aborted = (entry, f"resolution left conflicts: {detail}",
                                   "left out: unresolved conflict")
                        break
                    merge_sha = self.repo.head()
                    dropped = dropped_changes(self.repo, parent, head, merge_sha)
                    undeclared = [item for item in dropped
                                  if not str(entry.resolution.dropped.get(
                                      item["path"], "")).strip()]
                    if undeclared:
                        names = ", ".join(sorted({item["path"] for item in undeclared}))
                        raise TrainRefused(
                            f"PR {entry.number}: the hand resolution drops a change that "
                            f"is not declared: {names} (a lost change is named, or the "
                            f"batch stops)")
                    for item in dropped:
                        item["pr"] = entry.number
                        composition.dropped.append(item)
                    composition.merges.append({"number": entry.number, "head": head,
                                               "merge": merge_sha,
                                               "hand_resolved": True})
                    continue
                composition.merges.append({"number": entry.number, "head": head,
                                           "merge": self.repo.head(),
                                           "hand_resolved": False})
                if outcome.ok:
                    for folded, spellings in self._casefolded(own_added).items():
                        casefolded.setdefault(folded, set()).update(spellings)
            if aborted is None:
                break
            entry, reason, decision = aborted
            composition.left_out.append({"number": entry.number, "reason": reason})
            self._note(record, entry.number, decision)
            live = self._drop_dependents(live, {entry.number}, record, prefix="left out")
            composition.items = live
            if not live:
                composition.composed_sha = self.repo.head()
                composition.composed_tree = self.repo.tree()
                return composition
        composition.items = live
        composition.composed_sha = self.repo.head()
        composition.composed_tree = self.repo.tree()
        red, regeneration, scripts = self._derived(rules, composition.composed_sha,
                                                   base_sha)
        composition.derived_scripts = scripts
        composition.regeneration = regeneration
        if red:
            composition.red = red
            return composition
        dirty = self.repo.status_paths()
        if dirty:
            raise TrainRefused(f"the composed tree is not clean: {dirty}")
        composition.composed_sha = self.repo.head()
        composition.composed_tree = self.repo.tree()
        if final:
            composition.lost_changes = self._lost_changes(composition, base_sha, declared)
        return composition

    def _lost_changes(self, composition, base_sha, declared):
        """Changes of a composed PR that a later clean merge took out again.

        Reported, not refused: MRG-3 names lost changes for hand resolutions; a
        clean merge that reverts another PR's change is a finding for the
        sprint verdict. The per-PR change lists come from the composition
        round itself, so this costs one `ls-tree` and one `blobs` call.
        """
        if len(composition.changes) < 2:
            return []
        composed_index = self.repo.tree_index(self.repo.head())
        base_index = self.repo.tree_index(base_sha)
        lost = []
        for entry, head, paths in composition.changes:
            relevant = [path for path in paths
                        if path not in declared and path != self.derived_path]
            if not relevant:
                continue
            mine_index = self.repo.blobs(head, relevant)
            for path in relevant:
                mine = mine_index.get(path)
                final = composed_index.get(path)
                if mine == final:
                    continue
                if final is None or final == base_index.get(path):
                    lost.append({"number": entry.number, "path": path})
        return lost

    def _drop_dependents(self, items, gone, record, prefix="ejected"):
        """Remove `gone` and every PR that declared a dependency on it, transitively."""
        keep = list(items)
        victims = set(gone)
        while True:
            removed = [(entry, head) for entry, head in keep
                       if entry.number in victims
                       or any(dep in victims for dep in entry.depends_on)]
            if not removed:
                break
            for entry, _head in removed:
                keep = [item for item in keep if item[0].number != entry.number]
                if entry.number not in gone:
                    self._note(record, entry.number,
                               f"{prefix}: depends on "
                               f"{sorted(victims & set(entry.depends_on))}")
            victims |= {entry.number for entry, _head in removed}
        return keep

    @staticmethod
    def _casefolded(paths):
        """{lowercase name: every spelling of it} for paths and their folders.

        A file `foo` beside a folder `Foo/` is the same collision as two file
        names differing in case, so every folder on the way counts too. The
        base may hold two spellings of one name (`Dir/` and `dir/`): both are
        kept, so no answer depends on the order a set hands them over in.
        """
        seen = {}
        for path in paths:
            parts = path.split("/")
            for index in range(1, len(parts) + 1):
                name = "/".join(parts[:index])
                seen.setdefault(name.lower(), set()).add(name)
        return seen

    @staticmethod
    def _case_twin(path, casefolded):
        """True when `path` or one of its folders is a spelling the base lacks.

        A file `foo` beside a folder `Foo/`, and a folder `dir/` beside `Dir/`,
        are both one name on the filesystem this runs on; a name the base
        already holds in another spelling is no twin.
        """
        parts = path.split("/")
        for index in range(1, len(parts) + 1):
            name = "/".join(parts[:index])
            spellings = casefolded.get(name.lower())
            if spellings is not None and name not in spellings:
                return True
        return False

    @staticmethod
    def _matches(patterns, index):
        """The paths of `index` a rule's input patterns name.

        A pattern is one repo path or a folder (`"inputs/"`), normalised once
        by `read_derived`: no globbing, no device, no `.git`.
        """
        for pattern in patterns:
            if pattern.endswith("/"):
                for path in index:
                    if path.startswith(pattern):
                        yield path
            elif pattern in index:
                yield pattern

    def _result_check(self, composition, base_sha, rules, record, report):
        """Compare the composed tree with what the batch says it should be (R7).

        Both sides are trees, read with `ls-tree`, and the PRs' diffs never
        decide anything here: a diff says what a PR meant to change, a tree
        says what is there now, and only the tree can show a change a merge,
        a hook or a killed process dropped or left behind.

        (a) every path whose (mode, blob) differs between the base tree and
        the composed tree must be a path a PR of the batch changed, a declared
        derived output, or one a hand resolution dropped; any other path is a
        change no PR made, and the train refuses and lands nothing.
        (b) a path exactly one PR of the batch changed, that is no derived
        output and no resolution, and whose base blob is the same as at that
        PR's merge base: the composed tree's (mode, blob) must be that PR's
        own. If not, the merger lost the change: the PR is named with the path
        as `change_lost` and left out, and the batch is composed again.
        (c) a path two or more PRs changed, or one the base changed since the
        PR forked, is git's text merge; a loss there is not found (S8, and
        `docs/steps/S2-MT.md` says so).
        """
        composed_sha = composition.composed_sha
        outputs = {path for rule in rules for path in rule.outputs}
        resolved = {item["path"] for item in composition.dropped}
        by_pr = {}
        heads = {}
        for entry, head, own in composition.changes:
            by_pr[entry.number] = set(own)
            heads[entry.number] = head
        allowed = set(outputs) | resolved
        for own in by_pr.values():
            allowed |= own
        counts = {}
        for number, own in by_pr.items():
            for path in own:
                counts.setdefault(path, set()).add(number)
        candidates = {path: next(iter(numbers)) for path, numbers in counts.items()
                      if len(numbers) == 1 and path not in outputs
                      and path not in resolved}
        base_tree = self.repo.tree_index(base_sha)
        composed_tree = self.repo.tree_index(composed_sha)
        base_index = {path: base_tree.get(path) for path in counts}
        composed_index = {path: composed_tree.get(path) for path in counts}
        changed = {path for path in set(base_tree) | set(composed_tree)
                   if base_tree.get(path) != composed_tree.get(path)}
        stray = sorted(path for path in changed if path not in allowed)
        if stray:
            record["pages"].append(f"result check: the composed tree changes "
                                   f"{stray}, which no PR of the batch changed")
            report["pages"].append(record["pages"][-1])
            raise TrainRefused(
                f"the composed tree changes {stray}, which no PR of the batch "
                f"changed: nothing lands")
        lost = {}
        forks = {}
        for number, head in heads.items():
            forks[number] = self.repo.merge_base(base_sha, head)
        head_index = {}
        for number, head in heads.items():
            head_index[number] = self.repo.blobs(head, sorted(candidates))
        fork_index = {}
        for number, fork in forks.items():
            fork_index[number] = self.repo.blobs(fork, sorted(candidates))
        renames = self._renames(forks, heads, composition.statuses)
        for path, number in sorted(candidates.items()):
            if base_index.get(path) != fork_index[number].get(path):
                continue  # the base changed it since the PR forked
            source = renames.get(number, {}).get(path)
            if source is not None and self._source_touched_elsewhere(
                    source, number, base_tree, forks, composition.statuses):
                # a rename target whose source someone else changed: git's
                # merge decides (part c), but the rename itself must stand and
                # the other's edit must have been carried, not dropped
                if (composed_index.get(path) is None
                        or composed_tree.get(source) is not None
                        or composed_index.get(path) == head_index[number].get(path)):
                    lost.setdefault(number, []).append(path)
                continue
            if head_index[number].get(path) != composed_index.get(path):
                lost.setdefault(number, []).append(path)
        return lost

    def _renames(self, forks, heads, statuses=None):
        """{PR: {new path: old path}} from git's own rename detection.

        `git diff -M` against the PR's fork names the pairs, with the rename
        limit set so a large PR does not silently lose them; comparing blobs by
        hand cannot see a rename that also edits the file. A PR that deleted
        nothing cannot have renamed anything, and costs no process.
        """
        statuses = statuses or {}
        out = {}
        for number, head in heads.items():
            if number not in forks:
                continue
            own = statuses.get(number) or {}
            if not any(status.startswith("D") for status in own.values()):
                continue
            got = self.repo._git(["diff", "-M", "--diff-filter=R", "--name-status",
                                  "-z", forks[number], head], cwd=self.repo.path)
            if got.returncode != 0:
                raise TrainRefused(f"the renames of {str(head)[:12]} cannot be read")
            tokens = got.stdout.split("\0")
            index = 0
            while index + 2 < len(tokens):
                status, old, new = tokens[index], tokens[index + 1], tokens[index + 2]
                index += 3
                if status.startswith("R") and old and new:
                    out.setdefault(number, {})[new] = old
        return out

    def _source_touched_elsewhere(self, source, number, base_tree, forks, statuses):
        """True when the base or another PR of the batch changed `source`."""
        fork_tree = self.repo.tree_index(forks[number])
        if base_tree.get(source) != fork_tree.get(source):
            return True
        for other, own in statuses.items():
            if other != number and source in own:
                return True
        return False

    def _derived(self, rules, composed_sha, base_sha):
        """Run each rule with the base's code and the composed tree's data.

        Two folders: `T` is the base tree exported whole, the only place code
        comes from, and `D` holds the declared inputs of the composed tree and
        nothing else; the command runs with its cwd in `D`. Only the declared
        outputs are taken from `D`, compared with the composed tree's own
        bytes. `D` is hashed before and after the run, so a change outside the
        outputs is red and named. `T` is exported once and its bytes are hashed
        around the first round: a command that left something beside its own
        script would have the second round read that, not the base, so a
        changed `T` is refused by name. Each round has its own folder tree, so
        nothing above `D` is shared with the other round (a `../../state.txt`
        one round writes is nowhere the next one can read) except `T`, which is
        passed by absolute path. Then the command runs again on the committed
        tree: a difference is red. Returns (red reason, regeneration, scripts).
        """
        if not rules:
            return None, None, []
        scripts = sorted({rule.script for rule in rules})
        parent = str(self.repo.path.parent)
        tree_root = Path(tempfile.mkdtemp(dir=parent, prefix="derived-T-"))
        first_root = Path(tempfile.mkdtemp(dir=parent, prefix="derived-1-"))
        second_root = None
        try:
            tree = tree_root / "T"
            self.repo.export(base_sha, tree)
            before_tree = _hash_dir(tree)
            red, _ = self._derive_round(rules, composed_sha, base_sha,
                                        first_root / "p", apply=True, tree=tree)
            if red:
                return red, None, scripts
            after_tree = _hash_dir(tree)
            touched = sorted(path for path in set(before_tree) | set(after_tree)
                             if before_tree.get(path) != after_tree.get(path))
            if touched:
                return (f"the derived command wrote into its own code tree "
                        f"(the base tree T, exported once and shared by both "
                        f"rounds): {touched} -- the second round would read its "
                        f"own state instead of the base", None, scripts)
            committed = self.repo.head()
            if committed == composed_sha:
                # nothing was regenerated: the tree is the one just run
                return None, None, scripts
            second_root = Path(tempfile.mkdtemp(dir=parent, prefix="derived-2-"))
            red, _ = self._derive_round(rules, committed, base_sha,
                                        second_root / "p", apply=False, tree=tree)
            if red:
                return red, None, scripts
            return None, (committed if committed != composed_sha else None), scripts
        finally:
            for folder in (tree_root, first_root, second_root):
                if folder is not None:
                    shutil.rmtree(folder, ignore_errors=True)

    def _derive_round(self, rules, tree_sha, base_sha, place, apply, tree=None):
        """One derived round; returns (red reason, the outputs that differed)."""
        place.mkdir(parents=True, exist_ok=True)
        data = place / "D"
        if tree is None:
            tree = place / "T"
            self.repo.export(base_sha, tree)
        tree_index = self.repo.tree_index(tree_sha)
        wanted = sorted({path for rule in rules
                         for path in self._matches(rule.inputs, tree_index)})
        self.repo.export(tree_sha, data, paths=wanted)
        before = _hash_dir(data)
        home = place / "home"
        home.mkdir(parents=True, exist_ok=True)
        for rule in rules:
            # -B: with -I the interpreter also ignores PYTHONDONTWRITEBYTECODE,
            # and a sibling import would write __pycache__ into the code tree
            command = [sys.executable, "-I", "-B",
                       str((tree / rule.script).resolve())]
            command += list(rule.command[2:])
            code, out, reason = run_untrusted(
                command, data, home, temp=place / "temp",
                timeout_s=min(rule.timeout_s, self.timeout_s))
            if code is None:
                return (f"the derived command for {rule.path}: {reason} "
                        f"{out.strip()[-200:]}", [])
            if code != 0:
                return (f"the derived command for {rule.path} failed "
                        f"(exit {code}): {out.strip()[-300:]}", [])
        after = _hash_dir(data)
        allowed = {path for rule in rules for path in rule.outputs}
        touched = sorted(path for path in set(before) | set(after)
                         if before.get(path) != after.get(path)
                         and path not in allowed)
        if touched:
            return (f"regeneration of {rules[0].path} wrote outside its declared "
                    f"outputs: {touched}", [])
        differing = []
        for rule in rules:
            for path in rule.outputs:
                local = data / path
                got = (self.repo.hash_object(path, local) if local.is_file()
                       else None)
                want = (tree_index.get(path) or ("", None))[1]
                if got != want:
                    differing.append((rule, path))
        if not differing:
            return None, []
        if not apply:
            rule, path = differing[0]
            return (f"{rule.path} differs from its regeneration after the "
                    f"regeneration commit: {path}", [])
        stale = [(rule, path) for rule, path in differing if not rule.regenerate]
        if stale:
            rule, path = stale[0]
            return f"{rule.path} differs from its regeneration: {path}", []
        for _rule, path in differing:
            local = data / path
            if local.is_file():
                self.repo.write_bytes(path, local.read_bytes())
            else:
                self.repo.remove_path(path)
        new_paths = [path for _rule, path in differing if path not in tree_index]
        head = self.repo.commit_all("train: regenerate "
                                    + ", ".join(sorted({path for _rule, path in
                                                        differing})),
                                    add=bool(new_paths))
        index = self.repo.tree_index(head)
        hidden = sorted({path for _rule, path in differing
                         if path not in index
                         and os.path.isfile(_extended(data / path))})
        if hidden:
            return (f"the regeneration of {differing[0][0].path} wrote {hidden}, "
                    f"which .gitignore keeps out of the commit: the base would keep "
                    f"the stale file", [])
        return None, [path for _rule, path in differing]

    def _run_composed(self, sha, label):
        if sha is None:
            raise TrainRefused("no composed head to run")
        self.gate.run(label)
        state = _call(self.runner, "run", sha, base_ref=self.base_ref, base_sha=sha,
                      label=label)
        if state is None:
            raise TrainRefused(f"the run for {sha[:12]} is missing")
        if state.sha != sha:
            raise TrainRefused(f"run {state.run_id} is for {state.sha[:12]}, not the "
                               f"composed {sha[:12]}: a union without its own run")
        self.runs += 1
        host_state = _call(self.host, "read_run", state.run_id)
        if host_state.sha != sha:
            raise TrainRefused(f"the host's run {host_state.run_id} is for "
                               f"{host_state.sha[:12]}")
        if host_state.status != state.status:
            raise TrainRefused(f"run {state.run_id}: the host says "
                               f"{host_state.status!r}, the runner said {state.status!r}")
        if host_state.status not in (GREEN, RED):
            raise TrainRefused(f"run {state.run_id} is {host_state.status!r}: "
                               f"never success")
        return host_state

    def _publish(self, ref, sha, kind):
        if sha is None:
            raise TrainRefused("no composed head to publish")
        self.gate.remote_write(f"push {kind}")
        self.pushes.append({"ref": ref, "sha": sha, "kind": kind})
        self.repo.push(ref, sha, f"train: composed {kind} {sha[:12]}")

    def _prefix_green(self, items, base_sha, rules, record, repeat=False):
        """Compose and run a prefix; with `repeat`, a red prefix is run again.

        A prefix that is red is only evidence against the PR it ends with once
        it has been seen red twice (S9): one flaky run must not blame a PR.
        """
        composition = self._compose(items, base_sha, rules, record, final=False)
        if composition.left_out or composition.red:
            return False
        self._publish(f"train/{self.base_ref.replace('/', '-')}-probe",
                      composition.composed_sha, "probe")
        state = self._run_composed(composition.composed_sha, "probe")
        if state.status == GREEN:
            return True
        if repeat:
            again = self._run_composed(composition.composed_sha, "probe-again")
            record.setdefault("pages", []).append(
                f"the prefix of {len(items)} PR(s) ran red twice"
                if again.status != GREEN else
                f"the prefix of {len(items)} PR(s) ran red then green: a flake")
            return again.status == GREEN
        return False

    def _bisect(self, items, base_sha, rules):
        """Prefix probes; also says whether the first prefix itself was red."""
        probes = {}
        low, high = 0, len(items)
        while high - low > 1:
            mid = (low + high) // 2
            green = self._prefix_green(items[:mid], base_sha, rules, {"prs": []},
                                       repeat=True)
            probes[mid] = green
            if green:
                low = mid
            else:
                high = mid
        return high, probes

    def _bisect_and_eject(self, remaining, base_sha, rules, red, state, record, report):
        """Blame by bisect, with a base probe and a flake check; None stops."""
        if len(remaining) == 1:
            # one PR: the only thing to compare it with is the base itself
            if not self._prefix_green([], base_sha, rules, {"prs": []}):
                record["base_red"] = True
                record["pages"].append("the base alone is red: nobody is ejected")
                report["pages"].append(record["pages"][-1])
                record["note"] = "stopped: the base is red"
                return None
        index, probes = self._bisect(remaining, base_sha, rules)
        if probes.get(1) is False:
            if not self._prefix_green([], base_sha, rules, {"prs": []}):
                record["base_red"] = True
                record["pages"].append("the base alone is red: nobody is ejected")
                report["pages"].append(record["pages"][-1])
                record["note"] = "stopped: the base is red"
                return None
        if all(probes.values()) and index == len(remaining):
            if self._prefix_green(remaining, base_sha, rules, {"prs": []}):
                record["flake"] = {"reason": red, "run": (state.run_id if state else None)}
                record["pages"].append("the same tree ran red then green: a flake, "
                                       "nobody is ejected")
                report["pages"].append(record["pages"][-1])
                record["note"] = "stopped: the composed tree flipped"
                return None
        return self._eject(remaining, index, red,
                           (state.log if state else "")[-4000:], record, report)

    # -- ejection ------------------------------------------------------

    def _eject(self, items, index, reason, log, record, report):
        index = max(1, min(index, len(items)))
        victim, head = items[index - 1]
        changed = self._test_paths(head, record)
        entry = {"number": victim.number, "head_sha": head, "reason": reason,
                 "log": log, "changed_test_files": changed,
                 "carries_test_change": bool(changed), "index": index}
        record["ejects"].append(entry)
        report["ejected"].append(entry)
        self._note(record, victim.number, f"ejected: {reason}")
        self.gone.add(victim.number)
        before = {item[0].number for item in items}
        kept = self._drop_dependents(items, {victim.number}, record)
        for number in sorted(before - {item[0].number for item in kept} - {victim.number}):
            self.gone.add(number)
            dep = {"number": number, "head_sha": dict(
                       (item[0].number, item[1]) for item in items)[number],
                   "reason": f"depends on the ejected PR {victim.number}",
                   "log": "", "changed_test_files": [], "carries_test_change": False,
                   "index": sorted(before).index(number) + 1}
            record["ejects"].append(dep)
            report["ejected"].append(dep)
        return kept

    def _test_paths(self, head, record):
        base_sha = record.get("base_sha")
        if not base_sha:
            return []
        try:
            return sorted({path for _status, path in self.repo.diff_paths(base_sha, head, three_dot=True)
                           if _is_test_path(path)})
        except TrainRefused:
            return []

    # -- landing -------------------------------------------------------

    def _land(self, record, composition, base_sha, batch, head_ref, report):
        if not self.gate.holds():
            raise TrainRefused("the remote-write holder is busy")
        if self.base_ref in self.blocked_bases:
            raise TrainRefused(f"a record on {self.base_ref} is unsettled: its base "
                               f"cannot be read, so nothing lands there this run")
        intent = (f"bvh:merge-{self.base_ref}-{batch}-"
                  f"{(composition.composed_sha or '')[:12]}")
        record["intent"] = intent
        record["state"] = "pending"
        record["run_id"] = self.run_id
        record["pr_heads"] = {str(entry.number): head
                              for entry, head in composition.items}
        self.records.begin(record)
        report["records"].append(record["record_path"])
        body = self._pr_body(record, composition, intent)
        self.gate.remote_write("open the batch PR")
        number = _call(self.host, "open_pr", head_ref, self.base_ref,
                       f"Train batch {batch} onto {self.base_ref}", body)
        state_pr = _call(self.host, "open_pr_state", number)
        if state_pr.head_sha != composition.composed_sha:
            raise TrainRefused(f"the batch PR {number} is for "
                               f"{state_pr.head_sha[:12]}, not the tested "
                               f"{composition.composed_sha[:12]}")
        record["batch_pr"] = number
        # immediately before the merge: the heads and the run must still stand
        for entry, head in composition.items:
            now = _call(self.host, "read_head", entry.ref)
            if now != head:
                return self._void(record, report,
                                  f"PR {entry.number} moved from {head[:12]} to "
                                  f"{now[:12]} before the merge")
        run = record.get("run") or {}
        if run.get("id"):
            state = _call(self.host, "read_run", run["id"])
            if state.status != GREEN or state.sha != composition.composed_sha:
                return self._void(record, report,
                                  f"the run {run['id']} is {state.status!r} before "
                                  f"the merge")
        self.gate.remote_write("merge the batch PR")
        try:
            _call(self.host, "merge", number,
                  expected_head=composition.composed_sha,
                  expected_base=base_sha,
                  message=f"{intent}: merge batch {batch}\n\n{body}")
        except BaseMoved as exc:
            record["void"] = True
            record["void_kind"] = "base_moved"
            record["void_reason"] = str(exc)
            record["pages"].append(f"batch {batch}: void, {exc}")
            report["pages"].append(record["pages"][-1])
            self.records.complete(record, state="void")
            return
        record["state"] = "merged"
        self.records.complete(record, state="merged")
        new_head = _call(self.host, "read_head", self.base_ref)
        # the tested commit's own tree, and that the base head contains it: a
        # person landing on top must not read as a mismatch (S5)
        tree = _call(self.host, "tree_of", composition.composed_sha)
        on_top = self.repo.is_ancestor(composition.composed_sha, new_head)
        record["readback"] = {"head": new_head, "tree": tree, "on_base": on_top}
        if on_top is None:
            record["pages"].append(
                f"batch {batch}: whether the tested {composition.composed_sha[:12]} "
                f"is on the base cannot be decided: unconfirmed")
            report["pages"].append(record["pages"][-1])
            record["landed"] = False
            self.records.complete(record, state="unconfirmed")
            return
        if tree != composition.composed_tree or on_top is not True:
            record["pages"].append(
                f"batch {batch}: the tested tree is not on the base "
                f"({tree[:12]} vs {composition.composed_tree[:12]}, "
                f"ancestor={on_top!r})")
            report["pages"].append(record["pages"][-1])
            record["landed"] = False
            self.records.complete(record, state="readback_mismatch")
            return
        record["landed"] = True
        self.records.complete(record, state="landed")
        self.landed_numbers |= set(composition.numbers)
        report["landed"].append(composition.numbers)

    def _void(self, record, report, reason):
        record["void"] = True
        record["void_kind"] = "not_standing"
        record["void_reason"] = reason
        record["pages"].append(reason)
        report["pages"].append(reason)
        self.records.complete(record, state="void")

    def _merge_message(self, entry, head):
        return ("train: compose PR #%d (%s)" % (entry.number, head[:12])
                + chr(10) + chr(10) + "bvh:merge-pr-%d" % entry.number)

    def _pr_body(self, record, composition, intent):
        lines = [intent, "",
                 f"Composed on `{record['base_sha']}` from "
                 f"{len(composition.merges)} PR(s).", "", "| PR | head |", "|---|---|"]
        for merge in composition.merges:
            lines.append(f"| #{merge['number']} | `{merge['head']}` |")
        if composition.regeneration:
            lines.append(f"\nRegeneration commit `{composition.regeneration}`.")
        for drop in composition.dropped:
            lines.append(f"\nHand resolution dropped `{drop['path']}` "
                         f"({drop['side']} side, PR {drop['pr']}).")
        for lost in composition.lost_changes:
            lines.append(f"\nA clean merge took out `{lost['path']}` from "
                         f"PR {lost['number']}.")
        for changed in record.get("derived_tool_changed") or ():
            lines.append(f"\nPR {changed['number']} changes a file the derived "
                         f"command runs: {changed['paths']}. It is left out and "
                         f"needs a run of its own.")
        return "\n".join(lines)

    @staticmethod
    def _note(record, number, text):
        for row in record["prs"]:
            if row["number"] == number:
                row["decision"] = text
                return


# ---------------------------------------------------------------------------
# CLI. `--land` is the only way to push, open or merge; the default is a dry
# run that prints what it would land.
# ---------------------------------------------------------------------------

def _load_queue(path, allow_empty=False):
    try:
        raw = Path(path).read_text(encoding="utf-8-sig")
    except OSError as exc:
        raise TrainRefused(f"{path}: the queue cannot be read: {exc}")
    if not raw.strip():
        raise TrainRefused(f"{path}: the queue is empty")
    try:
        doc = json.loads(raw)
    except ValueError as exc:
        raise TrainRefused(f"{path}: the queue is not JSON: {exc}")
    entries = doc.get("prs") if isinstance(doc, dict) else None
    if not isinstance(entries, list) or (not entries and not allow_empty):
        raise TrainRefused(f"{path}: no 'prs' list")
    out = []
    for entry in entries:
        # one bad entry is left out by name; the rest of the queue still runs
        if not isinstance(entry, dict) or "number" not in entry or "ref" not in entry:
            out.append(QueueEntry("?", "?", invalid="the entry has no number/ref"))
            continue
        try:
            number = int(entry["number"])
            depends_on = tuple(int(dep) for dep in entry.get("depends_on") or ())
            ready_at = float(entry.get("ready_at") or 0)
        except (TypeError, ValueError) as exc:
            out.append(QueueEntry(str(entry.get("number")), str(entry.get("ref")),
                                  invalid=f"the entry is not usable: {exc}"))
            continue
        resolution = entry.get("resolution")
        parsed = None
        if resolution is not None:
            if not isinstance(resolution, dict):
                out.append(QueueEntry(number, str(entry["ref"]),
                                      invalid="its resolution is not an object"))
                continue
            unknown = set(resolution) - {"patch", "take", "dropped"}
            if unknown:
                out.append(QueueEntry(
                    number, str(entry["ref"]),
                    invalid=f"its resolution has unknown keys {sorted(unknown)}"))
                continue
            take = resolution.get("take") or {}
            if not isinstance(take, dict):
                out.append(QueueEntry(number, str(entry["ref"]),
                                      invalid="its resolution 'take' is not an object"))
                continue
            parsed = Resolution(patch=resolution.get("patch"), take=dict(take),
                                dropped=dict(resolution.get("dropped") or {}))
        out.append(QueueEntry(
            number=number, ref=str(entry["ref"]), depends_on=depends_on,
            ready_at=ready_at, entry_run=entry.get("entry_run"),
            head_sha=entry.get("head_sha"), resolution=parsed))
    return out


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--remote", required=True, help="bare repository to compose on")
    parser.add_argument("--work", required=True, help="scratch directory for the train")
    parser.add_argument("--queue", required=True, help="queue JSON")
    parser.add_argument("--base-ref", required=True)
    parser.add_argument("--run-cmd", required=True,
                        help="the stub CI command, split like a shell command line")
    parser.add_argument("--runs", default=None, help="where run records are written")
    parser.add_argument("--records", default=None, help="where batch records are written")
    parser.add_argument("--record", default=None, help="where the report is written")
    parser.add_argument("--lease", required=False, default=None,
                        help="the remote-write lease file; required with --land")
    parser.add_argument("--land", action="store_true",
                        help="push, open the batch PR and merge; without it, dry run")
    parser.add_argument("--reconcile-only", action="store_true",
                        help="settle the records that are not final against the "
                             "base and end: nothing is composed and nothing is "
                             "merged, and an empty queue is allowed")
    args = parser.parse_args(argv)

    if args.reconcile_only and not args.land:
        print("refused: --reconcile-only needs --land: the settle runs under the "
              "remote-write lease", flush=True)
        return 2
    runs_dir = Path(args.runs or (Path(args.work) / "runs"))
    records_dir = Path(args.records or (Path(args.work) / "records"))
    repo = ScratchRepo(args.remote, Path(args.work) / "scratch")
    host = LocalGitHost(args.remote, runs_dir=runs_dir, base_ref=args.base_ref)
    runner = LocalRunHost(args.remote, runs_dir, shlex.split(args.run_cmd),
                          base_ref=args.base_ref)
    lease = None
    if args.land:
        if not args.lease:
            print("refused: --land needs --lease <file>: the remote-write holder "
                  "is one file between processes", flush=True)
            return 2
        lease = FileLease(args.lease)
    train = MergeTrain(host, runner, repo, args.base_ref, land=args.land,
                       lease=lease, records_dir=records_dir,
                       reconcile_only=bool(args.reconcile_only))
    try:
        entries = _load_queue(args.queue,
                              allow_empty=bool(args.reconcile_only))
    except TrainRefused as exc:
        print(f"refused: {exc}", flush=True)
        return 2
    report = train.run(lambda: entries)
    text = json.dumps(report, indent=2, sort_keys=True, default=str)
    if args.record:
        Path(args.record).write_text(text, encoding="utf-8")
    print(text)
    if report["refused"]:
        return 2
    if any(batch.get("void") or batch.get("pages") for batch in report["batches"]):
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
