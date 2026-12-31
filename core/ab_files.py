#!/usr/bin/env python3
"""The two file helpers the compare needs: reading JSON evidence, and the planted check.

`_load` reads one JSON input and refuses by the code its caller names (the caller
owns the vocabulary, so this module raises no code of its own). `files_under`
hashes one folder. `plant` copies A's outputs folder once and changes each path
of the manifest in turn: the same `compare_arms` that judges the sprint must name
exactly that path, or the check is untried.

Python 3.10, standard library only.
"""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import stat
from pathlib import Path
from typing import Any, Dict, List, Sequence, Tuple

from ab_git import AbRefused


def _load(path, code: str, what: str) -> Any:
    file = Path(path)
    if not file.is_file():
        raise AbRefused(code, "%s: %s does not exist" % (what, file))
    try:
        return json.loads(file.read_text(encoding="utf-8-sig"))
    except (OSError, UnicodeError, ValueError) as exc:
        raise AbRefused(code, "%s: %s: %s" % (what, file, type(exc).__name__)) from None


def sha256_file(path) -> str:
    try:
        return hashlib.sha256(Path(path).read_bytes()).hexdigest()
    except OSError:
        return ""


def outputs_folder(named: str, report_path) -> Path:
    """The folder a report names, found beside the report when the name is another machine's.

    In CI the report names the runner's own absolute path
    (`D:/a/repo/repo/evals/replay/out/`); a downloaded artifact holds the same
    folder under its workspace-relative spelling, beside report.json. The
    longest suffix of the recorded name that is a folder there is that folder,
    so the name of the machine that ran it is never needed — and a name that is
    already here, relative or absolute, is used as it stands.
    """
    direct = Path(named)
    if direct.is_dir():
        return direct
    beside = Path(report_path).resolve().parent
    parts = [one for one in direct.parts if one not in ("/", "\\", ".")]
    if parts and parts[0].endswith((":\\", ":")):
        parts = parts[1:]
    for start in range(len(parts)):
        candidate = beside.joinpath(*parts[start:])
        if candidate.is_dir():
            return candidate
    return direct


SHARED_MARKER = ".bvh-shared-state.json"


def _unsafe(reason: str):
    raise AbRefused("state_unsafe", reason)


def _plain(path) -> Path:
    """The one spelling every comparison uses: no `\\\\?\\` prefix, long, real.

    `\\\\?\\C:\\x` and `C:\\x` are one folder, and an 8.3 short name and its long
    name are one folder; the extended prefix is taken off first, `realpath`
    resolves junctions, and Windows' own long name is read for the 8.3 half
    (S4-O15, B-1).
    """
    text = str(path)
    if text.startswith("\\\\?\\UNC\\"):
        text = "\\\\" + text[8:]
    elif text.startswith("\\\\?\\"):
        text = text[4:]
    plain = os.path.realpath(os.path.abspath(text))
    if os.name == "nt":
        plain = _long_name(plain) or plain
    return Path(plain)


def _long_name(path):
    """Windows' long spelling of a path, or None where it cannot be asked."""
    try:
        import ctypes
        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        size = kernel.GetLongPathNameW(str(path), None, 0)
        if not size:
            return None
        buffer = ctypes.create_unicode_buffer(size)
        if not kernel.GetLongPathNameW(str(path), buffer, size):
            return None
        return buffer.value or None
    except Exception:                          # noqa: BLE001 - not on this host
        return None


def _same(one, two) -> bool:
    """Is this one folder, by the file system's own answer, never by spelling?"""
    a, b = _plain(one), _plain(two)
    if os.path.normcase(str(a)) == os.path.normcase(str(b)):
        return True
    try:
        return os.path.samefile(str(a), str(b))
    except OSError:
        return False


def _inside(child, parent) -> bool:
    """Is `child` (already plain) under `parent` (already plain)?"""
    child, parent = os.path.normcase(str(child)), os.path.normcase(str(parent))
    return child.startswith(parent.rstrip(os.sep) + os.sep)


