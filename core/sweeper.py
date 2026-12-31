#!/usr/bin/env python3
"""sweeper — the one cleanup path for the ephemeral storage classes (STO-1).

Plan 3.4 gives each ephemeral class a lifetime and a hard cap; nothing else
removes them ("cleanup only by the sweeper (TTL, lease, `\\\\?\\`), never
`rm -rf`"). This module is that sweeper:

  * **TTL** — an entry older than the class lifetime goes;
  * **lease** — an entry whose lease has ended goes, a live one is kept;
  * **cap** — a class over its hard cap is brought under it oldest-first; one
    that cannot be (everything left is protected) is reported, not hidden;
  * **protect** — a cited path, or anything under it, is never removed
    (STO-3: sweeps skip referenced paths).

Two things it refuses, because a sweep is the one operation that cannot be
undone: a root that is not one of the declared ephemeral class roots
(`paths`'s `wt`, `cache`, `sessions`, `sandbox`), a drive root, the user
profile, a cloud-synced folder, a folder that contains another declared root,
or one that lies in a declared area (state, custody, gov, spool, sessions,
backups, skills); and a *reparse point* — an NTFS junction or a symlink — which
is removed as the link it is, never followed (`os.path.islink` is False for a
junction, so the old walk deleted a sibling folder's files through it). A link
is never a protected prefix either: protecting one protects its own place, not
the folder it points at.

Long paths are the reason this is not `shutil.rmtree`: a worktree can be
nested past MAX_PATH, where the plain API fails with `FileNotFoundError` on a
path that exists. Every removal here goes through the extended-length prefix,
and an entry that still cannot be removed is a *failure* with a count and a
non-zero exit — the sweep never reports a deleted tree that is still there.

The sweeper measures and removes; it does not decide policy. The governor's
tick calls it with the caps from the plan (3.4) and the leases from the ledger.

Stdlib only, Python 3.10.
"""
import os
import stat
import time
from pathlib import Path

GB = 1024 ** 3

# Plan 3.4, D4 ephemeral and D3 trace: hard caps per class.
CLASS_CAPS = {
    "wt": 30 * GB,
    "cache": 5 * GB,
    "session": 5 * GB,
}

# Plan 3.4 lifetimes, in seconds.
#: D3 trace: a session's trace db, and the session folder that holds it.
_TRACE_TTL_S = 14 * 86400

CLASS_TTL_S = {
    "wt": 7 * 86400,
    "cache": 7 * 86400,
    "session": 7 * 86400,        # D4 ephemeral: sessions/<sid>/{tmp,logs,out}
    "sessions": _TRACE_TTL_S,    # D3: the folder holds its session's trace
    "sandbox": 7 * 86400,
    "trace": _TRACE_TTL_S,
}

_SKIP_NAMES = (".bvh-probe-",)

#: The sweep's own staging folder (the store's `TRASH_NAME`): no entry of any
#: class. It is never planned, kept or counted against a cap -- an entry moved
#: into it has already left its class, and moving the trash into itself fails
#: (S4-O32 Q-2).
TRASH_NAME = ".trash"

# Classes a sweep may touch: the ephemeral roots of plan 3.4, and no others.
SWEEPABLE_CLASSES = ("wt", "cache", "sessions", "sandbox")
_CLOUD_MARKERS = ("onedrive", "sharepoint", "dropbox", "icloud", "google drive")
_FILE_ATTRIBUTE_REPARSE_POINT = 0x400

#: The declared areas a class root must neither contain, lie in, nor be (STO-1,
#: AE-6). `paths` declares all but the backups folder, which is the governor's
#: own configuration (`backups.folder_of`); the sweep reads its
#: `BVH_PATH_BACKUPS` beside the table.
_DECLARED_AREAS = ("state", "custody", "gov", "spool", "sessions", "backups",
                   "skills")
_CONFIG_AREAS = ("backups",)


class SweepRefused(PermissionError):
    """A root the sweeper will not touch."""

    def __init__(self, root, reason):
        self.root = str(root)
        self.reason = reason
        super().__init__(f"sweep refused for {self.root}: {reason}")


def extended_path(path):
    """The Windows extended-length form of an absolute path, added once."""
    text = os.path.abspath(str(path))
    if os.name != "nt":
        return text
    if text.startswith("\\\\?\\"):
        return text
    if text.startswith("\\\\"):
        return "\\\\?\\UNC\\" + text[2:]
    return "\\\\?\\" + text


