#!/usr/bin/env python3
"""ops — the OPS-1 command verbs, over the functions already built (R061, R109).

`arguspilot init/status/reconcile/next/doctor/pause/resume/cancel/export-evidence`
and `runproctor doctor/status` are readers and one writer, and every one of them
is a thin name over code that exists:

| verb | calls |
|---|---|
| `init` | `project_config.load`/`validate`, `state_schema.open_control`, `StateCommands.init` (the init lock) |
| `status`, `doctor` | `views.status` over `state_service.read_snapshot`; `doctor` adds the WAL size and the monitor figures, each with its reading time |
| `next` | `StateCommands.next_action` — the governor's own decision order, no second table |
| `reconcile` | `StateCommands.reconcile` — the board deviations, one per divergent ticket |
| `pause`, `resume`, `cancel` | `state_service.write_request` into the spool (the governor is the only applier) |
| `export-evidence` | the snapshot's own meta, the status answer and a sha256 of the bundle |

`next` returns exactly one legal action, or a named reason with no action; it
never returns two and never guesses past an unreadable store. A store that is
missing, half-written or of another schema is one typed refusal, never an empty
answer.

Stdlib only, Python 3.10.

CLI:
  python packages/arguspilot/ops.py status --state <state-root>
  python packages/arguspilot/ops.py next --state <state-root> --sid S-1 --tickets TIKE-1
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
import uuid
from datetime import datetime, timezone
from pathlib import Path

_REPO = Path(__file__).resolve().parents[2]
for _path in (str(_REPO / "core"), str(Path(__file__).resolve().parent)):
    if _path not in sys.path:
        sys.path.insert(0, _path)

import grant_register  # noqa: E402
import interfaces as ifc  # noqa: E402
import lease_store  # noqa: E402
import ledger as ledger_module  # noqa: E402
import project_config  # noqa: E402
import state_commands  # noqa: E402
import state_schema  # noqa: E402
import state_service  # noqa: E402
import views  # noqa: E402

INTERFACE = "Ops"
CONTROLS = ("ctl-s9-init-config",)
SCHEMA = "bvh.ops/1"
VERBS = ("init", "status", "reconcile", "next", "doctor", "pause", "resume",
         "cancel", "export-evidence")
READER_ROLE = "reader"
DEFAULT_SID = "ops"


class OpsRefused(RuntimeError):
    """One typed refusal; `code` names the rule that refused the verb."""

    def __init__(self, call, code, detail=None):
        self.call = call
        self.code = code
        self.detail = detail
        super().__init__("%s refused (%s): %s" % (call, code, detail or ""))


def _state(state_root):
    root = Path(state_root)
    if not root.is_dir():
        raise OpsRefused("open", "state_missing",
                         "%s is not a folder" % (root,))
    return root


def _commands(state_root, *, db_path=None, spool_root=None, ledger=None,
              **options):
    root = _state(state_root)
    db = Path(db_path) if db_path else root / "control.db"
    spool = Path(spool_root) if spool_root else root / "spool"
    spool.mkdir(parents=True, exist_ok=True)
    owned = ledger is None
    try:
        store = ledger or ledger_module.Ledger.open(db)
    except Exception as exc:                        # noqa: BLE001
        code = getattr(exc, "code", None) or "store_unreadable"
        raise OpsRefused("open", code,
                         "%s: %s" % (db, type(exc).__name__)) from None
    options.setdefault("register", grant_register.AuthorityRegister(store))
    leases = options.get("leases") or lease_store.LeaseStore(db)
    options["leases"] = leases
    commands = state_commands.StateCommands(
        db, spool, root, role=READER_ROLE, ledger=store, **options)
    return commands, store, owned, leases


def _request(verb, *, sid=DEFAULT_SID, tickets=(), ticket=None, payload=None,
             revision=0):
    if isinstance(revision, bool) or not isinstance(revision, int) \
            or revision < 0:
        raise OpsRefused(verb, "request_invalid",
                         "register_revision is a whole number")
    return ifc.StateRequest(
        request_id="ops-" + uuid.uuid4().hex[:12], sid=sid, verb=verb,
        register_revision=revision, ticket_key=ticket,
        payload=payload if payload is not None else {"tickets": list(tickets)},
        requested_at="")


def init(state_root, *, config_path=None, db_path=None, holder="ops-init",
         now=None):
    """Onboard from config (required): validate it, create the store, record it."""
    if config_path is None:
        raise OpsRefused("init", "config_required",
                         "OPS-1 init is onboarding from the config; no config, "
                         "no init")
    try:
        raw = Path(config_path).read_bytes()
        digest = hashlib.sha256(raw).hexdigest()
        config = project_config.validate(project_config.load(config_path))
    except Exception as exc:                        # noqa: BLE001
        code = getattr(exc, "code", None) or "config_invalid"
        raise OpsRefused("init", code, str(exc)) from None
    root = _state(state_root)
    target = root / "init.json"
    if target.exists():
        raise OpsRefused("init", "already_initialized",
                         "%s exists; a second init would overwrite the record "
                         "of the first" % (target,))
    db = Path(db_path) if db_path else root / "control.db"
    resumed = db.exists()
    db.parent.mkdir(parents=True, exist_ok=True)
    try:
        store = state_schema.open_control(db, create=True)
    except Exception as exc:                        # noqa: BLE001
        raise OpsRefused("init", "store_unreadable",
                         "%s: %s" % (db, type(exc).__name__)) from None
    commands, ledger, _owned, _leases = _commands(
        root, db_path=db, ledger=ledger_module.Ledger(conn=store))
    try:
        answer = commands.init(_request("init", payload={}))
    finally:
        commands.close()
        _leases.close()
        store.close()
    record = {"schema": SCHEMA, "verb": "init", "initialized": True,
              "resumed": bool(resumed),
              "holder": answer.get("holder"), "store": str(db),
              "config": str(config_path),
              "config_sha256": digest,
              "config_keys": sorted(config) if isinstance(config, dict) else [],
              "at": now or datetime.now(timezone.utc).isoformat()}
    target.write_text(json.dumps(record, indent=2, sort_keys=True) + "\n",
                      encoding="utf-8", newline="\n")
    return record


def status(state_root, *, now=None, db_path=None, spool_root=None):
    return views.status(state_root, now=now, db_path=db_path,
                        spool_root=spool_root)


def doctor(state_root, *, now=None, db_path=None, spool_root=None):
    """The status figures plus the evidence rows, each with its read time."""
    answer = views.status(state_root, now=now, db_path=db_path,
                          spool_root=spool_root)
    db = Path(db_path) if db_path else Path(state_root) / "control.db"
    rows = list(answer["rows"])
    try:
        bundle = views.evidence(state_root, db_path=db)
        rows.append({"name": "receipts", "label": "receipts on record",
                     "state": "OK", "value": len(bundle["receipts"]),
                     "at": None})
        rows.append({"name": "asks", "label": "asks on record", "state": "OK",
                     "value": len(bundle["asks"]), "at": None})
        rows.append({"name": "verdicts", "label": "verdicts on record",
                     "state": "OK", "value": len(bundle["verdicts"]),
                     "at": None})
    except views.ViewRefused as exc:
        rows.append({"name": "evidence", "label": "evidence rows",
                     "state": "UNREADABLE", "value": None,
                     "why": exc.detail, "at": None})
    return {"schema": SCHEMA, "verb": "doctor", "status": answer, "rows": rows}


def next_action(state_root, *, sid=DEFAULT_SID, tickets=(), db_path=None,
                revision=0, **options):
    """One legal action, from the governor's own decision order."""
    if not tickets:
        raise OpsRefused("next", "request_invalid",
                         "next names at least one ticket")
    commands, store, owned, leases = _commands(
        state_root, db_path=db_path, **options)
    try:
        return commands.next_action(_request("next", sid=sid,
                                             tickets=tickets,
                                             revision=revision))
    finally:
        commands.close()
        leases.close()
        if owned:
            store.close()


