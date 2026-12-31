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
| `relay`, `resolve` | the spool verbs of `gov/relay_verb.py`: a session's words, and the owner's comment that settles a conflict |
| `decide-grant`, `condition-met` | the spool acts of `gov/operator_verbs.py`: the owner's comment that settles a restore-held grant or meets a ruling's condition; a revocation too is the owner's later line (the operator's name is recorded as the asker) |
| `export-evidence` | the snapshot's own meta, the status answer and a sha256 of the bundle |
| `backup` | `gov/backups.hour` — the tick's own backup, taken now |
| `restore` | `state_service.init_lock` + `core/backup.restore` (its drill, its verify-after) |
| `accept-restore` | `core/anchor.accept_restored` over the withheld post the store itself recorded |
| `adopt` | `RemoteWriter.adopt` over an object the restore forgot (read by its key; nothing sent) |
| `settle` | `RemoteWriter.reconcile` over a **recorded** lookup — no live call, ever |

Three of those answer a question the store keeps for the operator. `restore` and
`backup` refuse while a governor holds the store (`init_lock`: a snapshot younger
than two ticks, or the lock file). `settle` settles an OUTCOME_UNKNOWN row only
from a recorded lookup file; with none, it refuses and says the governor's own
lookup is what settles it. `reconcile` says in its answer how many rows it did
not settle and why.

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
import re
import sqlite3
import sys
import uuid
from datetime import datetime, timezone
from pathlib import Path

_REPO = Path(__file__).resolve().parents[2]
for _path in (str(_REPO / "core"), str(Path(__file__).resolve().parent)):
    if _path not in sys.path:
        sys.path.insert(0, _path)

import grant_register  # noqa: E402
import paths as paths_module  # noqa: E402
import interfaces as ifc  # noqa: E402
import lease_store  # noqa: E402
import ledger as ledger_module  # noqa: E402
import project_config  # noqa: E402
import state_commands  # noqa: E402
import state_schema  # noqa: E402
import state_service  # noqa: E402
import views  # noqa: E402

import anchor as anchor_module  # noqa: E402
import backup as backup_module  # noqa: E402
import outbound_gate  # noqa: E402
import remote_writes  # noqa: E402
from gov import adapters as adapters_module  # noqa: E402
from gov import backups as backups_module  # noqa: E402
from gov import probes as probes_module  # noqa: E402

INTERFACE = "Ops"
CONTROLS = ("ctl-s9-init-config",)
SCHEMA = "bvh.ops/1"
VERBS = ("init", "status", "reconcile", "next", "doctor", "pause", "resume",
         "cancel", "watch", "relay", "resolve", "decide-grant",
         "condition-met", "export-evidence", "backup",
         "restore", "accept-restore", "adopt", "settle", "probes", "revision",
         "close-finding")
READER_ROLE = "reader"
DEFAULT_SID = "ops"
LOOKUP_SCHEMA = "bvh.lookup/1"
SETTLE_LANE = "ops-settle"
SETTLE_REPO = "ops/settle"
#: A figure whose absence is right by design, by name, with the reason. The
#: remote channels of 3.1 cannot be measured on this build: they print UNKNOWN
#: and `needs the test repository`, and that absence is the fact, not a hole.
MINT_KEY_NAME = "assignment.key"
REMOTE_CHANNELS = ("push", "tracker_transition", "spool_write",
                   "mutating_verb", "session_prompt")
DOCTOR_EXEMPT = {name: "needs the test repository (3.1)"
                 for name in REMOTE_CHANNELS}
#: L-4/L-7: the transport channels the harness never writes (a rule file, the
#: tools root, the user-global install locations) answer `not measured`. That
#: absence is the fact, not a hole: exempt by name AND by that answer, so a
#: channel that becomes UNREADABLE is still red.
NOT_MEASURED_TRANSPORTS = ("global-claude-md", "global-agents-md", "tools",
                           "pip-user-site", "npm-prefix")


def _not_measured(one):
    return (one.get("name") in NOT_MEASURED_TRANSPORTS
            and str(one.get("why") or "").startswith("not measured"))
#: LED-4#0 (r27): under one login the credential is the owner's own account and
#: the drift cannot attribute a keyless object — that state has a row of its own
#: (`owner_shared`) and is the only one exempt: stated, not checked. A permanent
#: UNKNOWN that kept the doctor red would be a page nobody can act on. The
#: `owner_account` row keeps its verdict — unconfigured, unreadable or a dead
#: channel stays red.
DOCTOR_EXEMPT["owner_shared"] = (
    "under one login the harness writes with the owner's own account: a keyless "
    "object cannot be told ours from the owner's, so this is stated, not checked")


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
    db = Path(db_path) if db_path else state_service.store_path(root)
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
    """Onboard from config (required): validate it, create the store, record it.

    The governor's mutex is taken **before** the store is created or opened
    (Y-7): a live governor's root is not given a store beside its own, even one
    an init would then refuse.
    """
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
    # §1's command names a state root that does not exist yet; onboarding makes
    # it (neon finding 5b). A path a file occupies is refused by name, never a
    # traceback, and nothing is written before this.
    target_root = Path(state_root)
    if not target_root.is_dir():
        try:
            target_root.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            raise OpsRefused("init", "state_missing",
                             "%s cannot be made a folder (%s)"
                             % (target_root, type(exc).__name__)) from None
    root = _state(state_root)
    target = root / "init.json"
    if target.exists():
        raise OpsRefused("init", "already_initialized",
                         "%s exists; a second init would overwrite the record "
                         "of the first" % (target,))
    db = Path(db_path) if db_path else root / "control.db"  # init creates it
    try:
        with state_service.init_lock(root, holder, now=now):
            db.parent.mkdir(parents=True, exist_ok=True)
            resumed = db.exists()
            try:
                store = state_schema.open_control(db, create=True)
            except Exception as exc:                # noqa: BLE001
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
                      "config_keys": (sorted(config)
                                      if isinstance(config, dict) else []),
                      "at": now or datetime.now(timezone.utc).isoformat()}
            target.write_text(json.dumps(record, indent=2, sort_keys=True)
                              + "\n", encoding="utf-8", newline="\n")
    except ifc.InterfaceRefused as exc:
        raise OpsRefused("init", exc.code, exc.detail) from None
    return record


def status(state_root, *, now=None, db_path=None, spool_root=None):
    return views.status(state_root, now=now, db_path=db_path,
                        spool_root=spool_root)


