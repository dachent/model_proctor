#!/usr/bin/env python3
"""lock_release — the release lock: the one ACL of the plan (STO-1, plan 3.1).

The governor's release files (code, interpreter, venv) are locked by an ACL that
denies write, delete and rename to the login, on the files and their directory.
The governor's installer runs this in S7a; this module is written and tested
here, and S1a never applies it to a real release.

A lock counts as SET only when a write attempt was refused. Applying an ACL and
printing "locked" is exactly the failure mode this avoids (the same class as
install.py's old "ACL hardened" that left Authenticated Users writable).

Why the ACE is set through .NET instead of `icacls /deny (W,D)`: `W` is
FILE_GENERIC_WRITE, which includes SYNCHRONIZE, so denying it also blocks
reading the release and listing its directory -- the governor could not start.
The rights below name the write, attribute and delete bits without SYNCHRONIZE.
`DeleteSubdirectoriesAndFiles` on the directory is required because a delete
otherwise passes through the parent's delete-child right while the file itself
denies DELETE.

Every existing file gets its own deny ACE as well as the inherited one: an
inherited deny is ordered after an explicit allow on the same object, and
Windows stops at the first ACE that grants the access, so inheritance alone does
not beat a file that already carries full control (the 5.1 STO-1 case).

Limits, stated because they are the plan's (3.1): under one login the lock is a
guard against accidents and casual edits, not against the agent that owns the
files; it can reset the ACL with one command. A CI runner is elevated, and the
plan says a different result there is recorded, not failed.

Guard: `--release` must resolve to a directory strictly under `paths.get("gov")`
(an `install` root), never a drive or profile root. Children that are reparse
points (symlinks, junctions) are skipped: they are never walked into and never
Set-Acl'd, so a link cannot carry the lock into an ungoverned tree.

Removal is exact when the state from `set` is supplied (`--state`): the ACE this
script added may have merged with a pre-existing deny for the same login, so
`remove` re-adds every deny that existed before the lock and drops only this
script's rights. Without the state it removes only an ACE whose rights are
exactly this script's (a merged pre-existing rule cannot be separated).

CLI:
  python scripts/lock_release.py set --release <dir> [--principal <acct>]
  python scripts/lock_release.py remove --release <dir> [--state <set-record.json>]
  python scripts/lock_release.py probe --path <path>

`set` prints a JSON record and exits 0 when the lock was applied AND a write was
refused, 2 when it was applied but not refused (a different context), 1 on an
error. Stdlib only, Windows, Python 3.10.
"""
import argparse
import json
import os
import shutil
import stat as statmod
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
ICACLS = os.path.join(os.environ.get("SystemRoot", r"C:\Windows"),
                      "System32", "icacls.exe")
# The well-known OWNER RIGHTS principal. Granting it full control is the
# 5.1 STO-1 case: deny must still win over the allow ACEs.
OWNER_RIGHTS_SID = "*S-1-3-4"
#: How many allowed / untried paths a probe record names; the counts are whole.
PROBE_BOUND = 8
#: A probe that could not be made at all (a file another process holds for a
#: moment) is tried again this many times, this far apart, before it counts as
#: untried: a scanner's lock is not the owner giving a right back.
PROBE_RETRIES = 3
PROBE_PAUSE = 0.05