def path_key(path):
    """The one spelling of a path, for every comparison the sweep makes.

    The extended prefix is removed (`\\\\?\\UNC\\` folds back to `\\\\`), the
    longest existing prefix is resolved to its canonical spelling -- 8.3 names
    and links included -- and the key is case-folded with the Windows rule. So
    `C:\\w\\a`, `\\\\?\\C:\\w\\a`, `c:/w/a` and the short `C:\\LONGFO~1\\a` are
    one key. A string to compare, never one to create.
    """
    text = os.path.abspath(str(path))
    if text.startswith("\\\\?\\"):
        text = text[4:]
        if text[:4].upper() == "UNC\\":
            text = "\\\\" + text[4:]
    return os.path.normcase(os.path.realpath(text))


def _norm(path):
    return path_key(path)


def _literal_key(path):
    """A path's own spelling -- case folded, `\\\\?\\` folded, no link resolved.

    `path_key` resolves the longest existing prefix, which is right for asking
    whether two spellings are one declared root and wrong for a link: resolving
    it answers for the folder the link points at. A link's own place is this
    key, so a self-junction is never a prefix over its target's class (AE-4).
    """
    text = os.path.abspath(str(path))
    if text.startswith("\\\\?\\"):
        text = text[4:]
        if text[:4].upper() == "UNC\\":
            text = "\\\\" + text[4:]
    return os.path.normcase(text)


def is_reparse_point(path):
    """True for an NTFS junction, a symlink or any other reparse point.

    `os.path.islink` answers False for a junction, which is exactly how a walk
    used to descend into one and delete the files of the folder it pointed at.
    """
    try:
        info = os.lstat(extended_path(path))
    except OSError:
        return False
    return bool(getattr(info, "st_file_attributes", 0)
                & _FILE_ATTRIBUTE_REPARSE_POINT)


def _remove_link(path):
    """Remove the reparse point itself; the target is never touched."""
    try:
        os.rmdir(path)      # a directory junction or a directory symlink
    except OSError:
        os.unlink(path)     # a file symlink


def _within(child, root):
    child_s = _norm(child)
    root_s = _norm(root)
    return child_s == root_s or child_s.startswith(root_s + os.sep)


def usage_bytes(path):
    """Bytes for one entry or a tree, and how many entries could not be measured.

    An entry that cannot be measured is counted, never treated as zero: a cap
    decision on a partial measurement would be a guess.
    """
    root = extended_path(path)
    try:
        top = os.lstat(root)
    except OSError:
        return 0, 0
    if not stat.S_ISDIR(top.st_mode) or is_reparse_point(path):
        return top.st_size, 0
    total = 0
    failures = 0
    with os.scandir(root) as entries:
        children = list(entries)
    for entry in children:
        child = os.path.join(root, entry.name)
        try:
            if is_reparse_point(child):
                total += entry.stat(follow_symlinks=False).st_size
                continue
            if entry.is_dir(follow_symlinks=False):
                size, failed = usage_bytes(child)
                total += size
                failures += failed
                continue
            total += entry.stat(follow_symlinks=False).st_size
        except OSError:
            failures += 1
    return total, failures


def _remove_tree(path):
    """Remove one entry through the extended prefix; links are never followed."""
    target = extended_path(path)
    if is_reparse_point(path) or os.path.islink(target):
        _remove_link(target)
        return
    info = os.lstat(target)
    if not stat.S_ISDIR(info.st_mode):
        os.unlink(target)
        return
    with os.scandir(target) as entries:
        children = list(entries)
    for entry in children:
        child = os.path.join(target, entry.name)
        if is_reparse_point(child):
            _remove_link(child)
        elif entry.is_dir(follow_symlinks=False):
            _remove_tree(child)
        else:
            os.unlink(child)
    os.rmdir(target)


def _protected(entry, protect):
    for kept in protect:
        if is_reparse_point(kept):
            # a link is never a protected prefix: it protects only itself, by
            # its own spelling, and never the folder it points at (AE-4)
            if _literal_key(entry) == _literal_key(kept):
                return True
            continue
        if is_reparse_point(entry):
            # a link's own place under a protected folder is protected; its
            # target is not -- the comparison never resolves the link
            here, kept_at = _literal_key(entry), _literal_key(kept)
            if here == kept_at or here.startswith(
                    kept_at.rstrip(os.sep) + os.sep):
                return True
            continue
        if _within(entry, kept) or _within(kept, entry):
            return True
    return False


