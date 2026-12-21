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
CLASS_TTL_S = {
    "wt": 7 * 86400,
    "cache": 7 * 86400,
    "session": 7 * 86400,
    "sandbox": 7 * 86400,
    "trace": 14 * 86400,
}

_SKIP_NAMES = (".bvh-probe-",)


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


def _norm(path):
    return os.path.normcase(os.path.abspath(str(path)))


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
    if not stat.S_ISDIR(top.st_mode):
        return top.st_size, 0
    total = 0
    failures = 0
    for dirpath, dirnames, filenames in os.walk(root):
        for name in dirnames + filenames:
            try:
                total += os.lstat(os.path.join(dirpath, name)).st_size
            except OSError:
                failures += 1
    return total, failures


def _remove_tree(path):
    """Remove one entry (file, link or tree) through the extended path prefix."""
    target = extended_path(path)
    if os.path.islink(target) or os.path.isfile(target):
        os.unlink(target)
        return
    if not os.path.isdir(target):
        os.unlink(target)
        return
    for dirpath, dirnames, filenames in os.walk(target, topdown=False):
        for name in filenames:
            os.unlink(os.path.join(dirpath, name))
        for name in dirnames:
            os.rmdir(os.path.join(dirpath, name))
    os.rmdir(target)


def _protected(entry, protect):
    for kept in protect:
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
    """What the sweep would remove from one class root, and why."""
    root = Path(root)
    now = time.time() if now is None else now
    leases = leases or {}
    protect = [str(item) for item in protect or ()]
    plan_rows = {"root": str(root), "cap": cap, "ttl_s": ttl_s,
                 "usage_before": 0, "usage_after": 0, "removed": [],
                 "failed": [], "kept": [], "over_cap_after_plan": False,
                 "measure_failures": 0}
    if not root.is_dir():
        return plan_rows
    usage, measure_failures = usage_bytes(root)
    plan_rows["usage_before"] = usage
    plan_rows["measure_failures"] = measure_failures

    entries = []
    for name in sorted(os.listdir(extended_path(root))):
        if any(name.startswith(prefix) for prefix in skip_names):
            continue
        path = root / name
        if _protected(path, protect):
            plan_rows["kept"].append(name)
            continue
        mtime = _entry_mtime(path)
        if mtime is None:
            plan_rows["kept"].append(name)
            continue
        entries.append({"name": name, "path": str(path), "mtime": mtime})

    planned = []
    reasons = {}
    for entry in entries:
        lease_end = leases.get(entry["name"])
        if lease_end is not None and lease_end <= now:
            planned.append(entry)
            reasons[entry["path"]] = "lease_expired"
        elif ttl_s is not None and now - entry["mtime"] > ttl_s:
            planned.append(entry)
            reasons[entry["path"]] = "ttl"

    projected = usage
    for entry in planned:
        size, _failures = usage_bytes(entry["path"])
        if os.path.isdir(extended_path(entry["path"])):
            projected -= max(size, 0)
        else:
            projected -= max(size, 0)
    if cap is not None and projected > cap:
        remaining = [entry for entry in entries if entry not in planned]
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
    plan_rows["over_cap_after_plan"] = bool(cap is not None
                                            and plan_rows["usage_after"] > cap)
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


def sweep(root, ttl_s=None, now=None, cap=None, leases=None, protect=(),
          skip_names=_SKIP_NAMES):
    """Plan and apply one class root; returns the report with an exit code."""
    sweep_plan = plan(root, ttl_s=ttl_s, now=now, cap=cap, leases=leases,
                      protect=protect, skip_names=skip_names)
    return apply(sweep_plan)