def _is_link(path: Path) -> bool:
    """A symlink or a junction at this very path — never through it (r81).

    A path that is not there is not a link (the snapshot does not exist before
    before_a takes it); a path that is there and cannot be read refuses, because
    it cannot be cleared.
    """
    try:
        status = os.lstat(str(path))
    except FileNotFoundError:
        return False
    except OSError as exc:
        _unsafe("a step cannot be read, so it cannot be cleared: %s (%s)"
                % (path, exc))
    return stat.S_ISLNK(status.st_mode) or bool(
        getattr(status, "st_reparse_tag", 0))


def _walk_links(one: Path, name: str) -> None:
    """Every path inside the folder, read WITHOUT following: a link inside refuses.

    `Path.rglob` follows a junction on Windows and `islink` does not see one, so
    a folder the state holds could point anywhere. This walks with `os.scandir`
    and lstat, so a link or a junction anywhere inside is refused before
    anything is copied (S4-O15: a copy never follows a link).
    """
    try:
        entries = list(os.scandir(str(one)))
    except OSError as exc:
        _unsafe("%s cannot be read: %s (%s)" % (name, one, exc))
    for entry in entries:
        here = Path(entry.path)
        if entry.is_symlink() or _is_link(here):
            _unsafe("%s holds a link or a junction: %s" % (name, here))
        if entry.is_dir(follow_symlinks=False):
            _walk_links(here, name)


def _keep(path, snapshot, repo=None, require_state=True) -> Tuple[Path, Path]:
    """The guards that remain after S4-O15, before anything is touched.

    A guard is kept only where it still means something once the restore stops
    deleting: the state is absolute, it is not the repository or a parent of it,
    not a home folder or a parent of one, not a drive root, and the snapshot is
    outside it both ways. Every comparison is by the file system's own identity
    (`os.path.samefile` on the long real path), so a `\\\\?\\` spelling, an 8.3
    short name or a link cannot spell another folder's way past it. No link
    inside either folder. `require_state=False` is the restore's own case: the
    state may already have been set aside by an interrupted run.
    """
    raw = Path(str(path))
    target = Path(str(snapshot))
    for name, one in (("the state", raw), ("the snapshot", target)):
        if not Path(str(one)).is_absolute():
            _unsafe("%s is not an absolute path: %s" % (name, one))
        plain = _plain(one)
        if plain == Path(plain.anchor):
            _unsafe("%s is a drive root: %s" % (name, plain))
        home = _plain(Path.home())
        if _same(plain, home) or _inside(home, plain):
            _unsafe("%s is a home folder or a parent of one: %s" % (name, plain))
        step = Path(os.path.abspath(str(one)))
        for one_step in (step, *step.parents):
            if _is_link(one_step):
                _unsafe("%s has a link or a junction on the way: %s"
                        % (name, one_step))
    if repo is not None:
        place = _plain(repo)
        if _same(raw, place) or _inside(place, _plain(raw)):
            _unsafe("the state is the repository or a parent of it: %s" % (raw,))
    if require_state and not raw.is_dir():
        _unsafe("the state is not a directory: %s" % (raw,))
    if raw.exists() and not raw.is_dir():
        _unsafe("the state is not a directory: %s" % (raw,))
    for one, name in ((raw, "the state"), (target, "the snapshot")):
        if one.name.lower() in (".git", ".bvh") or ".git" in [
                part.lower() for part in one.parts]:
            _unsafe("%s is the repository's own bookkeeping: %s" % (name, one))
        if one.is_dir() and name == "the state":
            _walk_links(one, name)
        if one.is_dir() and name == "the snapshot":
            _walk_links(one, name)
    plain_state, plain_snap = _plain(raw), _plain(target)
    if _same(plain_state, plain_snap) or _inside(plain_state, plain_snap) \
            or _inside(plain_snap, plain_state):
        _unsafe("the snapshot and the state hold one another: %s, %s"
                % (raw, target))
    return raw, target