def reconcile(state_root, *, sid=DEFAULT_SID, tickets=(), db_path=None,
              revision=0, **options):
    """The board deviations, from the governor's own reconcile."""
    commands, store, owned, leases = _commands(
        state_root, db_path=db_path, **options)
    try:
        return commands.reconcile(_request("reconcile", sid=sid,
                                           tickets=tickets,
                                           revision=revision))
    finally:
        commands.close()
        leases.close()
        if owned:
            store.close()


def submit(state_root, verb, *, sid=DEFAULT_SID, scope=None, ticket=None,
           revision=0, spool_root=None):
    """pause, resume and cancel are spool requests; the governor applies them."""
    if verb not in ("pause", "resume", "cancel"):
        raise OpsRefused("submit", "request_invalid",
                         "%r is not a spool verb" % (verb,))
    root = _state(state_root)
    spool = Path(spool_root) if spool_root else root / "spool"
    payload = {"scope": scope} if scope else {}
    request = _request(verb, sid=sid, ticket=ticket, payload=payload,
                       revision=revision)
    path = state_service.write_request(spool, request)
    return {"schema": SCHEMA, "verb": verb, "queued": True,
            "request_id": request.request_id, "path": str(path)}


def export_evidence(state_root, *, out=None, now=None, db_path=None,
                    spool_root=None):
    """The ledger's own evidence rows plus the status, by id and hash."""
    root = _state(state_root)
    db = Path(db_path) if db_path else root / "control.db"
    answer = views.status(root, now=now, db_path=db,
                          spool_root=spool_root)
    try:
        ledger_rows = views.evidence(root, db_path=db)
    except views.ViewRefused as exc:
        raise OpsRefused("export-evidence", exc.code, exc.detail) from None
    bundle = {"schema": SCHEMA, "verb": "export-evidence", "at": now or "",
              "snapshot": {"state": answer.get("snapshot")},
              "status": answer, "evidence": ledger_rows}
    body = json.dumps(bundle, indent=2, sort_keys=True) + "\n"
    digest = hashlib.sha256(body.encode("utf-8")).hexdigest()
    target = Path(out) if out else root / "evidence.json"
    target.write_text(body, encoding="utf-8", newline="\n")
    return {"schema": SCHEMA, "verb": "export-evidence", "path": str(target),
            "sha256": digest}