def doctor(state_root, *, now=None, db_path=None, spool_root=None):
    """The status figures plus the evidence rows, each with its read time.

    `clean` is row 194's one word, and it is strict: every figure is `OK` — read,
    fresh, of the shape it should have. `NOT_RECORDED`, `UNKNOWN`, `STALE` and
    `UNREADABLE` are each not clean: a harness whose governor never ticked is not
    healthy, and a figure nobody records is a hole in the evidence. `DOCTOR_EXEMPT`
    is the only door: a figure whose absence is right by design, by name, with the
    reason, and it is printed rather than hidden.
    """
    answer = views.status(state_root, now=now, db_path=db_path,
                          spool_root=spool_root)
    db = Path(db_path) if db_path else state_service.store_path(Path(state_root))
    rows = list(answer["rows"])
    try:
        bundle = views.evidence(state_root, db_path=db)
        rows.append({"name": "receipts", "label": "receipts on record",
                     "state": "OK", "value": len(bundle["receipts"]),
                     "at": None, "module": "core/receipt_store.py",
                     "read_at": answer.get("read_at")})
        rows.append({"name": "asks", "label": "asks on record", "state": "OK",
                     "value": len(bundle["asks"]), "at": None,
                     "module": "core/state_commands.py",
                     "read_at": answer.get("read_at")})
        rows.append({"name": "verdicts", "label": "verdicts on record",
                     "state": "OK", "value": len(bundle["verdicts"]),
                     "at": None, "module": "packages/arguspilot/bar/evidence.py",
                     "read_at": answer.get("read_at")})
    except views.ViewRefused as exc:
        rows.append({"name": "evidence", "label": "evidence rows",
                     "state": "UNREADABLE", "value": None,
                     "why": exc.detail, "at": None,
                     "module": "core/receipt_store.py",
                     "read_at": answer.get("read_at")})
    key_root = paths_module.get("gov")
    key = Path(key_root) / MINT_KEY_NAME if key_root else None
    # PLN-4's limit, stated where the operator reads it: the signing key is a
    # file under the governor's root, and under one login every lane can read it,
    # so "a lane's own assignment refuses" rests on the key, not on a refusal.
    present = key is not None and key.is_file()
    rows.append({"name": "assignment_key", "label": "assignment signing key",
                 "state": "OK",
                 "value": ("under one login the key is readable: the mint's "
                            "limit, stated not refused") if present
                 else "no key yet; minted at the first start, readable under "
                      "one login (stated, not refused)",
                 "why": None, "at": None, "module": "gov/mint.py",
                 "step": "S7a", "read_at": answer.get("read_at")})
    not_clean = [{"name": one["name"], "state": one["state"],
                  "why": one.get("why"), "module": one.get("module")}
                 for one in rows
                 if one["state"] not in (views.OK,)
                 and one["name"] not in DOCTOR_EXEMPT
                 and not _not_measured(one)]
    unrecorded = [{"name": one["name"], "module": one.get("module"),
                   "step": one.get("step")} for one in rows
                  if one["state"] == views.NOT_RECORDED]
    exempt = [{"name": one["name"], "reason": DOCTOR_EXEMPT[one["name"]]}
              for one in rows if one["name"] in DOCTOR_EXEMPT]
    exempt.extend({"name": one["name"], "reason": one["why"]}
                  for one in rows if _not_measured(one))
    return {"schema": SCHEMA, "verb": "doctor", "status": answer, "rows": rows,
            "clean": not not_clean, "not_clean": not_clean,
            "not_recorded": unrecorded, "exempt": exempt,
            "reread": answer.get("reread"),
            "read_at": answer.get("read_at")}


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
              revision=0, lookup=None, **options):
    """The board deviations, from the governor's own reconcile.

    A remote row is settled only from a lookup, and a lookup is either the
    governor's own (its tick) or a recorded one (`lookup`, see `settle`). Without
    one this answer says so: `not_settled` carries the count of open
    OUTCOME_UNKNOWN rows and the reason no lookup was asked for.
    """
    settle_options, settler = {}, None
    if lookup is not None:
        try:
            settler = _Settler(lookup, db_path=db_path, state_root=state_root)
        except (LookupRefused, state_schema.SchemaRefused) as exc:
            raise OpsRefused("reconcile", exc.code, exc.detail) from None
        settle_options = settler.options()
    commands, store, owned, leases = _commands(
        state_root, db_path=db_path, **dict(options, **settle_options))
    try:
        answer = commands.reconcile(_request("reconcile", sid=sid,
                                             tickets=tickets,
                                             revision=revision))
        open_rows = _open_outcome_unknown(store.connection())
    finally:
        commands.close()
        leases.close()
        if owned:
            store.close()
        if settler is not None:
            settler.close()
    if lookup is None:
        answer["not_settled"] = {
            "rows": open_rows,
            "why": ("reconcile reads the board; it settles no remote row "
                    "without a lookup. The governor's own lookup settles them "
                    "each tick; to settle one now, record what the code host "
                    "answered and run `settle --lookup <file>`")}
    return answer


def _open_outcome_unknown(conn):
    row = conn.execute("SELECT COUNT(*) FROM remote_write_intents "
                       "WHERE state='OUTCOME_UNKNOWN'").fetchone()
    return int(row[0]) if row is not None else 0


class LookupRefused(RuntimeError):
    """A recorded lookup that is not one: the refusal names what is wrong."""

    def __init__(self, code, detail=None):
        self.code = code
        self.detail = detail
        super().__init__("%s: %s" % (code, detail or ""))


def read_lookup(path):
    """A recorded lookup: what the tracker or the code host answered, and when.

    The shape is this module's (`bvh.lookup/1`): `objects` maps an intent key to
    one answer — `{"found": true, "remote_id", "kind", "body_hash"}`,
    `{"found": false}`, or `{"code": "<a refusal code>"}`; `comments` maps a
    ticket to the listing that was read; `tickets` maps a ticket to the state it
    read back. Every wrong shape is one refusal, never a traceback.
    """
    try:
        raw = Path(path).read_text(encoding="utf-8")
    except (OSError, UnicodeError) as exc:
        raise LookupRefused("lookup_unreadable",
                            "%s: %s" % (path, type(exc).__name__)) from None
    try:
        body = json.loads(raw)
    except ValueError:
        raise LookupRefused("lookup_unreadable",
                            "%s is not JSON" % (path,)) from None
    if not isinstance(body, dict) or body.get("schema") != LOOKUP_SCHEMA:
        raise LookupRefused(
            "lookup_shape",
            "a lookup is a JSON object with schema %r" % (LOOKUP_SCHEMA,))
    for name in ("objects", "comments", "tickets"):
        if not isinstance(body.get(name, {}), dict):
            raise LookupRefused("lookup_shape", "%s is an object" % (name,))
    return body