def record_path(shared, runs=None) -> Path:
    """Where the harness keeps what was taken: beside the run record (S4-O15 B-4).

    The snapshot's own marker is inside the snapshot and says nothing A could not
    have written; the record of what was taken lives with the run records -- the
    folder that holds the reference arm's report, which the spec names. One
    function, so the command that writes it, the command that restores from it
    and the collect that judges it all mean the same file.
    """
    shared = shared if isinstance(shared, dict) else {}
    snapshot = shared.get("snapshot")
    if not isinstance(snapshot, str) or not snapshot:
        raise AbRefused("restore_unproven", "no snapshot is named")
    report = (((runs or {}).get("reference") or {}).get("report")
              if isinstance(runs, dict) else None)
    if not isinstance(report, str) or not report:
        raise AbRefused(
            "restore_unproven",
            "no run record is named, so the take has no store beside it")
    return Path(report).parent / ("ab-shared-state-%s.json" % (
        hashlib.sha256(str(_plain(snapshot)).encode("utf-8")).hexdigest()[:12]))


def _taken(files, dirs) -> str:
    """The digest of what was taken: every path with its hash, and the folders."""
    body = json.dumps({"files": files, "dirs": list(dirs)}, sort_keys=True)
    return hashlib.sha256(body.encode("utf-8")).hexdigest()


def _scan(folder: Path, name: str) -> Tuple[Dict[str, str], List[str]]:
    """(files with their hashes, folders), read without following any link."""
    path, base = str(folder), None
    files: Dict[str, str] = {}
    dirs: List[str] = []
    if not folder.is_dir():
        return files, dirs
    stack = [(str(folder))]
    while stack:
        here = stack.pop()
        try:
            entries = list(os.scandir(here))
        except OSError as exc:
            _unsafe("%s cannot be read: %s (%s)" % (name, here, exc))
        for entry in entries:
            step = Path(entry.path)
            if entry.is_symlink() or _is_link(step):
                _unsafe("%s holds a link or a junction: %s" % (name, step))
            rel = step.relative_to(folder).as_posix()
            if entry.is_dir(follow_symlinks=False):
                dirs.append(rel)
                stack.append(str(step))
            elif entry.is_file(follow_symlinks=False):
                digest = sha256_file(step)
                if not digest:
                    _unsafe("%s cannot be read: %s" % (name, step))
                files[rel] = digest
    return files, sorted(dirs)


def take_state(folder, snapshot, repo=None,
               record=None) -> Dict[str, Any]:
    """before_a: take the declared state, and write what was taken beside the run.

    The snapshot is a fresh copy of the state, taken with a scan that refuses a
    link; the marker inside it is for a reader, and the record beside the run
    record is the proof (S4-O15 B-4): the same digests, plus the two paths, bound
    in one file the restore reads and the collect re-reads.
    """
    path, target = _keep(folder, snapshot, repo)
    if (path / SHARED_MARKER).exists():
        _unsafe("the state holds the marker's own name, so a take would overwrite "
                "it: %s" % (path / SHARED_MARKER,))
    if target.exists():
        _unsafe("the snapshot is already there: %s" % target)
    files, dirs = _scan(path, "the state")
    try:
        target.mkdir()
        for rel in dirs:
            (target / rel).mkdir(parents=True, exist_ok=True)
        for rel in sorted(files):
            (target / rel).parent.mkdir(parents=True, exist_ok=True)
            with open(target / rel, "xb") as handle:
                handle.write((path / rel).read_bytes())
    except OSError as exc:
        raise AbRefused("restore_failed",
                        "the take broke off: %s" % exc) from None
    marker = {"path": str(_plain(path)), "files": files, "dirs": dirs,
              "taken": _taken(files, dirs)}
    (target / SHARED_MARKER).write_text(json.dumps(marker, indent=1),
                                        encoding="utf-8")
    taken = dict(marker, schema="bvh.ab.shared-state/1",
                 snapshot=str(_plain(target)))
    if record is not None:
        record = Path(record)
        record.parent.mkdir(parents=True, exist_ok=True)
        record.write_text(json.dumps(taken, indent=1), encoding="utf-8")
        # a copy travels with the snapshot, for the collect that reads a
        # downloaded artifact; the restore itself never accepts this one
        with open(str(target) + ".take.json", "x", encoding="utf-8") as handle:
            handle.write(json.dumps(taken, indent=1))
    return marker