_APPLY_PS = r"""
$ErrorActionPreference = 'Stop'
$items = Get-Content -LiteralPath $env:BVH_LOCK_INPUT -Raw | ConvertFrom-Json
$out = @()
foreach ($it in $items) {
    $path = [string]$it.path
    $acl = Get-Acl -LiteralPath $path
    $prev = @()
    foreach ($ace in $acl.Access) {
        if ($ace.AccessControlType -ne 'Deny' -or $ace.IsInherited) { continue }
        $name = $null
        try { $name = $ace.IdentityReference.Translate([System.Security.Principal.NTAccount]).Value } catch { $name = $ace.IdentityReference.Value }
        if ($name -eq $env:BVH_LOCK_PRINCIPAL -or $ace.IdentityReference.Value -eq $env:BVH_LOCK_PRINCIPAL) {
            $prev += [pscustomobject]@{ rights = [int]$ace.FileSystemRights; inherit = [string]$ace.InheritanceFlags; propagate = [string]$ace.PropagationFlags }
        }
    }
    if ([string]$it.kind -eq 'dir') {
        $rights = 'WriteData, AppendData, WriteExtendedAttributes, WriteAttributes, Delete, DeleteSubdirectoriesAndFiles'
        $inherit = [System.Security.AccessControl.InheritanceFlags]'ContainerInherit, ObjectInherit'
    } else {
        $rights = 'WriteData, AppendData, WriteExtendedAttributes, WriteAttributes, Delete'
        $inherit = [System.Security.AccessControl.InheritanceFlags]::None
    }
    $rule = New-Object System.Security.AccessControl.FileSystemAccessRule(
        $env:BVH_LOCK_PRINCIPAL,
        [System.Security.AccessControl.FileSystemRights]$rights,
        $inherit,
        [System.Security.AccessControl.PropagationFlags]::None,
        [System.Security.AccessControl.AccessControlType]::Deny)
    $acl.AddAccessRule($rule)
    Set-Acl -LiteralPath $path -AclObject $acl
    $has = $false
    try {
        foreach ($ace in (Get-Acl -LiteralPath $path).Access) {
            if ($ace.AccessControlType -ne 'Deny') { continue }
            $name = $null
            try { $name = $ace.IdentityReference.Translate([System.Security.Principal.NTAccount]).Value } catch { $name = $ace.IdentityReference.Value }
            if ($name -eq $env:BVH_LOCK_PRINCIPAL -or $ace.IdentityReference.Value -eq $env:BVH_LOCK_PRINCIPAL) { $has = $true }
        }
    } catch { $has = $false }
    $out += [pscustomobject]@{ path = $path; deny = $has; prev = @($prev) }
}
$out | ConvertTo-Json -Compress -Depth 6
"""

_REMOVE_PS = r"""
$ErrorActionPreference = 'Stop'
$items = Get-Content -LiteralPath $env:BVH_LOCK_INPUT -Raw | ConvertFrom-Json
$out = @()
foreach ($it in $items) {
    $path = [string]$it.path
    $acl = Get-Acl -LiteralPath $path
    if ([string]$it.kind -eq 'dir') {
        $rights = 'WriteData, AppendData, WriteExtendedAttributes, WriteAttributes, Delete, DeleteSubdirectoriesAndFiles'
    } else {
        $rights = 'WriteData, AppendData, WriteExtendedAttributes, WriteAttributes, Delete'
    }
    $want = [int][System.Security.AccessControl.FileSystemRights]$rights
    $removed = 0
    $exact = [bool]$it.exact
    foreach ($ace in @($acl.Access)) {
        if ($ace.AccessControlType -ne 'Deny') { continue }
        if ($ace.IsInherited) { continue }
        $name = $null
        try { $name = $ace.IdentityReference.Translate([System.Security.Principal.NTAccount]).Value } catch { $name = $ace.IdentityReference.Value }
        $mine = ($name -eq $env:BVH_LOCK_PRINCIPAL -or $ace.IdentityReference.Value -eq $env:BVH_LOCK_PRINCIPAL)
        if (-not $mine) { continue }
        # Exact mode: the ACE this script added may have merged with a
        # pre-existing deny (same identity/type/qualifiers). Remove the merged
        # ACE and re-add every deny that existed before the lock, so a
        # pre-existing rule is preserved. Without state, remove only an ACE
        # whose rights are exactly the ones this script writes.
        if ($exact -or [int]$ace.FileSystemRights -eq $want) {
            $acl.RemoveAccessRuleSpecific($ace) | Out-Null
            $removed++
        }
    }
    if ($exact) {
        foreach ($p in @($it.prev)) {
            if ($null -eq $p) { continue }
            $rule = New-Object System.Security.AccessControl.FileSystemAccessRule(
                $env:BVH_LOCK_PRINCIPAL,
                [System.Security.AccessControl.FileSystemRights][int]$p.rights,
                [System.Security.AccessControl.InheritanceFlags][string]$p.inherit,
                [System.Security.AccessControl.PropagationFlags][string]$p.propagate,
                [System.Security.AccessControl.AccessControlType]::Deny)
            $acl.AddAccessRule($rule) | Out-Null
        }
    }
    Set-Acl -LiteralPath $path -AclObject $acl
    $left = 0
    foreach ($ace in (Get-Acl -LiteralPath $path).Access) { if ($ace.AccessControlType -eq 'Deny') { $left++ } }
    $out += [pscustomobject]@{ path = $path; removed = $removed; deny_left = $left }
}
$out | ConvertTo-Json -Compress -Depth 6
"""