class _Recorded:
    """What one recorded lookup reads; a read-only adapter, and it says so."""

    def __init__(self, body):
        self._objects = body.get("objects") or {}
        self._comments = body.get("comments") or {}
        self._tickets = body.get("tickets") or {}

    def _object(self, key):
        answer = self._objects.get(key)
        if answer is None:
            return None
        if not isinstance(answer, dict):
            raise ifc.InterfaceRefused(
                "recorded", "lookup_by_key", ifc.ADAPTER_UNKNOWN,
                "the lookup's answer for %s is not an object" % (key,))
        return answer

    def lookup_by_key(self, intent_key):
        """Only a found object confirms; absence and silence never free the row.

        `RemoteWriter.settle` reads `KEY_LOOKUP_MISSING` as "not there", looks a
        second time (through this same file) and so agrees with itself; a row that
        said "absent" would then be free to be sent again, and a forgotten line in
        this file would be a duplicate write. So: a key the file holds no answer
        for is `adapter_unknown` (the row is untouched and named), and an answer
        of "found: false" is doubt with its own words — only the governor's own
        lookup frees a resend.
        """
        answer = self._object(intent_key)
        if answer is None:
            raise ifc.InterfaceRefused(
                "recorded", "lookup_by_key", ifc.ADAPTER_UNKNOWN,
                "the recorded lookup holds no answer for %s; the row is not "
                "settled" % (intent_key,))
        if answer.get("found") is False:
            raise ifc.InterfaceRefused(
                "recorded", "lookup_by_key", ifc.ADAPTER_UNKNOWN,
                "operator lookup says absent; only the governor's own lookup "
                "frees a resend")
        if answer.get("code"):
            raise ifc.InterfaceRefused(
                "recorded", "lookup_by_key", answer["code"],
                "the recorded lookup answered a refusal")
        return ifc.Found(key=str(answer.get("key") or intent_key),
                         remote_id=str(answer.get("remote_id") or ""),
                         kind=str(answer.get("kind") or ""),
                         body_hash=answer.get("body_hash"))

    def read_comments(self, key):
        if key not in self._comments:
            raise ifc.InterfaceRefused(
                "recorded", "read_comments", ifc.ADAPTER_UNKNOWN,
                "the recorded lookup holds no listing for %s" % (key,))
        rows = self._comments[key]
        if not isinstance(rows, list):
            raise ifc.InterfaceRefused(
                "recorded", "read_comments", ifc.ADAPTER_UNKNOWN,
                "the recorded listing of %s is not a list" % (key,))
        return [ifc.Comment(comment_id=str(one.get("comment_id") or ""),
                            author_id=str(one.get("author_id") or ""),
                            at=str(one.get("at") or ""),
                            body=one.get("body"),
                            key=one.get("key"))
                for one in rows if isinstance(one, dict)]

    def read_ticket(self, key):
        answer = self._tickets.get(key)
        if not isinstance(answer, dict):
            raise ifc.InterfaceRefused(
                "recorded", "read_ticket", ifc.ADAPTER_UNKNOWN,
                "the recorded lookup holds no ticket view for %s" % (key,))
        return ifc.TicketView(key=key, state=str(answer.get("state") or ""),
                              revision=int(answer.get("revision") or 0))

    def comment(self, *args, **kwargs):
        raise ifc.InterfaceRefused(
            "recorded", "comment", ifc.POLICY_REFUSED,
            "a recorded lookup cannot write: record the write's answer, then "
            "settle again")


class _Settler:
    """The writer, the gate and the recorded adapter, closed together."""

    def __init__(self, body, *, db_path=None, state_root=None):
        self.body = body if isinstance(body, dict) else read_lookup(body)
        root = Path(state_root)
        self.db = Path(db_path) if db_path else state_service.store_path(root)
        self.conn = state_schema.open_control(self.db, create=False)
        self.gate = outbound_gate.OutboundGate(conn=self.conn,
                                               lane=SETTLE_LANE, policy=None)
        self.writer = remote_writes.RemoteWriter(
            self.db, lane=SETTLE_LANE, policy=None, repo=SETTLE_REPO,
            gate=self.gate)
        self.adapter = self.gate.gated_tracker(_Recorded(self.body))

    def close(self):
        self.writer.close()
        self.conn.close()

    def options(self):
        return {"writer": self.writer, "adapter": self.adapter}


def probes(state_root, *, roots=None, out=None, now=None, stop="auto"):
    """AT-ISO's channels, each with plan 3.1's three statements (§3.1, R20/R21).

    The local channels are probed with `gov/probes.probe_all` — one direct write
    each, recorded as refused or possible, with what a one-word verdict hides:
    refused / deviation observable / attributable. The remote channels are
    `remote_statements()`: UNKNOWN, "needs the test repository", never healthy.
    The record is written where `doctor` reads it: `<state>/probes.json`, always,
    so the doctor's four local rows and this verb cannot disagree about a file.
    `out` keeps a second copy at the path the caller asked for; it never replaces
    the state root's own record. `status` and `doctor` show what the record holds.
    """
    root = _state(state_root)
    table = dict(roots or {})
    table.setdefault("state", str(root))
    for key in ("custody", "gov"):
        if key not in table:
            value = paths_module.get(key)
            if value:
                table[key] = str(value)
    try:
        answer = probes_module.probe_all(roots=table, stop=stop, at=now)
        channels = list(answer.get("channels") or [])
        # r49 (STO-1#2, #3, #4, #6): the reachable transports, probed by the one
        # function that tries them -- `core/paths.probe_channels`. One row per
        # transport with the three statements; nothing global is written. L-7:
        # the folders are the caller's roots (a custom `scratch` included), not
        # the process's own environment.
        overrides = {"BVH_PATH_" + str(key).upper(): str(value)
                     for key, value in table.items()}
        environ = dict(os.environ)
        environ.update(overrides)
        channels.extend(probes_module.transport_probes(environ=environ, at=now))
        channels.extend(probes_module.remote_statements(at=now))
    except (probes_module.ProbeRefused, ifc.InterfaceRefused) as exc:
        raise OpsRefused("probes", getattr(exc, "code", "probe_refused"),
                         getattr(exc, "detail", str(exc))) from None
    target = root / "probes.json"
    try:
        written = probes_module.write_record(channels, str(target.absolute()),
                                             at=now)
        copy = None
        if out:
            asked = Path(out).absolute()
            if asked != Path(written):
                copy = probes_module.write_record(channels, str(asked), at=now)
    except (probes_module.ProbeRefused, ifc.InterfaceRefused) as exc:
        raise OpsRefused("probes", getattr(exc, "code", "spool_unreadable"),
                         getattr(exc, "detail", str(exc))) from None
    rows = views.probe_rows(root)
    return {"schema": SCHEMA, "verb": "probes", "path": written,
            "copy": copy, "at": answer.get("at"), "rows": rows,
            "clean": all(one["state"] != views.UNREADABLE for one in rows)}