def _marker(snapshot: Path) -> Dict[str, Any]:
    """The marker before_a left inside the snapshot, or a refusal by name."""
    named = snapshot / SHARED_MARKER
    if not named.is_file():
        raise AbRefused("restore_unproven",
                        "no snapshot taken by before_a is here: %s" % snapshot)
    try:
        data = json.loads(named.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        raise AbRefused("restore_unproven",
                        "the snapshot's marker cannot be read: %s" % named)
    if not isinstance(data, dict) or not isinstance(data.get("files"), dict):
        raise AbRefused("restore_unproven", "the snapshot's marker is not a list")
    return data


def _record(record, path, snapshot) -> Dict[str, Any]:
    """The take record beside the run, held against the two paths it names."""
    if record is None:
        raise AbRefused(
            "restore_unproven",
            "the take's record beside the run record is not named: the snapshot's "
            "marker alone is no proof of what was taken (S4-O15 B-4)")
    named = Path(record)
    if not named.is_file():
        raise AbRefused("restore_unproven",
                        "no take was recorded beside the run record: %s" % named)
    try:
        data = json.loads(named.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        raise AbRefused("restore_unproven",
                        "the take's record cannot be read: %s" % named)
    if not isinstance(data, dict) or not isinstance(data.get("files"), dict) \
            or data.get("schema") != "bvh.ab.shared-state/1":
        raise AbRefused("restore_unproven",
                        "the take's record is not one this gate wrote: %s" % named)
    if not _same(data.get("path") or "", path):
        raise AbRefused("restore_unproven",
                        "the take's record names another state: %s"
                        % (data.get("path"),))
    if not _same(data.get("snapshot") or "", snapshot):
        raise AbRefused("restore_unproven",
                        "the take's record names another snapshot: %s"
                        % (data.get("snapshot"),))
    return data


def restore_state(folder, snapshot, repo=None,
                  record=None) -> Dict[str, Any]:
    """before_b: put the taken state back WITHOUT deleting anything (S4-O15).

    The folder A used is renamed whole to a new name beside it -- kept, never
    removed by this command -- and the snapshot is copied into a **new** empty
    folder at the old name. Nothing is unlinked, nothing is walked with a
    pattern over the live state, and no existing file is ever written into: a
    copy that finds a file already there verifies it and moves on (a retry after
    a crash), and refuses when it differs.

    Everything this needs is read and checked first: the take's record beside the
    run record, the snapshot against it, the state against its own identity. A
    rename that fails is a refusal and B does not start.
    """
    path, source = _keep(folder, snapshot, repo, require_state=False)
    taken = _record(record, path, source)
    wanted = dict(taken["files"])
    wanted_dirs = list(taken.get("dirs") or ())
    here, here_dirs = _scan(source, "the snapshot")
    here.pop(SHARED_MARKER, None)
    if here != wanted or here_dirs != wanted_dirs \
            or taken.get("taken") != _taken(wanted, wanted_dirs):
        apart = sorted(rel for rel in set(here) | set(wanted)
                       if here.get(rel) != wanted.get(rel))
        raise AbRefused("snapshot_changed",
                        "the snapshot no longer holds what the take recorded: %s"
                        % (", ".join(apart[:3]) or "its folders"))
    kept = path.with_name("%s.before-b-%s" % (path.name,
                                              str(taken.get("taken"))[:12]))
    if not kept.exists():
        try:
            os.rename(str(path), str(kept))
        except OSError as exc:
            raise AbRefused(
                "restore_failed",
                "the used state cannot be set aside, so B does not start: %s"
                % (exc,)) from None
    # from here the state path is a NEW folder (or one a crash left half made):
    # nothing that already exists is written into
    try:
        if not path.exists():
            path.mkdir()
        for rel in wanted_dirs:
            (path / rel).mkdir(parents=True, exist_ok=True)
        for rel in sorted(wanted):
            destination = path / rel
            destination.parent.mkdir(parents=True, exist_ok=True)
            if destination.exists():
                if destination.is_file() and sha256_file(destination) == wanted[rel]:
                    continue
                raise AbRefused(
                    "restore_failed",
                    "the new state already holds %s and it is not the snapshot's"
                    % (rel,))
            with open(destination, "xb") as handle:
                handle.write((source / rel).read_bytes())
    except AbRefused:
        raise
    except OSError as exc:
        raise AbRefused("restore_failed",
                        "the restore broke off: %s" % exc) from None
    put_back, put_dirs = _scan(path, "the state")
    if put_back != wanted or put_dirs != wanted_dirs:
        apart = sorted(rel for rel in set(put_back) | set(wanted)
                       if put_back.get(rel) != wanted.get(rel))
        raise AbRefused("restore_failed",
                        "the state put back differs at %s"
                        % (", ".join(apart[:3]) or "its folders"))
    answer = {"path": str(_plain(path)), "files": put_back, "dirs": put_dirs,
              "taken": str(taken.get("taken")), "kept": str(_plain(kept))}
    if record is not None:
        Path(str(record) + ".restored").write_text(
            json.dumps(answer, indent=1), encoding="utf-8")
        # the copy that travels with the snapshot, for a downloaded artifact
        Path(str(source) + ".restored.json").write_text(
            json.dumps(answer, indent=1), encoding="utf-8")
    return answer


def restored_record(snapshot, path, record=None) -> Dict[str, Any]:
    """What before_b put back for this snapshot, or a refusal by name (collect)."""
    source = _plain(snapshot)
    named = Path(str(record) + ".restored") if record is not None else None
    if named is None or not named.is_file():
        travel = Path(str(source) + ".restored.json")
        if travel.is_file():
            named = travel
        else:
            raise AbRefused("restore_failed",
                            "no restore was recorded beside the run record for %s"
                            % source)
    try:
        answer = json.loads(named.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        raise AbRefused("restore_failed", "the restore's record cannot be read")
    if not isinstance(answer, dict) or not _same(answer.get("path") or "", path) \
            or not isinstance(answer.get("files"), dict):
        raise AbRefused("restore_failed", "the restore's record names another folder")
    # a downloaded artifact re-homes the run records, so the take's copy that
    # travelled with the snapshot is what a collect can still read; the restore
    # itself required the copy beside the run record (S4-O15 B-4)
    try:
        taken = _record(record, path, source)
    except AbRefused:
        travel = Path(str(source) + ".take.json")
        if not travel.is_file():
            raise
        try:
            taken = json.loads(travel.read_text(encoding="utf-8-sig"))
        except (OSError, ValueError):
            raise AbRefused("restore_failed",
                            "the take's record cannot be read") from None
    if answer["files"] != taken["files"] \
            or list(answer.get("dirs") or ()) != list(taken.get("dirs") or ()):
        raise AbRefused("restore_failed", "the restore put back another state")
    here, here_dirs = _scan(Path(path), "the state")
    if here != answer["files"] or here_dirs != list(answer.get("dirs") or ()):
        raise AbRefused("restore_failed",
                        "the state has moved since it was put back")
    return answer


def dirs_under(folder) -> List[str]:
    """Every folder under a folder, by relative path, empty ones included (r81)."""
    base = Path(folder)
    if not base.is_dir():
        return []
    return sorted(one.relative_to(base).as_posix()
                  for one in base.rglob("*") if one.is_dir())


def files_under(folder) -> Dict[str, str]:
    """Every file under a folder, by relative path, with its sha256."""
    out: Dict[str, str] = {}
    base = Path(folder)
    if not base.is_dir():
        return out
    for path in sorted(base.rglob("*")):
        if path.is_file():
            out[path.relative_to(base).as_posix()] = sha256_file(path)
    return out


def plant(arm: Dict[str, Any], outputs: Sequence[str], work: Path,
          compare) -> Tuple[bool, List[str]]:
    """One real copy of A's outputs; each path changed in turn must be named."""
    folder = Path(arm.get("folder") or "")
    paths = sorted(outputs)
    if not folder.is_dir() or not paths:
        return True, paths
    copy = work / "planted"
    shutil.copytree(folder, copy)
    untried: List[str] = []
    for rel in paths:
        target = copy / rel
        if not target.is_file():
            untried.append(rel)
            continue
        original = target.read_bytes()
        try:
            target.write_bytes(original + b"\nplanted\n")
            seen = compare({"outputs": arm.get("outputs") or {}},
                           {"outputs": files_under(copy)}, paths)
            if set(seen) != {rel}:
                untried.append(rel)
        finally:
            target.write_bytes(original)
    return (not untried), untried
