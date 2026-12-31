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


def _no_link(one, name: str) -> None:
    """The folder this run builds or names may not be a link (S4-O23 H-5)."""
    if _is_link(Path(one)):
        _unsafe("%s is a link or a junction: %s" % (name, one))


def _record_place(record, path, snapshot) -> None:
    """The record stands apart from what it describes (S4-O23 H-5).

    A record inside the state travels with the folder A used, and a link at its
    name puts the proof where the collect will not look; both are refused before
    anything is taken or put back.
    """
    if record is None:
        return
    named = _plain(record)
    for one, name in ((path, "the state"), (snapshot, "the snapshot")):
        if not isinstance(one, str) or not one:
            continue
        plain = _plain(one)
        if _same(named, plain) or _inside(named, plain):
            _unsafe("the record of the take lies inside %s: %s" % (name, record))
    if _is_link(Path(record)):
        _unsafe("the record of the take is a link: %s" % (record,))


def _write_record(named, document, what: str) -> None:
    """A record is replaced whole: a crash never leaves half of one (S4-O23 U-2).

    The new bytes go to a sibling temp file and `os.replace` puts them in place, so
    a crash during the write leaves the record that was there before -- the staged
    one that a retry can still read -- and never a truncated file.
    """
    named = Path(named)
    temp = named.with_name(named.name + ".new")
    try:
        with open(temp, "w", encoding="utf-8") as handle:
            handle.write(json.dumps(document, indent=1))
        os.replace(str(temp), str(named))
    except OSError as exc:
        try:
            temp.unlink()
        except OSError:
            pass
        raise AbRefused("restore_failed",
                        "the %s cannot be recorded beside the run record: %s"
                        % (what, exc)) from None


def _record_name(snapshot) -> str:
    """The record's name: the case-folded path, never asking the disk (U-4).

    A downloaded artifact may spell the snapshot's parent in another case than the
    runner's volume; the name must be the same on both sides, so it is folded with
    `os.path.normcase` and no long-name or real-path lookup is made.
    """
    text = str(snapshot)
    if text.startswith("\\\\?\\UNC\\"):
        text = "\\\\" + text[8:]
    elif text.startswith("\\\\?\\"):
        text = text[4:]
    plain = os.path.normcase(os.path.abspath(text))
    return hashlib.sha256(plain.encode("utf-8")).hexdigest()[:12]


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
    record = Path(report).parent / ("ab-shared-state-%s.json"
                                    % _record_name(snapshot))
    _record_place(record, shared.get("path"), snapshot)
    return record


def _taken(files, dirs) -> str:
    """The digest of what was taken: every path with its hash, and the folders."""
    body = json.dumps({"files": files, "dirs": list(dirs)}, sort_keys=True)
    return hashlib.sha256(body.encode("utf-8")).hexdigest()


def _scan(folder: Path, name: str) -> Tuple[Dict[str, str], List[str]]:
    """(files with their hashes, folders), read without following any link.

    A folder that is not there is refused, never read as an empty one: an empty
    state and a missing snapshot are not the same fact (S4-O23 U-3).
    """
    if not folder.is_dir():
        _unsafe("%s is not there or is not a folder: %s" % (name, folder))
    files: Dict[str, str] = {}
    dirs: List[str] = []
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
    _record_place(record, path, target)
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
        try:
            record.parent.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            raise AbRefused(
                "restore_failed",
                "the take cannot be recorded beside the run record: %s"
                % (exc,)) from None
        _write_record(record, taken, "take")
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
    _record_place(record, path, snapshot)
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


RESTORE_SCHEMA = "bvh.ab.restore/1"
TOKEN_LENGTH = 12


def _token() -> str:
    """A name of this run's own for the folders beside the state (S4-O23 H-3)."""
    return hashlib.sha256(os.urandom(16)).hexdigest()[:TOKEN_LENGTH]


def _is_token(value) -> bool:
    return isinstance(value, str) and len(value) == TOKEN_LENGTH \
        and all(one in "0123456789abcdef" for one in value)


def _restore_file(record) -> Path:
    """The one restore record: beside the take's record, which is beside the runs."""
    return Path(str(record) + ".restored")