def _now_text():
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S")


def _verdict(body, key):
    """What the recorded file says about one key, in the operator's own words."""
    answer = (body.get("objects") or {}).get(key)
    if answer is None:
        return "no answer", ("the recorded lookup holds no answer for this key; "
                             "the row is not settled")
    if not isinstance(answer, dict):
        return "unreadable", "the recorded answer is not an object"
    if answer.get("found") is False:
        return "absent", ("operator lookup says absent; only the governor's own "
                          "lookup frees a resend")
    if answer.get("code"):
        return "refused", "the recorded lookup answered %s" % (answer["code"],)
    return "found", None


def settle(state_root, *, lookup=None, keys=(), db_path=None, holder="ops-settle"):
    """Settle OUTCOME_UNKNOWN rows from a recorded lookup; never from a live call.

    The governor settles these rows with its own lookup every tick. This verb is
    the way out when that lookup cannot be asked for: give it what the code host
    or the tracker answered (`--lookup`), and the same shipped settle path runs —
    one intent, one lookup, one row — while no governor holds the store.
    """
    root = _state(state_root)
    db = Path(db_path) if db_path else state_service.store_path(root)
    if not db.is_file():
        raise OpsRefused("settle", "store_missing", "%s is not there" % (db,))
    commands, store, owned, leases = _commands(root, db_path=db)
    try:
        open_rows = _open_outcome_unknown(store.connection())
    finally:
        commands.close()
        leases.close()
        if owned:
            store.close()
    if not open_rows:
        return {"schema": SCHEMA, "verb": "settle", "open": 0,
                "settled": [], "did": "nothing to settle"}
    if lookup is None:
        raise OpsRefused(
            "settle", "lookup_required",
            "%d OUTCOME_UNKNOWN row(s) are open; the governor's own lookup "
            "settles them each tick. To settle one now, record what the code "
            "host answered and give it as --lookup" % (open_rows,))
    try:
        body = read_lookup(lookup)
    except LookupRefused as exc:
        raise OpsRefused("settle", exc.code, exc.detail) from None
    try:
        with state_service.init_lock(root, holder):
            settler = _Settler(body, db_path=db, state_root=root)
            try:
                outcomes = settler.writer.reconcile(settler.adapter,
                                                    list(keys) or None)
            finally:
                settler.close()
            # the settle event is written inside the same exclusion: the
            # decision and its row are one act (Y-7)
            rows = []
            for one in outcomes:
                verdict, note = _verdict(body, one.intent.key)
                rows.append({"key": one.intent.key, "state": one.intent.state,
                             "why": one.why, "lookup": verdict, "note": note,
                             "frees_resend": False})
            try:
                digest = hashlib.sha256(Path(lookup).read_bytes()).hexdigest()
            except OSError as exc:
                raise OpsRefused("settle", "lookup_unreadable",
                                 "%s: %s" % (lookup,
                                             type(exc).__name__)) from None
            commands, store, owned, leases = _commands(root, db_path=db)
            try:
                still_open = _open_outcome_unknown(store.connection())
                conn = store.connection()
                with store.unit(conn):
                    store.append(conn, ifc.Event(
                        event_id="settle:%s:1" % digest[:16], kind="decision",
                        entity_type="settle", entity_id=digest[:16],
                        at=_now_text(),
                        payload={"by": "operator lookup",
                                 "lookup_sha256": digest,
                                 "settled": rows,
                                 "still_open": still_open}), 0)
            finally:
                commands.close()
                leases.close()
                if owned:
                    store.close()
    except ifc.InterfaceRefused as exc:
        raise OpsRefused("settle", exc.code, exc.detail) from None
    except remote_writes.RemoteWriteRefused as exc:
        raise OpsRefused("settle", exc.code, exc.detail) from None
    except state_schema.SchemaRefused as exc:
        raise OpsRefused("settle", exc.code, exc.detail) from None
    return {"schema": SCHEMA, "verb": "settle", "open": open_rows,
            "settled": rows, "still_open": still_open,
            "lookup": {"path": str(lookup), "sha256": digest,
                       "by": "operator lookup"}}


def _store_time(text):
    """The store's one spelling (`...Z`) from the ledger's (`...`, no offset)."""
    if isinstance(text, str) and re.match(r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d$",
                                          text.strip()):
        return text.strip() + "Z"
    return text


def backup_now(state_root, *, db_path=None, backups_dir=None, now=None,
               holder="ops-backup"):
    """Take the hourly backup now, through the tick's own decision (`hour`).

    It writes the store (its `backup` event), so it takes the governor's mutex:
    refused while a governor holds the root (Y-7).
    """
    root = _state(state_root)
    db = Path(db_path) if db_path else state_service.store_path(root)
    if not db.is_file():
        raise OpsRefused("backup", "store_missing", "%s is not there" % (db,))
    try:
        with state_service.init_lock(root, holder, now=now):
            try:
                store = ledger_module.Ledger.open(db)
            except Exception as exc:                    # noqa: BLE001
                raise OpsRefused("backup", getattr(exc, "code", None)
                                 or "store_unreadable", str(exc)) from None
            try:
                conn = store.connection()
                folder = Path(backups_dir) if backups_dir else db.parent / "backups"
                # a zero interval means every pass is due: that is what "now"
                # asks for
                answer = backups_module.hour(store, conn, folder, 0,
                                             at=_store_time(now))
            finally:
                store.close()
    except ifc.InterfaceRefused as exc:
        raise OpsRefused("backup", exc.code, exc.detail) from None
    if answer.get("state") == backups_module.REFUSED:
        raise OpsRefused("backup", answer.get("code") or "backup_failed",
                         answer.get("detail"))
    return {"schema": SCHEMA, "verb": "backup", "backup": answer}


def restore(state_root, *, backup, replace=False, drill_id=None, now=None,
            db_path=None, holder="ops-restore"):
    """Restore one backup over the store, with the drill and the verify-after.

    Refused while a governor holds the store (`init_lock`), and a damaged backup
    is refused before the store is touched: `core/backup.restore` checks the
    record, the hash, the chain, the count and the head, and refuses a non-empty
    `-wal` beside the backup.
    """
    root = _state(state_root)
    db = Path(db_path) if db_path else state_service.store_path(root)
    if backup is None:
        raise OpsRefused("restore", "argument_missing",
                         "a restore names the backup it writes")
    try:
        with state_service.init_lock(root, holder, now=now):
            record = backup_module.restore(Path(backup), db, at=now,
                                           replace=replace, drill_id=drill_id)
    except ifc.InterfaceRefused as exc:
        raise OpsRefused("restore", exc.code, exc.detail) from None
    except state_schema.SchemaRefused as exc:
        raise OpsRefused("restore", exc.code, exc.detail) from None
    return {"schema": SCHEMA, "verb": "restore", "drill": record._asdict(),
            "target": str(db)}