def _entry_mtime(path):
    try:
        return os.lstat(extended_path(path)).st_mtime
    except OSError:
        return None


def plan(root, ttl_s=None, now=None, cap=None, leases=None, protect=(),
         skip_names=_SKIP_NAMES):
    """What the sweep would remove from one class root, and why.

    The class root's own staging folder (`.trash`) is no entry: it is neither
    planned nor kept nor measured against the cap, because what it holds has
    already left the class (S4-O32 Q-2).
    """
    root = Path(root)
    now = time.time() if now is None else now
    leases = leases or {}
    protect = [str(item) for item in protect or ()]
    plan_rows = {"root": str(root), "cap": cap, "ttl_s": ttl_s,
                 "usage_before": 0, "usage_after": 0, "removed": [],
                 "failed": [], "kept": [], "over_cap_after_plan": False,
                 "measure_failures": 0, "cap_skipped": None}
    if not root.is_dir():
        return plan_rows

    entries = []
    usage, measure_failures = 0, 0
    for name in sorted(os.listdir(extended_path(root))):
        if name == TRASH_NAME:
            continue
        if any(name.startswith(prefix) for prefix in skip_names):
            continue
        path = root / name
        size, failed = usage_bytes(path)
        usage += max(size, 0)
        measure_failures += failed
        if _protected(path, protect):
            plan_rows["kept"].append(name)
            continue
        mtime = _entry_mtime(path)
        if mtime is None:
            plan_rows["kept"].append(name)
            continue
        entries.append({"name": name, "path": str(path), "mtime": mtime})
    plan_rows["usage_before"] = usage
    plan_rows["measure_failures"] = measure_failures

    def lease_end_of(entry):
        """The lease end the caller passed for this entry, or None.

        Names are matched the way Windows reads them; a caller that passed
        the row under its folder's own spelling meets the listing either way.
        """
        end = leases.get(entry["name"])
        if end is None:
            end = leases.get(os.path.normcase(entry["name"]))
        return end

    planned = []
    reasons = {}
    for entry in entries:
        lease_end = lease_end_of(entry)
        if lease_end is not None:
            if lease_end <= now:
                planned.append(entry)
                reasons[entry["path"]] = "lease_expired"
            # a live lease keeps the entry, and it is never a cap victim
            continue
        if ttl_s is not None and now - entry["mtime"] > ttl_s:
            planned.append(entry)
            reasons[entry["path"]] = "ttl"

    projected = usage
    for entry in planned:
        size, _failures = usage_bytes(entry["path"])
        projected -= max(size, 0)
    if cap is not None and measure_failures:
        # A cap decision on a partial measurement is a guess: report it and
        # make none (the TTL and lease removals above still stand).
        plan_rows["cap_skipped"] = "measure_failures"
    elif cap is not None and projected > cap:
        # A live lease protects its entry from the cap too: the sweep may not
        # take work a lease still holds, and the next unleased entry is evicted
        # instead of leaving the class over its cap (S4-O18 D-6).
        remaining = [entry for entry in entries
                     if entry not in planned and lease_end_of(entry) is None]
        remaining.sort(key=lambda item: item["mtime"])
        for entry in remaining:
            if projected <= cap:
                break
            size, _failures = usage_bytes(entry["path"])
            planned.append(entry)
            reasons[entry["path"]] = "over_cap"
            projected -= size

    for entry in planned:
        plan_rows["removed"].append({"path": entry["path"],
                                     "reason": reasons[entry["path"]]})
    for entry in entries:
        if entry["path"] not in reasons:
            plan_rows["kept"].append(entry["name"])
    plan_rows["usage_after"] = max(projected, 0)
    plan_rows["over_cap_after_plan"] = bool(
        cap is not None and plan_rows["cap_skipped"] is None
        and plan_rows["usage_after"] > cap)
    for row in plan_rows["removed"]:
        row["reparse_point"] = is_reparse_point(root / Path(row["path"]).name)
    return plan_rows


def apply(sweep_plan):
    """Remove what the plan names. One failure does not stop the others."""
    failures = list(sweep_plan.get("failed", []))
    for item in sweep_plan.get("removed", []):
        try:
            _remove_tree(item["path"])
        except OSError as exc:
            failures.append({"path": item["path"],
                             "error": f"{type(exc).__name__}: {exc}"})
    sweep_plan["failed"] = failures
    sweep_plan["exit_code"] = 1 if failures else 0
    return sweep_plan