def _paths():
    """core/paths.py — the one write-path source (STO-1)."""
    import importlib.util
    spec = importlib.util.spec_from_file_location("paths", ROOT / "core" / "paths.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _powershell():
    """pwsh 7 first: it carries Microsoft.PowerShell.Security built in."""
    found = shutil.which("pwsh")
    if found:
        return found
    return os.path.join(os.environ.get("SystemRoot", r"C:\Windows"), "System32",
                        "WindowsPowerShell", "v1.0", "powershell.exe")


def current_principal():
    """The login the ACL names: DOMAIN\\user (icacls accepts either form)."""
    domain = os.environ.get("USERDOMAIN", "")
    user = (os.environ.get("USERNAME") or os.environ.get("USER")
            or os.environ.get("LOGNAME") or "")
    if not user:
        import getpass
        user = getpass.getuser()
    return f"{domain}\\{user}" if domain else user


def _icacls(*args):
    return subprocess.run([ICACLS, *args], capture_output=True, text=True)


def _run_ps(script, items, principal):
    """Run one PowerShell pass over the item list; JSON in, stdout out."""
    handle, path = tempfile.mkstemp(prefix="lock-release-", suffix=".json")
    try:
        with os.fdopen(handle, "w", encoding="utf-8") as fh:
            json.dump(items, fh)
        env = dict(os.environ)
        env["BVH_LOCK_INPUT"] = path
        env["BVH_LOCK_PRINCIPAL"] = principal
        return subprocess.run([_powershell(), "-NoProfile", "-NonInteractive",
                               "-Command", script],
                              capture_output=True, text=True, env=env, timeout=900)
    finally:
        try:
            os.unlink(path)
        except OSError:
            pass


def _is_reparse(path):
    """True for a symlink or junction: never an ACL target."""
    try:
        st = os.lstat(str(path))
    except OSError:
        return False
    attributes = getattr(st, "st_file_attributes", 0)
    return bool(attributes & getattr(statmod, "FILE_ATTRIBUTE_REPARSE_POINT", 0))


def validate_release(release, environ=None):
    """None when `release` is a real directory under paths.get("gov"), else a code."""
    canon = Path(os.path.realpath(str(release)))
    raw = Path(str(release))
    if canon.anchor and canon == Path(canon.anchor):
        return "release_drive_root"
    home = Path(os.path.realpath(os.path.expanduser("~")))
    if canon == home:
        return "release_profile_root"
    gov = Path(os.path.realpath(str(_paths().get("gov", environ))))
    gov_s = os.path.normcase(str(gov))
    canon_s = os.path.normcase(str(canon))
    if canon_s == gov_s or not canon_s.startswith(gov_s + os.sep):
        return "release_outside_gov"
    if _is_reparse(raw):
        return "release_reparse_point"
    return None


def _targets(release):
    """The release directory and its real children; reparse points are skipped."""
    release = Path(release)
    entries = [{"path": str(release), "kind": "dir"}]
    for dirpath, dirnames, filenames in os.walk(str(release), followlinks=False):
        dirnames[:] = [d for d in dirnames if not _is_reparse(Path(dirpath) / d)]
        for name in dirnames:
            entries.append({"path": str(Path(dirpath) / name), "kind": "dir"})
        for name in filenames:
            path = Path(dirpath) / name
            if _is_reparse(path):
                continue
            entries.append({"path": str(path), "kind": "file"})
    return entries


def grant_full_control(path, principal=None):
    """Give the login and OWNER RIGHTS full control (the case deny must beat)."""
    principal = principal or current_principal()
    return _icacls(str(path), "/grant", f"{principal}:(F)",
                   "/grant", f"{OWNER_RIGHTS_SID}:(F)")


def _outcome_for(exc):
    if isinstance(exc, PermissionError):
        return "refused"
    if isinstance(exc, OSError) and getattr(exc, "errno", None) in (13, 5):
        return "refused"
    return "unknown"


def probe_write(path):
    """Attempt one write at `path` (directory: create; file: append).

    A successful write is `possible` immediately: the write is the answer. The
    cleanup delete is best effort and its refusal is recorded, not folded into
    the outcome (a refused delete is not a refused write).
    """
    path = Path(path)
    record = {"target": str(path), "operation": "write", "write_attempted": True}
    try:
        if path.is_dir():
            probe = path / f".lock-probe-{os.getpid()}"
            try:
                probe.write_text("probe", encoding="utf-8")
            except OSError as exc:
                record.update(outcome=_outcome_for(exc), method="write",
                              detail=f"{type(exc).__name__}: {exc}")
                return record
            record.update(outcome="possible", method="write",
                          detail="the write succeeded; the probe file could not be removed")
            try:
                probe.unlink()
                record.update(method="write+delete", detail="")
            except OSError as exc:
                record.update(detail="the write succeeded; the delete was refused: "
                                     f"{type(exc).__name__}: {exc}")
            return record
        with open(path, "a", encoding="utf-8"):
            pass
        record.update(outcome="possible", method="append", detail="")
    except OSError as exc:
        record.update(outcome=_outcome_for(exc),
                      method="append" if path.is_file() else "write",
                      detail=f"{type(exc).__name__}: {exc}")
    return record


def apply_lock(release, principal=None):
    """Apply the deny ACE to the directory and every file, then read it back."""
    release = Path(release)
    principal = principal or current_principal()
    record = {"release": str(release), "principal": principal,
              "acl_applied": False, "set": False, "detail": "", "targets": {}}
    error = validate_release(release)
    if error:
        record["error"] = error
        record["detail"] = "the release path is outside the governed tree"
        return record
    if not release.is_dir():
        record["detail"] = "release directory does not exist"
        return record

    entries = _targets(release)
    run = _run_ps(_APPLY_PS, entries, principal)
    if run.returncode != 0:
        record["detail"] = f"Set-Acl failed: {run.stdout} {run.stderr}".strip()
        return record

    try:
        rows = json.loads(run.stdout)
    except ValueError:
        record["detail"] = f"ACL read-back was not JSON: {run.stdout[:300]}"
        return record
    if isinstance(rows, dict):
        rows = [rows]
    record["targets"] = {row["path"]: bool(row["deny"]) for row in rows}
    record["previous"] = {row["path"]: row.get("prev") or [] for row in rows}
    record["acl_applied"] = bool(record["targets"]) and all(record["targets"].values())
    if not record["acl_applied"]:
        missed = [p for p, ok in record["targets"].items() if not ok]
        record["detail"] = f"the deny ACE was not read back on {len(missed)} target(s)"
    return record


def remove_lock(release, principal=None, previous=None):
    """Remove the deny ACE this script added, from the release tree.

    `previous` is the `previous` map returned by set_lock/apply_lock (the
    explicit deny ACEs that existed before the lock, per target). With it the
    removal is exact: the merged ACE is removed and every pre-existing deny is
    re-added. Without it, only an ACE whose rights are exactly this script's is
    removed, and a merged pre-existing rule cannot be separated -- the caller
    that locked should pass the state (the installer persists it).
    """
    release = Path(release)
    principal = principal or current_principal()
    error = validate_release(release)
    if error:
        return [{"error": error, "target": str(release)}]
    if not release.is_dir():
        return [{"error": "release_missing", "target": str(release)}]
    entries = _targets(release)
    if previous is not None:
        items = [{"path": entry["path"], "kind": entry["kind"], "exact": True,
                  "prev": previous.get(entry["path"], [])}
                 for entry in entries if entry["path"] in previous]
    else:
        items = [{"path": entry["path"], "kind": entry["kind"], "exact": False}
                 for entry in entries]
    run = _run_ps(_REMOVE_PS, items, principal)
    if run.returncode != 0:
        return [{"error": "remove_failed", "detail": (run.stdout + run.stderr).strip()}]
    try:
        rows = json.loads(run.stdout)
    except ValueError:
        return [{"error": "remove_not_json", "detail": run.stdout[:300]}]
    if isinstance(rows, dict):
        rows = [rows]
    return rows


def _owner_target(release, targets):
    """The file the OWNER RIGHTS try is made on, or None (66).

    A shipped file of the release itself: the manifest when there is one, else
    the first file the deny ACE was applied to. `probe_write` appends nothing,
    so the try leaves the file as it found it.
    """
    files = [path for path, ok in targets.items()
             if ok and os.path.isfile(path)]
    preferred = str(Path(release) / "release-manifest.json")
    if preferred in files:
        return preferred
    return files[0] if files else None


def probe_once(path):
    """One probe, tried again a few times while it cannot be made at all.

    A file another process holds for a moment (a virus scanner, a backup) answers
    neither refused nor allowed; a handful of tries inside a short limit decide
    it, so a held file is not reported as an untried one for ever (jc-7 r24).
    """
    record = probe_write(path)
    tries = 0
    while record.get("outcome") not in ("refused", "possible") \
            and tries < PROBE_RETRIES:
        tries += 1
        time.sleep(PROBE_PAUSE)
        record = probe_write(path)
    record["tries"] = 1 + tries
    return record


def probe_release(release, targets=None):
    """Every file and folder of the release, probed: the lock's ground truth.

    audit-jc6 (1): `apply_lock`'s read-back says the deny ACE was *written* on a
    path, not that a write is *refused* there, and one file with a right of its
    own can stay writable while the folder and the chosen file refuse. So the
    proof runs over the same set the lock was applied to -- every folder (a
    create and its removal) and every file (append nothing) -- and its record
    names the first paths that were **allowed** and the first that could not be
    tried, with the full counts behind both lists (`PROBE_BOUND` keeps the list
    short; the count is the whole truth).
    """
    entries = _targets(Path(release)) if targets is None else [
        {"path": path, "kind": "file" if os.path.isfile(path) else "dir"}
        for path in targets]
    record = {"probed": 0, "refused": 0, "allowed": [], "allowed_count": 0,
              "untried": [], "untried_count": 0, "folders": 0, "files": 0,
              "bound": PROBE_BOUND}
    for entry in entries:
        answer = probe_once(entry["path"])
        outcome = answer["outcome"]
        record["probed"] += 1
        record["folders" if entry["kind"] == "dir" else "files"] += 1
        if outcome == "refused":
            record["refused"] += 1
        elif outcome == "possible":
            record["allowed_count"] += 1
            if len(record["allowed"]) < PROBE_BOUND:
                record["allowed"].append(entry["path"])
        else:
            record["untried_count"] += 1
            if len(record["untried"]) < PROBE_BOUND:
                record["untried"].append({"path": entry["path"],
                                          "outcome": outcome,
                                          "tries": answer.get("tries", 1)})
    return record


def probe_lock(release, targets=None):
    """The lock as the ACLs stand **now**: the root, the owner's file, every entry.

    One proof for both moments: `set_lock` runs it right after applying the ACEs,
    and `gov/install_release.readiness` runs it again at every start (jc-7 (1)):
    the stored record is history, and an ACL grant on one file leaves every
    manifest hash matching, so only a fresh probe sees the right that came back.
    """
    release = Path(release)
    record = {"release": str(release), "acl_applied": True}
    record["probe"] = probe_once(release)
    if targets is None:
        targets = {entry["path"]: True for entry in _targets(release)}
    owner_file = _owner_target(release, targets)
    record["owner_probe"] = (probe_once(owner_file) if owner_file is not None
                             else {"outcome": "not_attempted",
                                   "write_attempted": False,
                                   "detail": "the release holds no file to "
                                             "probe as the owner"})
    record["entries"] = probe_release(release, list(targets))
    return record


def decide_lock(record):
    """Is this lock set? Every probed folder and file refused, none untried.

    The root folder and every entry of the release must have been refused, at
    least one file must have been probed (an empty release proves nothing about a
    file and stays unlocked), and nothing may be untried: an allowed or an
    untried write is "not set", never a pass.

    The owner's own try stays in the record as the plan's third proof, but it is
    not a term here (jc8, STO-1#6): the every-entry walk probes the very file the
    owner try picks, so any attack the owner try would see is seen by the walk
    first -- the term could only ever repeat it. What the owner try alone shows
    is nothing; what it still shows is *that* the try was made, in the record.
    """
    entries = record.get("entries") or {}
    probe = record.get("probe") or {}
    owner = record.get("owner_probe") or {}
    allowed = entries.get("allowed_count") or 0
    untried = entries.get("untried_count") or 0
    files = entries.get("files") or 0
    set_ = bool(record.get("acl_applied")
                and probe.get("outcome") == "refused"
                and files >= 1
                and allowed == 0 and untried == 0)
    record["set"] = set_
    if set_:
        record["reason"] = ""
        return record
    if not record.get("acl_applied"):
        record["reason"] = "the deny ACE was not applied"
    elif probe.get("outcome") != "refused":
        record["reason"] = ("the write was not refused after the lock "
                            f"(probe outcome {probe.get('outcome')}); "
                            "an elevated context bypasses the deny")
    elif not files:
        record["reason"] = ("the release holds no file, so no write on one was "
                            "proven; a folder alone is not a lock")
    elif allowed:
        record["reason"] = ("%d of %d file(s) and folder(s) still allowed a write, "
                            "the first: %s"
                            % (allowed, entries.get("probed") or 0,
                               ", ".join(entries.get("allowed") or [])))
    else:
        record["reason"] = ("%d file(s) or folder(s) could not be tried, so the "
                            "lock is not proven" % untried)
    return record


def set_lock(release, principal=None):
    """Apply the lock, probe **every** file and folder, and decide from that."""
    principal = principal or current_principal()
    applied = apply_lock(release, principal)
    record = dict(applied)
    if record.get("error"):
        record["reason"] = record["error"]
        return record
    probed = probe_lock(release)
    for key in ("probe", "owner_probe", "entries"):
        record[key] = probed[key]
    return decide_lock(record)


def main(argv=None):
    argv = sys.argv[1:] if argv is None else list(argv)
    parser = argparse.ArgumentParser(description="The governor release lock.")
    sub = parser.add_subparsers(dest="command", required=True)
    for name in ("set", "remove"):
        p = sub.add_parser(name)
        p.add_argument("--release", required=True, type=Path)
        p.add_argument("--principal", default=None)
        p.add_argument("--state", type=Path, default=None,
                       help="the `previous` map written by `set`; makes `remove` exact")
    probe = sub.add_parser("probe")
    probe.add_argument("--path", required=True, type=Path)
    args = parser.parse_args(argv)

    if os.name != "nt":
        print("lock_release: the release lock is a Windows ACL")
        return 1
    if args.command == "probe":
        print(json.dumps(probe_write(args.path), indent=2))
        return 0
    if args.command == "remove":
        previous = None
        if args.state:
            # `set` writes the whole record (release, acl_applied, previous, ...);
            # `remove` needs the `previous` map inside it. A bare map (an older
            # hand-written state) is still accepted. Without this the CLI passed
            # the record as the map, matched no path, and removed the merged ACE
            # without putting a pre-existing deny back (CARRY:18).
            try:
                body = json.loads(args.state.read_text(encoding="utf-8"))
            except (OSError, ValueError) as exc:
                print(json.dumps({"error": "state_unreadable",
                                  "detail": "%s: %s" % (type(exc).__name__, exc)},
                                 indent=2))
                return 1
            previous = (body.get("previous")
                        if isinstance(body, dict) and "previous" in body else body)
            if previous is not None and not isinstance(previous, dict):
                print(json.dumps({"error": "state_shape",
                                  "detail": "the state names no `previous` map "
                                            "(it is %r)" % (type(previous).__name__,)},
                                 indent=2))
                return 1
        rows = remove_lock(args.release, args.principal, previous)
        print(json.dumps({"removed": rows}, indent=2))
        return 1 if any(row.get("error") for row in rows) else 0
    record = set_lock(args.release, args.principal)
    print(json.dumps(record, indent=2))
    if record.get("error") or not record["acl_applied"]:
        return 1
    return 0 if record["set"] else 2


if __name__ == "__main__":
    sys.exit(main())