def _withheld_post(store):
    """The withheld post this store itself recorded, or a refusal naming why not."""
    conn = store.connection()
    row = conn.execute("SELECT id, events_seq, chain_head, note, at FROM anchors "
                       "WHERE state='withheld' ORDER BY rowid DESC LIMIT 1"
                       ).fetchone()
    if row is None:
        raise OpsRefused(
            "accept-restore", "anchor_missing",
            "the store records no withheld post; post the anchor after the "
            "restore (the governor does it each tick), then accept")
    page = conn.execute("SELECT payload FROM events WHERE entity_type='anchor' "
                        "AND entity_id=? AND kind='page' ORDER BY seq DESC "
                        "LIMIT 1", (row["id"],)).fetchone()
    try:
        body = json.loads(page["payload"] or "{}") if page is not None else {}
    except ValueError:
        body = {}
    if not isinstance(body.get("deviations"), list):
        raise OpsRefused(
            "accept-restore", "anchor_unreadable",
            "the withheld post %s carries no deviation list" % (row["id"],))
    return anchor_module.AnchorPost(
        state="withheld", anchor_id=row["id"], seq=int(body.get("seq")
                                                       or row["events_seq"] or 0),
        head=str(body.get("head") or row["chain_head"] or ""),
        detail=str(body.get("reason") or row["note"] or ""),
        deviations=tuple(tuple(one) for one in body["deviations"]))


def accept_restore(state_root, *, actor, reason, db_path=None, now=None,
                   holder="ops-accept-restore"):
    """Set a restored history aside: `anchor.accept_restored` over the store.

    It writes the store, so it takes the same lock a restore does: refused while
    a governor holds it. Under one Windows login the actor cannot be proven, so
    the event and this answer say **stated, not proven**, and the act writes one
    event for the governor to page once (`acceptance_unproven`).
    """
    root = _state(state_root)
    db = Path(db_path) if db_path else state_service.store_path(root)
    stated = "%s (stated, not proven)" % (actor,)
    try:
        with state_service.init_lock(root, holder, now=now):
            store = ledger_module.Ledger.open(db)
            try:
                withheld = _withheld_post(store)
                acceptance = anchor_module.accept_restored(
                    store, withheld, stated, reason, at=now)
                conn = store.connection()
                with store.unit(conn):
                    store.append(conn, ifc.Event(
                        event_id="acceptance_unproven:%s:1" % (acceptance,),
                        kind="page", entity_type="acceptance_unproven",
                        entity_id=str(acceptance), at=_now_text(),
                        payload={"acceptance": str(acceptance),
                                 "actor": actor,
                                 "why": "the actor is stated, not proven; the "
                                        "governor pages this once"}), 0)
            finally:
                store.close()
    except ifc.InterfaceRefused as exc:
        raise OpsRefused("accept-restore", exc.code, exc.detail) from None
    except state_schema.SchemaRefused as exc:
        raise OpsRefused("accept-restore", exc.code, exc.detail) from None
    return {"schema": SCHEMA, "verb": "accept-restore",
            "acceptance": str(acceptance), "actor": actor,
            "actor_proven": False,
            "why": ("under one login the actor cannot be proven; the event says "
                    "stated, not proven, and the governor pages it once")}


def _key_number(key):
    """The pull request a code-host key names, from its own grammar, or None.

    Two families on the host name their number in the key: the bar's approval
    (`bar.approval.KEY_SHAPE`) and its findings list (`bar.hosts.FINDINGS_KEY`).
    The number is the object's ticket, and the one the command must be given.
    """
    try:
        from bar import approval as approval_module
        from bar import hosts as hosts_module
    except Exception:                              # noqa: BLE001 - no grammar
        return None
    parsed = approval_module.parse_key(str(key or ""))
    if parsed is not None:
        return parsed.number
    hit = hosts_module.FINDINGS_KEY.match(str(key or ""))
    if hit is not None:
        return int(hit.group(1))
    return None