def _tickets(value):
    if not value:
        return []
    return [one.strip() for one in str(value).split(",") if one.strip()]


def main(argv=None):
    parser = argparse.ArgumentParser(prog="ops")
    parser.add_argument("verb", choices=VERBS)
    parser.add_argument("--state", required=True)
    parser.add_argument("--db")
    parser.add_argument("--spool")
    parser.add_argument("--sid", default=DEFAULT_SID)
    parser.add_argument("--tickets", default="")
    parser.add_argument("--ticket")
    parser.add_argument("--scope")
    parser.add_argument("--config")
    parser.add_argument("--revision", type=int, default=0)
    parser.add_argument("--now")
    parser.add_argument("--out")
    args = parser.parse_args(argv)
    try:
        if args.verb == "init":
            answer = init(args.state, config_path=args.config, db_path=args.db,
                          now=args.now)
        elif args.verb == "status":
            answer = status(args.state, now=args.now, db_path=args.db,
                            spool_root=args.spool)
        elif args.verb == "doctor":
            answer = doctor(args.state, now=args.now, db_path=args.db,
                            spool_root=args.spool)
        elif args.verb == "next":
            answer = next_action(args.state, sid=args.sid,
                                 tickets=_tickets(args.tickets),
                                 db_path=args.db, revision=args.revision)
        elif args.verb == "reconcile":
            answer = reconcile(args.state, sid=args.sid,
                               tickets=_tickets(args.tickets),
                               db_path=args.db, revision=args.revision)
        elif args.verb == "export-evidence":
            answer = export_evidence(args.state, out=args.out, now=args.now,
                                     db_path=args.db, spool_root=args.spool)
        else:
            answer = submit(args.state, args.verb, sid=args.sid,
                            scope=args.scope, ticket=args.ticket,
                            revision=args.revision, spool_root=args.spool)
    except OpsRefused as exc:
        print(json.dumps({"ok": False, "code": exc.code, "verb": args.verb,
                          "detail": exc.detail}, sort_keys=True))
        return 1
    except Exception as exc:                        # noqa: BLE001
        code = getattr(exc, "code", None) or "ops_error"
        print(json.dumps({"ok": False, "code": code, "verb": args.verb,
                          "detail": "%s: %s" % (type(exc).__name__, exc)},
                         sort_keys=True))
        return 1
    answer["ok"] = True
    print(json.dumps(answer, sort_keys=True))
    return 0


if __name__ == "__main__":
    sys.exit(main())
