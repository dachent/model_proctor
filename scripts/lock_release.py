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

CLI:
  python scripts/lock_release.py set --release <dir> [--principal <acct>]
  python scripts/lock_release.py remove --release <dir>
  python scripts/lock_release.py probe --path <path>

`set` prints a JSON record and exits 0 when the lock was applied AND a write was
refused, 2 when it was applied but not refused (a different context), 1 on an
error. Stdlib only, Windows, Python 3.10.
"""
import argparse
import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

ICACLS = os.path.join(os.environ.get("SystemRoot", r"C:\Windows"),
                      "System32", "icacls.exe")
# The well-known OWNER RIGHTS principal. Granting it full control is the
# 5.1 STO-1 case: deny must still win over the allow ACEs.
OWNER_RIGHTS_SID = "*S-1-3-4"

_APPLY_PS = r"""
$ErrorActionPreference = 'Stop'
$items = Get-Content -LiteralPath $env:BVH_LOCK_INPUT -Raw | ConvertFrom-Json
$out = @()
foreach ($it in $items) {
    $path = [string]$it.path
    $acl = Get-Acl -LiteralPath $path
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
    $out += [pscustomobject]@{ path = $path; deny = $has }
}
$out | ConvertTo-Json -Compress
"""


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


def _targets(release):
    release = Path(release)
    entries = [{"path": str(release), "kind": "dir"}]
    for path in sorted(release.rglob("*")):
        entries.append({"path": str(path),
                        "kind": "dir" if path.is_dir() else "file"})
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
    """Attempt one write at `path` (directory: create+delete; file: append)."""
    path = Path(path)
    record = {"target": str(path), "operation": "write", "write_attempted": True}
    try:
        if path.is_dir():
            probe = path / f".lock-probe-{os.getpid()}"
            try:
                probe.write_text("probe", encoding="utf-8")
                probe.unlink()
                record.update(outcome="possible", method="write+delete", detail="")
            except OSError as exc:
                record.update(outcome=_outcome_for(exc), method="write",
                              detail=f"{type(exc).__name__}: {exc}")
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
              "acl_applied": False, "detail": "", "targets": {}}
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
    record["acl_applied"] = bool(record["targets"]) and all(record["targets"].values())
    if not record["acl_applied"]:
        missed = [p for p, ok in record["targets"].items() if not ok]
        record["detail"] = f"the deny ACE was not read back on {len(missed)} target(s)"
    return record


def remove_lock(release, principal=None):
    """Remove the deny ACE from the directory and its files.

    The directory goes first: while its inheritable deny is in place some
    metadata reads on children are refused, so the walk would fail.
    """
    release = Path(release)
    principal = principal or current_principal()
    results = []
    if release.is_dir():
        results.append(_remove_one(release, principal))
        for target in sorted(release.rglob("*")):
            results.append(_remove_one(target, principal))
    else:
        results.append(_remove_one(release, principal))
    return results


def _remove_one(target, principal):
    run = _icacls(str(target), "/remove:d", principal)
    return {"target": str(target), "returncode": run.returncode}


def set_lock(release, principal=None):
    """Apply the lock and decide whether it counts as set (a write was refused)."""
    principal = principal or current_principal()
    applied = apply_lock(release, principal)
    record = dict(applied)
    record["probe"] = probe_write(release)
    owner_file = Path(release) / "owner-rights.txt"
    record["owner_probe"] = (probe_write(owner_file) if owner_file.is_file()
                             else {"outcome": "not_attempted", "write_attempted": False})
    refused = record["probe"]["outcome"] == "refused"
    record["set"] = bool(record["acl_applied"] and refused)
    if record["set"]:
        record["reason"] = ""
    elif not record["acl_applied"]:
        record["reason"] = "the deny ACE was not applied"
    else:
        record["reason"] = ("the write was not refused after the lock "
                            f"(probe outcome {record['probe']['outcome']}); "
                            "an elevated context bypasses the deny")
    return record


def main(argv=None):
    argv = sys.argv[1:] if argv is None else list(argv)
    parser = argparse.ArgumentParser(description="The governor release lock.")
    sub = parser.add_subparsers(dest="command", required=True)
    for name in ("set", "remove"):
        p = sub.add_parser(name)
        p.add_argument("--release", required=True, type=Path)
        p.add_argument("--principal", default=None)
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
        print(json.dumps({"removed": remove_lock(args.release, args.principal)}, indent=2))
        return 0
    record = set_lock(args.release, args.principal)
    print(json.dumps(record, indent=2))
    if not record["acl_applied"]:
        return 1
    return 0 if record["set"] else 2


if __name__ == "__main__":
    sys.exit(main())