def adopt(state_root, *, config_path, key, ticket, actor, reason, db_path=None,
          now=None, holder="ops-adopt"):
    """Record an object a restore forgot, by its key, writing nothing remote.

    The act is the writer's own (`RemoteWriter.adopt`): it reads the object
    again by its key and refuses one that is not our account's, one the ticket
    does not list, one whose content hash was not read, two objects and a key
    that already has a row, and a store whose restore has not been accepted;
    one unit writes the intent and the result from what was read. It never
    sends. The store is written, so it takes the same lock a restore does:
    refused while a governor holds it.

    Only the adapter the key needs is built (`adapters.build(only=...)`): a
    tracker key builds no code host and no session host — an offline recovery
    does not wait for a desktop host — and a code-host key builds only the
    host. The repo is the first target's, or, in an install's config that names
    no targets, the project's `code.repo`; the page policy is the tick's own
    (`config["policy"]` first, then the first target's).
    """
    root = _state(state_root)
    db = Path(db_path) if db_path else state_service.store_path(root)
    if not config_path:
        raise OpsRefused("adopt", "config_required",
                         "an adoption builds the tick's tracker and policy from "
                         "the governor config (--config)")
    try:
        config = json.loads(Path(config_path).read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise OpsRefused("adopt", "config_invalid",
                         "%s: %s" % (config_path, type(exc).__name__)) from None
    if not isinstance(config, dict):
        raise OpsRefused("adopt", "config_invalid",
                         "%s is not a JSON object" % (config_path,))
    if not db.is_file():
        raise OpsRefused("adopt", "store_missing", "%s is not there" % (db,))
    # the tick's own two readings (`tick.Governor.repo`, `.page_policy`)
    targets = config.get("targets")
    first = targets[0] if isinstance(targets, (list, tuple)) and targets else None
    first = first if isinstance(first, dict) else {}
    policy = (config.get("policy") if config.get("policy") is not None
              else first.get("data_policy"))
    repo = first.get("repo")
    if not isinstance(repo, str) or not repo.strip():
        # an install's config names no targets: the project it names carries
        # the one repo (CFG-1), and its hash is checked by the same read
        block = config.get("adapters")
        block = block if isinstance(block, dict) else None
        try:
            project = adapters_module.read_project(config, block)[0]
        except adapters_module.AdapterRefused:
            project = None
        code = (project or {}).get("code")
        repo = (code or {}).get("repo") if isinstance(code, dict) else None
    if not isinstance(repo, str) or not repo.strip():
        raise OpsRefused("adopt", "argument_missing",
                         "neither the config's first target nor the project it "
                         "names carries a repo: the writer stands on one repo")
    side = remote_writes.side_of(key, remote_writes.kind_for_key(key) or "")
    if side == "code_host":
        named = _key_number(key)
        if named is not None and str(named) != str(ticket).strip():
            raise OpsRefused(
                "adopt", "request_invalid",
                "the key names pull request %d and --ticket names %r: they are "
                "not the same object, and nothing is adopted"
                % (named, ticket))
    stated = "%s (stated, not proven)" % (actor,)
    try:
        with state_service.init_lock(root, holder, now=now):
            store = ledger_module.Ledger.open(db)
            family = None
            try:
                conn = store.connection()
                family = adapters_module.build(config.get("adapters"),
                                               conn=conn, config=config,
                                               only=(side,))
                gate = outbound_gate.OutboundGate(conn=conn, lane="governor",
                                                  policy=policy)
                writer = remote_writes.RemoteWriter(
                    db, lane="governor", policy=policy, repo=repo.strip(),
                    gate=gate, owner_id="governor")
                try:
                    if side == "code_host":
                        adapter = gate.gated_code_host(family.code_host)
                    else:
                        adapter = gate.gated_tracker(family.tracker)
                    intent = writer.adopt(adapter, key, ticket, stated, reason)
                    result = writer.result(intent.intent_id)
                    # under one login the actor is stated, not proven: the one
                    # event the governor pages (as accept_restore's own does)
                    with store.unit(conn):
                        store.append(conn, ifc.Event(
                            event_id="adoption_unproven:%s:1" % intent.key,
                            kind="page", entity_type="adoption_unproven",
                            entity_id=intent.key, at=_now_text(),
                            payload={"intent": intent.intent_id,
                                     "key": intent.key,
                                     "ticket": intent.target,
                                     "kind": intent.kind, "actor": actor,
                                     "why": "the actor is stated, not proven; "
                                            "the governor pages this once"}), 0)
                finally:
                    writer.close()
            finally:
                if family is not None:
                    fake = getattr(family.session_host, "fake", None)
                    if fake is not None:
                        try:
                            fake.stop()
                        except Exception:          # noqa: BLE001 - closing anyway
                            pass
                store.close()
    except adapters_module.AdapterRefused as exc:
        raise OpsRefused("adopt", exc.code, exc.detail) from None
    except outbound_gate.OutboundGateRefused as exc:
        raise OpsRefused("adopt", exc.code, exc.reason) from None
    except remote_writes.RemoteWriteRefused as exc:
        raise OpsRefused("adopt", exc.code, exc.detail) from None
    except ifc.InterfaceRefused as exc:
        raise OpsRefused("adopt", exc.code, exc.detail) from None
    except state_schema.SchemaRefused as exc:
        raise OpsRefused("adopt", exc.code, exc.detail) from None
    return {"schema": SCHEMA, "verb": "adopt", "key": intent.key,
            "ticket": intent.target, "state": intent.state,
            "intent": intent.intent_id, "kind": intent.kind,
            "body_hash": intent.body_hash,
            "remote_id": getattr(result, "remote_id", None),
            "actor": actor, "actor_proven": False,
            "why": ("read again by its key and recorded; nothing was sent; the "
                    "actor is stated, not proven")}


def revision(state_root, *, ticket=None, db_path=None):
    """The register revision a spool request must carry, read from the ledger.

    `state_commands` refuses a request whose `register_revision` is behind the
    register (`stale_revision`), and a lane writing its own request has to read
    the number for its ticket: this is that read, as one shipped command, and it
    runs in the **lane's** process — so it opens the store through the reader's
    door (`mode=ro`, no migration, no WAL, no writer's lock) and writes nothing:
    the file and its `-wal` are the bytes they were.
    """
    if not isinstance(ticket, str) or not ticket.strip():
        raise OpsRefused("revision", "argument_missing",
                         "a revision is read for one ticket (--ticket)")
    root = _state(state_root)
    db = Path(db_path) if db_path else state_service.store_path(root)
    if not db.is_file():
        raise OpsRefused("revision", "store_unreadable",
                         "%s is not there" % (db,))
    try:
        conn = sqlite3.connect("file:%s?mode=ro" % (db.as_posix(),), uri=True)
    except sqlite3.Error as exc:                    # noqa: BLE001
        raise OpsRefused("revision", "store_unreadable",
                         "%s: %s" % (db, type(exc).__name__)) from None

    class _Reader:
        """The register's one requirement of its store: a connection."""

        def __init__(self, shared):
            self._shared = shared

        def connection(self):
            return self._shared

    try:
        value = int(grant_register.AuthorityRegister(_Reader(conn))
                    .revision(ticket))
    finally:
        conn.close()
    return {"schema": SCHEMA, "verb": "revision", "ticket": ticket,
            "register_revision": value, "door": "reader"}


SPOOL_VERBS = ("pause", "resume", "cancel", "relay", "resolve", "watch",
               "decide-grant", "condition-met")


def submit(state_root, verb, *, sid=DEFAULT_SID, scope=None, ticket=None,
           revision=0, spool_root=None, payload=None):
    """The spool verbs are requests; the governor is the only applier.

    `relay` and `resolve` carry their own fields (AUT-2 R23): the relay's ruling,
    sequence number and words; the resolution's conflict, holding side, owner
    source and reason.
    `watch` carries its own fields (GOV-2 R24): the watch's id and the deadline
    it names, written on the row and read by the tick.
    """
    if verb not in SPOOL_VERBS:
        raise OpsRefused("submit", "request_invalid",
                         "%r is not a spool verb" % (verb,))
    payload = dict(payload or ())
    # A-4: the command refuses an empty argument itself, before the request is
    # written; `watch`'s deadline is GOV-2's own check (the handler refuses an
    # unarmed watch), and its node proves that one (E-4), so no entry here.
    needed = {"relay": ("ruling", "seq", "text"),
              "resolve": ("conflict", "holds", "source", "reason"),
              "decide-grant": ("grant", "decision"),
              "condition-met": ("ruling", "source", "evidence")}.get(verb, ())
    missing = [name for name in needed
               if payload.get(name) in (None, "") or not str(payload.get(name)).strip()]
    if missing:
        raise OpsRefused("submit", "argument_missing",
                         "a %s request needs %s" % (verb, ", ".join(missing)))
    if verb == "relay":
        # J-7(b): a sequence that is not a positive whole number is refused
        # here, before a request exists for the tick to refuse later
        seq = payload.get("seq")
        if isinstance(seq, bool) or not isinstance(seq, int) or seq < 1:
            raise OpsRefused(
                "submit", "argument_missing",
                "a relay sequence is a positive whole number, not %r" % (seq,))
    if verb == "resolve":
        # J-7(b): the source is a platform comment id, not free text
        source = str(payload.get("source") or "")
        if re.fullmatch(r"[a-z]+:comment:[1-9][0-9]{0,19}", source) is None:
            raise OpsRefused(
                "submit", "request_invalid",
                "%r is not a platform comment id (`<host>:comment:<id>`)"
                % (source,))
    if verb == "decide-grant":
        decision = str(payload.get("decision") or "")
        if decision not in ("active", "revoked"):
            raise OpsRefused("submit", "request_invalid",
                             "a decide-grant decision is active or revoked, "
                             "not %r" % (decision,))
        # both decisions are read from the owner's comment where the act runs;
        # the operator's name on a revocation is the asker's, and the ledger
        # keeps it beside the owner's line (R-1, R-5)
        with_source = "source" if decision == "active" else "actor"
        if not str(payload.get(with_source) or "").strip() or \
                not str(payload.get("reason") or "").strip():
            raise OpsRefused(
                "submit", "argument_missing",
                "a %s decision needs %s and reason"
                % (decision, "the owner's comment" if decision == "active"
                   else "the operator's name"))
    root = _state(state_root)
    spool = Path(spool_root) if spool_root else root / "spool"
    if scope:
        payload["scope"] = scope
    request = _request(verb, sid=sid, ticket=ticket, payload=payload,
                       revision=revision)
    path = state_service.write_request(spool, request)
    return {"schema": SCHEMA, "verb": verb, "queued": True,
            "request_id": request.request_id, "path": str(path)}


def _owner_coverage(db):
    """The owner-evidence pass over every closed session (LED-6#4 / OM1).

    `owner_count.evidence_pass` is the one reader of a session's coverage: the
    messages its trace stored, what a lane input covered, and the windows that
    were never dumped. No shipped command ran it. The sessions and their trace
    stores are the ledger's own `session_end` rows -- no convention, no walk --
    and the store is opened through the reader's door: this command writes
    nothing there.
    """
    import owner_count
    conn = sqlite3.connect("file:%s?mode=ro" % (Path(db).as_posix(),), uri=True)
    # owner_count's reads take rows by name (`_latest_count` builds a dict of
    # one); the reader's door keeps that shape and still writes nothing
    conn.row_factory = sqlite3.Row
    try:
        rows = conn.execute(
            "SELECT entity_id, payload FROM events WHERE entity_type='session' "
            "AND id LIKE 'session_end:%' ORDER BY seq").fetchall()
        newest = {}
        for entity, payload in rows:
            try:
                body = json.loads(payload or "{}")
            except ValueError:
                body = {}
            trace = body.get("trace")
            if isinstance(trace, str) and trace:
                newest[str(entity)] = trace
        sessions = [{"session": sid, "trace": path}
                    for sid, path in sorted(newest.items())]
        try:
            answer = owner_count.evidence_pass(
                conn, sessions) if sessions else {
                    "complete": False, "sessions": [], "reasons": [
                        "no session has a closed copy: no session_end row names "
                        "a trace store"], "unmatched_sessions": [], "counts": {},
                    "notes": [], "ignored": []}
        except Exception as exc:               # noqa: BLE001 - held, named
            return {"state": "refused", "complete": False,
                    "code": getattr(exc, "code", None) or type(exc).__name__,
                    "detail": "%s: %s" % (type(exc).__name__,
                                          str(exc)[:200]),
                    "sessions": sessions and [one["session"] for one in sessions],
                    "reasons": [], "counts": {}}
    finally:
        conn.close()
    answer["state"] = "passed" if answer.get("complete") else "incomplete"
    answer["sessions_asked"] = [one["session"] for one in sessions]
    return answer


def export_evidence(state_root, *, out=None, now=None, db_path=None,
                    spool_root=None):
    """The ledger's own evidence rows plus the status, by id and hash."""
    root = _state(state_root)
    db = Path(db_path) if db_path else state_service.store_path(root)
    answer = views.status(root, now=now, db_path=db,
                          spool_root=spool_root)
    try:
        ledger_rows = views.evidence(root, db_path=db)
    except views.ViewRefused as exc:
        raise OpsRefused("export-evidence", exc.code, exc.detail) from None
    bundle = {"schema": SCHEMA, "verb": "export-evidence", "at": now or "",
              "snapshot": {"state": answer.get("snapshot")},
              "status": answer, "evidence": ledger_rows,
              "coverage": _owner_coverage(db)}
    body = json.dumps(bundle, indent=2, sort_keys=True) + "\n"
    digest = hashlib.sha256(body.encode("utf-8")).hexdigest()
    target = Path(out) if out else root / "evidence.json"
    target.write_text(body, encoding="utf-8", newline="\n")
    return {"schema": SCHEMA, "verb": "export-evidence", "path": str(target),
            "sha256": digest, "coverage": bundle["coverage"]["state"],
            "coverage_complete": bundle["coverage"]["complete"]}


def _tickets(value):
    if not value:
        return []
    return [one.strip() for one in str(value).split(",") if one.strip()]


def close_finding(state_root, *, finding, by, reason, db_path=None):
    """Close one finding through the store's own rule (CLO-3 R24; r33).

    Nothing is decided here: `closure_store.close_finding` holds the closed set
    (only a council finding is closed, by the lead's reason), and its
    `finding_not_closable` travels unchanged. This is the shipped command `git
    grep` found missing: without it no finding could be closed on the operator's
    path at all. `--actor` is a **claim**: under one login nothing proves it, so
    the row stores it as stated, and the Done page says "stated by", not "by".
    """
    import closure_store
    import ledger as ledger_module
    if not finding or not by or not reason:
        raise OpsRefused("close-finding", "argument_missing",
                         "a close names its finding (--finding), its actor "
                         "(--actor) and its reason (--reason)")
    root = _state(state_root)
    db = Path(db_path) if db_path else state_service.store_path(root)
    if not db.is_file():
        raise OpsRefused("close-finding", "store_missing",
                         "%s is not there" % (db,))
    try:
        with state_service.init_lock(root, "ops-close-finding"):
            ledger = ledger_module.Ledger.open(db)
            try:
                store = closure_store.ClosureStore(ledger)
                conn = ledger.connection()
                reading = store.findings(conn)
                rows = [one for one in (reading.rows if reading.ok else ())
                        if one.finding_id == finding]
                if not reading.ok or not rows:
                    raise OpsRefused(
                        "close-finding", "finding_unknown",
                        "%r is not a finding in %s" % (finding, db))
                closed = store.close_finding(conn, finding, by, reason,
                                             expected_revision=rows[0].revision)
            finally:
                ledger.close()
    except ifc.InterfaceRefused as exc:
        raise OpsRefused("close-finding", exc.code, exc.detail) from None
    return {"schema": SCHEMA, "verb": "close-finding", "ok": True,
            "finding": closed.as_dict()}


def main(argv=None):
    parser = argparse.ArgumentParser(prog="ops")
    parser.add_argument("verb", choices=VERBS)
    parser.add_argument("--state", required=True)
    parser.add_argument("--db")
    parser.add_argument("--spool")
    parser.add_argument("--sid", default=DEFAULT_SID)
    parser.add_argument("--tickets", default="")
    parser.add_argument("--ticket")
    parser.add_argument("--key")
    parser.add_argument("--scope")
    parser.add_argument("--config")
    parser.add_argument("--revision", type=int, default=0)
    parser.add_argument("--now")
    parser.add_argument("--out")
    parser.add_argument("--backup")
    parser.add_argument("--backups")
    parser.add_argument("--drill-id")
    parser.add_argument("--replace", action="store_true")
    parser.add_argument("--lookup")
    parser.add_argument("--keys", default="")
    parser.add_argument("--actor")
    parser.add_argument("--finding")
    parser.add_argument("--roots-json")
    parser.add_argument("--no-stop", action="store_true")
    parser.add_argument("--reason")
    parser.add_argument("--ruling")
    parser.add_argument("--seq", type=int)
    parser.add_argument("--text")
    parser.add_argument("--session-name", dest="session_name")
    parser.add_argument("--conflict")
    parser.add_argument("--holds")
    parser.add_argument("--source")
    parser.add_argument("--watch-id", dest="watch_id")
    parser.add_argument("--deadline")
    parser.add_argument("--event")
    parser.add_argument("--grant")
    parser.add_argument("--grant-state", dest="grant_state")
    parser.add_argument("--evidence")
    args = parser.parse_args(argv)
    try:
        # one function answers which store is in force (LED-1 R24): the release
        # record's, else the configuration's, else the root's own control.db.
        db = args.db
        if db is None and args.verb not in ("init", "probes"):
            db = str(state_service.store_path(args.state, config=args.config))
        if args.verb == "init":
            answer = init(args.state, config_path=args.config, db_path=db,
                          now=args.now)
        elif args.verb == "status":
            answer = status(args.state, now=args.now, db_path=db,
                            spool_root=args.spool)
        elif args.verb == "doctor":
            answer = doctor(args.state, now=args.now, db_path=db,
                            spool_root=args.spool)
        elif args.verb == "next":
            answer = next_action(args.state, sid=args.sid,
                                 tickets=_tickets(args.tickets),
                                 db_path=db, revision=args.revision)
        elif args.verb == "reconcile":
            answer = reconcile(args.state, sid=args.sid,
                               tickets=_tickets(args.tickets),
                               db_path=db, revision=args.revision,
                               lookup=args.lookup)
        elif args.verb == "export-evidence":
            answer = export_evidence(args.state, out=args.out, now=args.now,
                                     db_path=db, spool_root=args.spool)
        elif args.verb == "backup":
            answer = backup_now(args.state, db_path=db,
                                backups_dir=args.backups, now=args.now)
        elif args.verb == "restore":
            answer = restore(args.state, backup=args.backup,
                             replace=args.replace, drill_id=args.drill_id,
                             now=args.now, db_path=db)
        elif args.verb == "accept-restore":
            if not args.actor or not args.reason:
                raise OpsRefused("accept-restore", "argument_missing",
                                 "an acceptance names its actor and its reason")
            answer = accept_restore(args.state, actor=args.actor,
                                    reason=args.reason, db_path=db,
                                    now=args.now)
        elif args.verb == "adopt":
            if not args.key or not args.ticket or not args.actor \
                    or not args.reason:
                raise OpsRefused("adopt", "argument_missing",
                                 "an adoption names its key (--key), its ticket "
                                 "(--ticket), its actor (--actor) and its "
                                 "reason (--reason)")
            answer = adopt(args.state, config_path=args.config, key=args.key,
                           ticket=args.ticket, actor=args.actor,
                           reason=args.reason, db_path=db, now=args.now)
        elif args.verb == "probes":
            roots = None
            if args.roots_json:
                try:
                    roots = json.loads(args.roots_json)
                except ValueError:
                    raise OpsRefused("probes", "request_invalid",
                                     "--roots-json is a JSON object") from None
                if not isinstance(roots, dict):
                    raise OpsRefused("probes", "request_invalid",
                                     "--roots-json is a JSON object")
            answer = probes(args.state, roots=roots, out=args.out,
                            now=args.now, stop=None if args.no_stop else "auto")
        elif args.verb == "settle":
            answer = settle(args.state, lookup=args.lookup,
                            keys=_tickets(args.keys), db_path=db)
        elif args.verb == "revision":
            answer = revision(args.state, ticket=args.ticket, db_path=db)
        elif args.verb == "close-finding":
            answer = close_finding(args.state, finding=args.finding,
                                   by=args.actor, reason=args.reason,
                                   db_path=db)
        else:
            payload = None
            if args.verb in ("relay", "resolve", "decide-grant",
                             "condition-met"):
                payload = {name: value for name, value in
                           (("ruling", args.ruling), ("seq", args.seq),
                            ("text", args.text), ("session_name", args.session_name),
                            ("conflict", args.conflict), ("holds", args.holds),
                            ("source", args.source), ("reason", args.reason),
                            ("actor", args.actor),
                            ("grant", args.grant),
                            ("decision", args.grant_state),
                            ("evidence", args.evidence))
                           if value not in (None, "")}
            if args.verb == "watch":
                payload = {name: value for name, value in
                           (("watch_id", args.watch_id),
                            ("deadline", args.deadline),
                            ("event", args.event)) if value}
            answer = submit(args.state, args.verb, sid=args.sid,
                            scope=args.scope, ticket=args.ticket,
                            revision=args.revision, spool_root=args.spool,
                            payload=payload)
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
    if args.verb == "doctor" and not answer.get("clean", True):
        return 1
    if args.verb == "settle" and answer.get("still_open", 0) > 0:
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