def _restore_doc(record, path):
    """The restore's record as it stands, or None when no attempt was recorded.

    An unreadable record is refused by name: where the last attempt stood cannot
    be known, so nothing is built over it (S4-O23 H-1, H-6).
    """
    named = _restore_file(record)
    if not named.is_file():
        return None
    try:
        data = json.loads(named.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        raise AbRefused("restore_failed",
                        "the restore's record cannot be read, so where it stood "
                        "cannot be known: %s" % named) from None
    if not isinstance(data, dict) or data.get("schema") != RESTORE_SCHEMA \
            or not isinstance(data.get("files"), dict):
        raise AbRefused("restore_failed",
                        "the restore's record is not one this gate wrote: %s" % named)
    if not _same(data.get("path") or "", path):
        raise AbRefused("restore_failed",
                        "the restore's record names another state: %s"
                        % (data.get("path"),))
    if data.get("stage") not in ("staged", "done"):
        raise AbRefused("restore_failed",
                        "the restore's record says %r, which is no stage this gate "
                        "writes: %s" % (data.get("stage"), named))
    if data.get("stage") == "staged" and (
            not _is_token(data.get("token"))
            or not isinstance(data.get("kept"), str)
            or not isinstance(data.get("new"), str)):
        raise AbRefused("restore_failed",
                        "the restore's record says it was staged but not where the "
                        "folders stood: %s" % named)
    return data


def _write_restore(record, answer) -> None:
    _write_record(_restore_file(record), answer, "restore")


def _free_token(path: Path) -> str:
    """A token whose two names are free; an existing name is never taken as ours."""
    for _try in range(8):
        token = _token()
        kept = path.with_name("%s.before-b-%s" % (path.name, token))
        new = path.with_name("%s.before-b-new-%s" % (path.name, token))
        if not kept.exists() and not new.exists() \
                and not _is_link(kept) and not _is_link(new):
            return token
    raise AbRefused("restore_failed",
                    "no free name beside the state can be found for the folders "
                    "this restore needs")


def _copy_fresh(source: Path, new: Path, wanted, wanted_dirs) -> None:
    """The snapshot copied whole into a new folder beside the state (S4-O23 H-4)."""
    for one in (new.parent, *new.parent.parents):
        _no_link(one, "the way to the new folder")
    try:
        os.mkdir(str(new))
    except OSError as exc:
        raise AbRefused("restore_failed",
                        "the new folder cannot be made beside the state: %s"
                        % (exc,)) from None
    _no_link(new, "the new folder")
    try:
        for rel in wanted_dirs:
            (new / rel).mkdir(parents=True, exist_ok=True)
        for rel in sorted(wanted):
            destination = new / rel
            destination.parent.mkdir(parents=True, exist_ok=True)
            with open(destination, "xb") as handle:
                handle.write((source / rel).read_bytes())
    except OSError as exc:
        raise AbRefused("restore_failed",
                        "the fresh copy broke off: %s" % (exc,)) from None


def _same_tree(here, here_dirs, wanted, wanted_dirs) -> bool:
    return here == wanted and here_dirs == wanted_dirs


def _finish(path: Path, kept: Path, taken, wanted, wanted_dirs,
            record) -> Dict[str, Any]:
    """The check before B, written into the record: the state is as it was."""
    _no_link(path, "the state")
    put_back, put_dirs = _scan(path, "the state")
    if not _same_tree(put_back, put_dirs, wanted, wanted_dirs):
        apart = sorted(rel for rel in set(put_back) | set(wanted)
                       if put_back.get(rel) != wanted.get(rel))
        raise AbRefused("restore_failed",
                        "the state put back differs at %s"
                        % (", ".join(apart[:3]) or "its folders"))
    answer = {"schema": RESTORE_SCHEMA, "stage": "done",
              "path": str(_plain(path)), "files": put_back, "dirs": put_dirs,
              "taken": str(taken.get("taken")),
              "kept": str(_plain(kept)) if kept.exists() else ""}
    _write_restore(record, answer)
    return {key: answer[key] for key in ("path", "files", "dirs", "taken", "kept")}


def _put_back_before(path: Path, done, wanted, wanted_dirs) -> Dict[str, Any]:
    """A restore already recorded: a retry must find the state as it left it."""
    _no_link(path, "the state")
    here, here_dirs = _scan(path, "the state")
    if not _same_tree(here, here_dirs, wanted, wanted_dirs):
        raise AbRefused("restore_failed",
                        "the state has moved since it was put back: %s" % (path,))
    return {key: done.get(key) for key in ("path", "files", "dirs", "taken", "kept")}


def restore_state(folder, snapshot, repo=None,
                  record=None) -> Dict[str, Any]:
    """before_b: put the taken state back WITHOUT deleting anything (S4-O23).

    The check "is the state as it was" is made here, before B runs, and its
    result is written into the one record beside the run records; after B only
    that record is judged, because B writes in the state (H-1).

    The used folder is set aside whole under a name this run owns -- a random
    part, noted in the record before the rename -- and the snapshot is copied
    into a fresh folder beside the state, checked whole, and only then renamed
    in: used away, new in (H-3, H-4). A retry reads the record and finds where
    the last attempt stood, so nothing is set aside twice and nothing is
    withdrawn; a state A deleted is simply rebuilt.
    """
    path, source = _keep(folder, snapshot, repo, require_state=False)
    taken = _record(record, path, source)
    wanted = dict(taken["files"])
    wanted_dirs = list(taken.get("dirs") or ())
    if taken.get("taken") != _taken(wanted, wanted_dirs):
        raise AbRefused("restore_unproven",
                        "the take's record does not hold its own digest: %s"
                        % (record,))
    if not source.is_dir():
        raise AbRefused("restore_unproven",
                        "the snapshot before_a took is not there: %s" % source)
    here, here_dirs = _scan(source, "the snapshot")
    here.pop(SHARED_MARKER, None)
    if not _same_tree(here, here_dirs, wanted, wanted_dirs):
        apart = sorted(rel for rel in set(here) | set(wanted)
                       if here.get(rel) != wanted.get(rel))
        raise AbRefused("snapshot_changed",
                        "the snapshot no longer holds what the take recorded: %s"
                        % (", ".join(apart[:3]) or "its folders"))
    prior = _restore_doc(record, path)
    if prior is not None and (
            prior.get("files") != wanted
            or list(prior.get("dirs") or ()) != wanted_dirs
            or str(prior.get("taken")) != str(taken.get("taken"))):
        raise AbRefused("restore_failed",
                        "the restore's record holds another take: %s"
                        % (_restore_file(record),))
    if prior is not None and prior.get("stage") == "done":
        if path.is_dir():
            return _put_back_before(path, prior, wanted, wanted_dirs)
        if path.exists():
            raise AbRefused("restore_failed",
                            "the state is not a folder since it was put back: %s"
                            % (path,))
        # a state that went missing after the restore is rebuilt, not read as
        # an empty one (S4-O23 U-3); the kept folder it named is kept
        prior = {"stage": "done", "kept": prior.get("kept")}
    if prior is not None and prior.get("stage") == "staged":
        token = prior["token"]
        kept = path.with_name("%s.before-b-%s" % (path.name, token))
        new = path.with_name("%s.before-b-new-%s" % (path.name, token))
    else:
        token = _free_token(path)
        kept = (Path(prior["kept"]) if prior is not None and prior.get("kept")
                else path.with_name("%s.before-b-%s" % (path.name, token)))
        new = path.with_name("%s.before-b-new-%s" % (path.name, token))
        # the name is noted before anything is renamed (H-3)
        _write_restore(record, {"schema": RESTORE_SCHEMA, "stage": "staged",
                                "token": token, "path": str(_plain(path)),
                                "files": wanted, "dirs": wanted_dirs,
                                "taken": str(taken.get("taken")),
                                "kept": str(_plain(kept)),
                                "new": str(_plain(new))})
    _no_link(kept, "the kept folder")
    _no_link(new, "the new folder")
    # a complete copy the last attempt renamed in is the restore itself; this
    # shortcut serves only a recorded retry (S4-O23 U-1)
    if prior is not None and not new.exists() and path.exists() \
            and not _is_link(path):
        in_place, in_dirs = _scan(path, "the state")
        if _same_tree(in_place, in_dirs, wanted, wanted_dirs):
            return _finish(path, kept, taken, wanted, wanted_dirs, record)
    # build (or rebuild) the fresh copy whole, then check it whole
    if new.exists():
        staged, staged_dirs = _scan(new, "the new state")
        if not _same_tree(staged, staged_dirs, wanted, wanted_dirs):
            # our own partial copy, named by the record: it is rebuilt from scratch
            try:
                shutil.rmtree(str(new))
            except OSError as exc:
                raise AbRefused("restore_failed",
                                "the partial copy cannot be cleared: %s"
                                % (exc,)) from None
    if not new.exists():
        _copy_fresh(source, new, wanted, wanted_dirs)
    fresh, fresh_dirs = _scan(new, "the new state")
    if not _same_tree(fresh, fresh_dirs, wanted, wanted_dirs):
        raise AbRefused("restore_failed",
                        "the fresh copy of the state is not the snapshot's")
    # used away, then new in; nothing is renamed twice
    if path.exists():
        if kept.exists():
            raise AbRefused("restore_failed",
                            "the state has been set aside and another folder "
                            "stands at its name: %s" % (path,))
        try:
            os.rename(str(path), str(kept))
        except OSError as exc:
            raise AbRefused(
                "restore_failed",
                "the used state cannot be set aside, so B does not start: %s"
                % (exc,)) from None
    try:
        os.rename(str(new), str(path))
    except OSError as exc:
        raise AbRefused(
            "restore_failed",
            "the fresh state cannot be put in place, so B does not start: %s"
            % (exc,)) from None
    return _finish(path, kept, taken, wanted, wanted_dirs, record)


def restored_record(snapshot, path, record=None) -> Dict[str, Any]:
    """What before_b put back for this snapshot, or a refusal by name (collect).

    The check that the state is as it was belongs before B and is written in the
    one record beside the runs; B may write in the state afterwards, so this
    reads that record only -- never the live folder (S4-O23 H-1). The copies
    that used to travel beside the snapshot are gone: a forged one proved a
    restore that never happened (H-2).
    """
    source = _plain(snapshot)
    if record is None:
        raise AbRefused("restore_failed",
                        "no restore record is named beside the run records, so no "
                        "restore can be shown")
    answer = _restore_doc(record, path)
    if answer is None:
        raise AbRefused("restore_failed",
                        "no restore was recorded beside the run record for %s"
                        % source)
    if answer.get("stage") != "done":
        raise AbRefused("restore_failed",
                        "the restore's record stopped before it was finished: %s"
                        % (_restore_file(record),))
    taken = _record(record, path, source)
    if answer.get("files") != taken["files"] \
            or list(answer.get("dirs") or ()) != list(taken.get("dirs") or ()) \
            or str(answer.get("taken")) != str(taken.get("taken")):
        raise AbRefused("restore_failed", "the restore put back another state")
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