def _paths_module():
    import importlib.util
    here = os.path.dirname(os.path.abspath(__file__))
    spec = importlib.util.spec_from_file_location(
        "_sweeper_paths", os.path.join(here, "paths.py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def assert_sweepable(root, environ=None, inside=None):
    """Refuse a root a sweep must not touch. Returns the given root.

    A sweep deletes; the classes it owns are the ephemeral ones plan 3.4 names.
    Everything else is a refusal, named: a root that is not one of
    `paths`'s `wt`, `cache`, `sessions`, `sandbox`; a drive root; the user
    profile; a cloud-synced folder; a folder that *contains* another declared
    root; and a folder that *lies in* one of the declared areas -- state,
    custody, gov, spool, sessions, backups and skills are asked both ways,
    because a class root at C:/Dev would hand the sweeper the governor's
    folders and a class root inside custody would hand it the custody (AE-6).
    Every one of those comparisons uses `path_key`, so an extended-path or
    short spelling of a root is the root it is (S4-O32 Q-3).

    With `inside` -- the class root a caller is sweeping -- `root` may also be
    a folder under it, reached through real folders only: every move asks this
    for the entry's own parent, so a parent swapped for a junction after the
    plan is refused (AE-1). A link is never a container: it is not counted as
    lying inside, and the guard never resolves one to say that it does.
    """
    root = Path(root)
    paths = _paths_module()
    env = os.environ if environ is None else environ
    table = paths.roots(env)
    for key in _CONFIG_AREAS:
        value = env.get("BVH_PATH_" + key.upper())
        if value:
            table[key] = Path(value)
    canon = path_key(root)
    declared = {key: path_key(table[key]) for key in SWEEPABLE_CLASSES}
    exact = any(canon == place for place in declared.values())
    if exact:
        # A root that is another declared root as well is ambiguous: pointing
        # `cache` at `custody` would make custody ephemeral (S4-O18 D-4).
        # Exactly one declared root may name this folder, and it is the class
        # root.
        aliases = sorted(key for key, place in table.items()
                         if path_key(place) == canon)
        if len(aliases) != 1:
            raise SweepRefused(root, "is_another_root:" + ",".join(aliases))
    elif inside is None:
        raise SweepRefused(root, "not_a_class_root")
    else:
        base = assert_sweepable(inside, environ)
        base_key = _literal_key(base)
        root_key = _literal_key(root)
        if root_key != base_key and not root_key.startswith(
                base_key.rstrip(os.sep) + os.sep):
            raise SweepRefused(root, "not_inside_the_class_root")
        relative = root_key[len(base_key.rstrip(os.sep)) + 1:]
        current = Path(base)
        for part in [one for one in relative.split(os.sep) if one]:
            current = current / part
            if is_reparse_point(current):
                raise SweepRefused(root, "a_link_in_the_parent_chain")
    if canon == path_key(os.path.splitdrive(canon)[0] + os.sep):
        raise SweepRefused(root, "drive_root")
    if canon == path_key(os.path.expanduser("~")):
        raise SweepRefused(root, "user_profile")
    for marker in _CLOUD_MARKERS:
        if marker in canon:
            raise SweepRefused(root, "cloud_synced")
    for key, place in table.items():
        if key == "harness_root":
            continue
        place_key = path_key(place)
        if place_key == canon:
            continue
        if place_key.startswith(canon.rstrip(os.sep) + os.sep):
            raise SweepRefused(root, f"contains_declared_root:{key}")
        if key in _DECLARED_AREAS and canon.startswith(
                place_key.rstrip(os.sep) + os.sep):
            raise SweepRefused(root, f"inside_declared_root:{key}")
    # The guard compares real paths (so a symlinked root cannot slip past it)
    # but the sweep works on the path it was given: rewriting it to the
    # realpath would also rewrite every report row and 8.3-vs-long names.
    return root


def sweep(root, ttl_s=None, now=None, cap=None, leases=None, protect=(),
          skip_names=_SKIP_NAMES):
    """Plan and apply one class root; returns the report with an exit code."""
    canon = assert_sweepable(root)
    sweep_plan = plan(canon, ttl_s=ttl_s, now=now, cap=cap, leases=leases,
                      protect=protect, skip_names=skip_names)
    return apply(sweep_plan)
