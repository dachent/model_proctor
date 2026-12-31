#!/usr/bin/env python3
"""pin_g0 — the operator command that pins the owner's G0 manifest (AUT-2#2).

`design/HARNESS_V3_PLAN.md:162` (AUT-2, R20/R21/R24): "your approval of the 12
step scopes and the rulings of 7.1 are recorded by a manifest in the commit you
push at G0 … the manifest that counts is the one blob at the repo, ref and commit
SHA, with the pushing account, that the code host recorded for that push; it is
pinned in the G0 probe and S2 reads it again from the host … S2 takes the first
commit on `main` that holds the manifest, from the host and not from a local
note". The importers that record it exist and had no caller: this command is
that caller, through `gov/g0_pin.pin` (the ledger's `import_manifest` and the
register's `import_rulings`).

The manifest and the twelve scope texts are read **from the code host**, through
the governor's own adapter (`gov/adapters.code_host`, built from the governor's
configuration): never from a local checkout, and no `GIT_DIR` is read. The pin
is the first commit on the protected base that holds `docs/g0/manifest.json`:
the configuration's own `code.default_branch`, `main` alone (`refs.declared`
reads one spelling of it, and refuses any other branch, tag or commit id by
name). A `--sha` that is not that commit is refused. When the host states the
pushing account it is recorded; when it does not, the pin says so
(`pusher_recorded`).

CLI:
  python scripts/pin_g0.py --state <st> --config <governor config> \
      --repo <owner/name> [--sha <40-hex>] [--db <control.db>]

A store whose pin is already recorded is answered `already_pinned` (exit 0); a
second import of the same blob is the ledger's own no-op. The store is written
under `state_service.init_lock`, as the other operator commands write it: a
governor that holds the store is not written beside.
"""
import argparse
import json
import re
import sys
from pathlib import Path

_HERE = Path(__file__).resolve().parent
_REPO = _HERE.parent
for _path in (str(_REPO / "core"), str(_REPO / "packages" / "arguspilot"),
              str(_REPO / "packages" / "arguspilot" / "gov"),
              str(_REPO / "packages" / "arguspilot" / "bar")):
    if _path not in sys.path:
        sys.path.insert(0, _path)

import interfaces as ifc  # noqa: E402

SHA = re.compile(r"^[0-9A-Fa-f]{40}$")
HOLDER = "pin-g0"


def _main_ref(config):
    """The protected base the pin is read from: `main`, never another branch.

    R24 (`design/HARNESS_V3_PLAN.md:162`): "S2 takes the first commit on `main`
    that holds the manifest". The configuration may spell its base in its own
    project (`code.default_branch`); the project is read where the adapters
    read it (`adapters.project_source`, AA-3), and `refs.declared` is the one
    place a base spelling is read, so `refs/heads/main` is still `main` and any
    other branch, tag or commit id is refused by name (`ref_unknown`).
    """
    import adapters
    import refs
    project = adapters.project_source(config)
    if isinstance(project, str) and project.strip():
        try:
            project = json.loads(Path(project).read_text(encoding="utf-8-sig"))
        except (OSError, ValueError) as exc:
            raise ifc.InterfaceRefused(
                "pin_g0", "base_ref", ifc.ADAPTER_UNKNOWN,
                "the configuration names a project file (%r) that cannot be "
                "read: %s: %s" % (project, type(exc).__name__, exc)) from None
    code = project.get("code") if isinstance(project, dict) else None
    stated = code.get("default_branch") if isinstance(code, dict) else None
    return refs.declared(str(stated or "main"), names=("main",), call="pin_g0")


def _answer(record, code=None, detail=""):
    body = {"ok": code is None, "verb": "pin-g0"}
    if code is not None:
        body["code"] = code
        body["detail"] = detail
    else:
        pin = record.get("pin") or {}
        body.update({"pin": pin, "revision": record.get("revision"),
                     "rulings": record.get("rulings"),
                     "pusher": pin.get("pusher"),
                     "pusher_recorded": pin.get("pusher_recorded")})
        if not pin.get("pusher"):
            body["detail"] = ("the host states no pushing account for this "
                              "commit; the pin records that it does not")
    print(json.dumps(body, sort_keys=True))
    return 0 if code is None else 2


