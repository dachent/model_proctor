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
    a folder the state holds could point anywhere and a restore would delete
    through it. This walks with `os.scandir` and `entry.is_symlink()`/lstat, so
    a link or a junction anywhere inside is found before anything is touched.
    """
    try:
        entries = list(os.scandir(str(one)))
    except OSError as exc:
        _unsafe("%s cannot be read, so it cannot be cleared: %s (%s)"
                % (name, one, exc))
    for entry in entries:
        here = Path(entry.path)
        if entry.is_symlink() or _is_link(here):
            _unsafe("%s holds a link or a junction: %s" % (name, here))
        if entry.is_dir(follow_symlinks=False):
            _walk_links(here, name)


def _guarded(path: Path, snapshot: Path, repo=None) -> None:
    """Every guard the shared state's folder needs, before anything is touched (AB-1#9).

    The state is a folder the run declares: absolute, a real directory, no link
    or junction on the way or INSIDE it (or the snapshot), not a drive root, not
    a home folder or a parent of one, not the repository or a parent of it, not
    the repository's own `.git`, and the snapshot outside it both ways. A step
    that cannot be read refuses: an unreadable path is not "no link".
    """
    for name, one in (("the state", path), ("the snapshot", snapshot)):
        if not one.is_absolute():
            _unsafe("%s is not an absolute path: %s" % (name, one))
        raw = Path(os.path.abspath(str(one)))
        if raw == Path(raw.anchor):
            _unsafe("%s is a drive root: %s" % (name, raw))
        home = Path.home()
        if raw == home or raw in home.parents:
            _unsafe("%s is a home folder or a parent of one: %s" % (name, raw))
        for step in (raw, *raw.parents):
            if _is_link(step):
                _unsafe("%s has a link or a junction on the way: %s" % (name, step))
    if not path.is_dir():
        _unsafe("the state is not a directory: %s" % path)
    if repo is not None:
        repo = Path(os.path.abspath(str(repo)))
        if path == repo or path in repo.parents:
            _unsafe("the state is the repository or a parent of it: %s" % path)
    for one, name in ((path, "the state"), (snapshot, "the snapshot")):
        if one.name.lower() in (".git", ".bvh") or ".git" in [
                part.lower() for part in one.parts]:
            _unsafe("%s is the repository's own bookkeeping: %s" % (name, one))
        if one.is_dir():
            _walk_links(one, name)
    if path in snapshot.parents or snapshot in path.parents or path == snapshot:
        _unsafe("the snapshot and the state hold one another: %s, %s"
                % (path, snapshot))


def _record_path(snapshot: Path) -> Path:
    """The restore's record, named by its snapshot: two snapshots never collide (r81)."""
    return snapshot.parent / (".bvh-restored-%s.json" % snapshot.name)


def take_state(folder, snapshot, repo=None) -> Dict[str, Any]:
    """before_a: take the declared state, with a marker saying what was taken."""
    path, target = Path(os.path.abspath(str(folder))), \
        Path(os.path.abspath(str(snapshot)))
    _guarded(path, target, repo)
    if target.exists():
        _unsafe("the snapshot is already there: %s" % target)
    stale = _record_path(target)
    if stale.exists():
        stale.unlink()          # a record of an earlier run does not survive a take
    shutil.copytree(path, target)
    marker = {"path": str(path), "files": files_under(target),
              "dirs": dirs_under(target)}
    (target / SHARED_MARKER).write_text(json.dumps(marker, indent=1),
                                        encoding="utf-8")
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


def restore_state(folder, snapshot, repo=None) -> Dict[str, Any]:
    """before_b: put the taken state back, whole, and answer what was put back.

    The snapshot is checked against its own marker BEFORE anything in the state
    is removed, so a snapshot that broke off refuses the restore and is left
    whole. A restore that breaks off leaves the snapshot and refuses B.
    """
    path, source = Path(os.path.abspath(str(folder))), \
        Path(os.path.abspath(str(snapshot)))
    _guarded(path, source, repo)
    marker = _marker(source)
    if marker.get("path") != str(path):
        raise AbRefused("restore_unproven",
                        "the snapshot was taken of another folder: %s" % marker.get("path"))
    wanted = dict(marker["files"])
    wanted_dirs = list(marker.get("dirs") or ())
    here = files_under(source)
    here.pop(SHARED_MARKER, None)
    if here != wanted or dirs_under(source) != wanted_dirs:
        apart = sorted(rel for rel in set(here) | set(wanted)
                       if here.get(rel) != wanted.get(rel))
        raise AbRefused("snapshot_changed",
                        "the snapshot no longer holds what it took: %s"
                        % (", ".join(apart[:3]) or "its folders"))
    try:
        for old in sorted(path.rglob("*"), reverse=True):
            if old.is_file() and old.relative_to(path).as_posix() not in wanted:
                old.unlink()
        for old in sorted(path.rglob("*"), reverse=True):
            # a folder A created (empty ones included) belongs to the state too
            if old.is_dir() and old.relative_to(path).as_posix() not in wanted_dirs:
                old.rmdir()
        for rel in wanted_dirs:
            (path / rel).mkdir(parents=True, exist_ok=True)
        for rel in sorted(wanted):
            destination = path / rel
            destination.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(source / rel, destination)
    except OSError as exc:
        raise AbRefused("restore_failed",
                        "the restore broke off: %s" % exc) from None
    put_back = files_under(path)
    if put_back != wanted or dirs_under(path) != wanted_dirs:
        apart = sorted(rel for rel in set(put_back) | set(wanted)
                       if put_back.get(rel) != wanted.get(rel))
        raise AbRefused("restore_failed",
                        "the state put back differs at %s"
                        % (", ".join(apart[:3]) or "its folders"))
    record = {"path": str(path), "files": put_back, "dirs": dirs_under(path)}
    _record_path(source).write_text(json.dumps(record, indent=1),
                                    encoding="utf-8")
    return record


def restored_record(snapshot, path) -> Dict[str, Any]:
    """What before_b put back for this snapshot, or a refusal by name (collect)."""
    source = Path(os.path.abspath(str(snapshot)))
    named = _record_path(source)
    if not named.is_file():
        raise AbRefused("restore_failed", "no restore was recorded for %s" % source)
    try:
        record = json.loads(named.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        raise AbRefused("restore_failed", "the restore's record cannot be read")
    if not isinstance(record, dict) or record.get("path") != str(path) \
            or not isinstance(record.get("files"), dict):
        raise AbRefused("restore_failed", "the restore's record names another folder")
    marker = _marker(source)
    if record["files"] != marker["files"] \
            or list(record.get("dirs") or ()) != list(marker.get("dirs") or ()):
        raise AbRefused("restore_failed", "the restore put back another state")
    return record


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
