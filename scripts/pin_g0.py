#!/usr/bin/env python3
"""pin_g0 — the operator command that pins the owner's G0 manifest (AUT-2#2).

`design/HARNESS_V3_PLAN.md:162` (AUT-2, R20/R21): "your approval of the 12 step
scopes and the rulings of 7.1 are recorded by a manifest in the commit you push
at G0 … the manifest that counts is the one blob at the repo, ref and commit SHA,
with the pushing account, that the code host recorded for that push; it is pinned
in the G0 probe and S2 reads it again from the host". The importers that record
it exist and had no caller: this command is that caller, through
`gov/g0_pin.pin` (the ledger's `import_manifest` and the register's
`import_rulings`).

It reads the blob from the pinned commit of a checkout (the commit the code host
served), hashes each scope text the manifest names, and records the pin. It
refuses a branch name, a commit the checkout does not hold, and a blob one byte
away from its own hashes — the ledger's importer does the last.

CLI:
  python scripts/pin_g0.py --state <st> --repo <owner/name> --ref <ref> \
      --sha <40-hex> --root <a checkout holding that commit> [--db <control.db>]

A store whose pin is already recorded is answered `already_pinned` (exit 0); a
second import of the same blob is the ledger's own no-op.
"""
import argparse
import json
import os
import subprocess
import sys
from pathlib import Path

_HERE = Path(__file__).resolve().parent
_REPO = _HERE.parent
for _path in (str(_REPO / "core"), str(_REPO / "packages" / "arguspilot"),
              str(_REPO / "packages" / "arguspilot" / "gov")):
    if _path not in sys.path:
        sys.path.insert(0, _path)

import interfaces as ifc  # noqa: E402


class LocalHost:
    """The pinned commit's own blobs, from the checkout that holds it.

    The G0 probe reads the manifest from the code host at the pinned commit; an
    operator's command runs on a checkout of that same commit, so the blob read
    is `git show <sha>:<path>`: the commit's own bytes, never a working-tree
    copy. A path the commit does not hold is `not_found`, as the host's 404 is.
    """

    def __init__(self, root):
        self.root = str(Path(root).resolve())

    def _git(self, *args):
        done = subprocess.run(["git", "-C", self.root, *args],
                              capture_output=True, timeout=120)
        return done.returncode, done.stdout, done.stderr

    def read_blob(self, rev, path):
        code, out, err = self._git("show", "%s:%s" % (rev, path))
        if code != 0:
            exc = FileNotFoundError("%s at %s is not in the checkout: %s"
                                    % (path, rev,
                                       err.decode("utf-8", "replace").strip()))
            exc.not_found = True
            raise exc
        return out


def main(argv=None):
    parser = argparse.ArgumentParser(prog="pin_g0")
    parser.add_argument("--state", required=True)
    parser.add_argument("--repo", required=True)
    parser.add_argument("--ref", required=True)
    parser.add_argument("--sha", required=True)
    parser.add_argument("--root", default=str(_REPO))
    parser.add_argument("--db")
    args = parser.parse_args(argv)
    import grant_register
    import g0_pin
    import ledger as ledger_module
    import state_schema

    root = Path(args.state)
    db = Path(args.db) if args.db else root / "control.db"
    try:
        conn = state_schema.open_control(db, create=False)
    except Exception as exc:                     # noqa: BLE001 - one refusal
        print(json.dumps({"ok": False, "verb": "pin-g0",
                          "code": getattr(exc, "code", None) or "store_unreadable",
                          "detail": str(exc)}, sort_keys=True))
        return 2
    ledger = ledger_module.Ledger(conn=conn)
    register = grant_register.AuthorityRegister(ledger)
    try:
        record = g0_pin.pin(ledger, register, LocalHost(args.root),
                            args.repo, args.ref, args.sha)
    except g0_pin.PinRefused as exc:
        print(json.dumps({"ok": False, "verb": "pin-g0", "code": exc.code,
                          "detail": exc.detail}, sort_keys=True))
        return 2
    print(json.dumps({"ok": True, "verb": "pin-g0", "pin": record.get("pin"),
                      "revision": record.get("revision"),
                      "rulings": record.get("rulings")}, sort_keys=True))
    return 0


if __name__ == "__main__":
    sys.exit(main())