def main(argv=None):
    parser = argparse.ArgumentParser(prog="pin_g0")
    parser.add_argument("--state", required=True)
    parser.add_argument("--config", required=True,
                        help="the governor's configuration (the adapter family)")
    parser.add_argument("--repo", required=True)
    parser.add_argument("--sha")
    parser.add_argument("--db")
    args = parser.parse_args(argv)
    import adapters
    import g0_pin
    import grant_register
    import ledger as ledger_module
    import state_schema
    import state_service

    root = Path(args.state)
    try:
        config = json.loads(Path(args.config).read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        return _answer(None, getattr(exc, "code", None) or ifc.ARGUMENT_MISSING,
                       "the governor's configuration cannot be read: %s: %s"
                       % (type(exc).__name__, exc))
    # M-9: the configuration's own store when --db names none (the governor
    # reads `db` the same way); the state root's control.db is the default.
    stated_db = config.get("db")
    db = Path(args.db) if args.db else (
        Path(str(stated_db))
        if isinstance(stated_db, str) and stated_db.strip()
        else root / "control.db")
    if args.sha:
        if SHA.match(args.sha) is None:
            return _answer(None, ifc.ARGUMENT_MISSING,
                           "%r is not a 40-hex commit sha; a branch name is not "
                           "a pin" % (args.sha,))
        args.sha = args.sha.lower()
    try:
        ref = _main_ref(config)
        with state_service.init_lock(root, HOLDER):
            host = adapters.code_host(config)
            repo = str(getattr(host, "repo", "") or "").strip()
            if not repo:
                return _answer(None, ifc.ADAPTER_UNKNOWN,
                               "the code host states no repository to pin")
            if args.repo.casefold() != repo.casefold():
                return _answer(None, ifc.SCHEMA_REFUSED,
                               "the pin names %r and the code host reads %r: a "
                               "pin is the blob at the host's own repository"
                               % (args.repo, repo))
            read = getattr(host, "first_commit_with_path", None)
            if not callable(read):
                return _answer(None, ifc.NOT_IMPLEMENTED,
                               "the code host cannot state the first commit "
                               "holding %s; the pin is not read from a local "
                               "checkout" % (g0_pin.MANIFEST,))
            try:
                first = read(ref, g0_pin.MANIFEST)
            except Exception as exc:           # noqa: BLE001 - one named refusal
                if getattr(exc, "not_found", False):
                    return _answer(None, ifc.KEY_LOOKUP_MISSING,
                                   "no commit on %r holds %s"
                                   % (ref, g0_pin.MANIFEST))
                return _answer(None, getattr(exc, "code", None)
                               or ifc.ADAPTER_UNKNOWN,
                               "%s: %s" % (type(exc).__name__,
                                           getattr(exc, "detail", None) or exc))
            if args.sha and args.sha != first.sha:
                return _answer(None, ifc.STALE_REVISION,
                               "%s is not the first commit on %r holding %s "
                               "(%s); the pin is that commit"
                               % (args.sha, ref, g0_pin.MANIFEST,
                                  first.sha))
            conn = state_schema.open_control(db, create=False)
            try:
                # M-7 (LED-1): a restored store's history is not the one the
                # outside world holds until `accept_restore` records the act.
                # The pin is a claim about that history, so it is refused, and
                # a marker that cannot be read is refused by its own code.
                import resume
                try:
                    marker = resume.restore_state(conn)
                except Exception as exc:       # noqa: BLE001 - one named refusal
                    return _answer(None, getattr(exc, "code", None)
                                   or ifc.SCHEMA_REFUSED,
                                   "the store's restore marker cannot be read: "
                                   "%s: %s" % (type(exc).__name__,
                                               getattr(exc, "detail", None)
                                               or exc))
                if marker.get("state") == "unaccepted":
                    return _answer(None, ifc.POLICY_REFUSED,
                                   "the store holds a restore that has not been "
                                   "accepted (%s): nothing is pinned into a "
                                   "restored history until accept_restore "
                                   "records the act" % (marker.get("drill"),))
                ledger = ledger_module.Ledger(conn=conn)
                register = grant_register.AuthorityRegister(ledger)
                record = g0_pin.pin(ledger, register, host, repo, ref,
                                    first.sha, pusher=first.pusher)
            finally:
                conn.close()
    except g0_pin.PinRefused as exc:
        return _answer(None, exc.code, exc.detail)
    except ifc.InterfaceRefused as exc:
        return _answer(None, exc.code, exc.detail)
    except Exception as exc:                   # noqa: BLE001 - one refusal
        return _answer(None, getattr(exc, "code", None) or ifc.ADAPTER_UNKNOWN,
                       "%s: %s" % (type(exc).__name__, exc))
    return _answer(record)


if __name__ == "__main__":
    sys.exit(main())
