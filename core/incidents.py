#!/usr/bin/env python3
"""incidents — a secret hit opens an incident that only the owner can close
(STO-4, R11, R24).

The control: a credential-shaped string in a transcript, a wire log, an env dump
or any file headed for custody is an incident. While it is open

  * the lane whose output holds the hit is blocked — only that lane, not the
    session that started it and not its siblings (R24);
  * placing that artifact, or anything from that lane, in custody is refused;
  * closing it is an owner act with a record: an agent or governor close is
    refused, a close without a source id and a record is refused, and a second
    close is refused. Rotating the credential is the owner's, outside the
    harness (R11).

The record holds the rule, the path and the position — never the matched text,
so the incident file cannot become a second copy of the secret.

Storage is one JSON file under the state root (`incidents.json`), written by
atomic replace. S2 moves it onto `control.db` with the rest of the ledger; the
call interface here is what the governor will use.

Stdlib only, Python 3.10.
"""
import json
import os
import time
import uuid
from pathlib import Path

SCHEMA = "bvh.incidents/v1"
STORE_NAME = "incidents.json"
ROLE_OWNER = "owner"


class LaneBlocked(PermissionError):
    """The lane's output holds an open incident (or the store is unreadable)."""

    def __init__(self, lane, incident_ids, reason=None):
        self.lane = lane
        self.incident_ids = tuple(incident_ids)
        self.reason = reason
        detail = reason or (f"open incident(s) {list(self.incident_ids)}; "
                            f"only the owner closes one")
        super().__init__(f"lane {lane!r} is blocked: {detail}")


class CustodyRefused(PermissionError):
    """A custody placement refused because of an open incident."""

    def __init__(self, lane, target, reason):
        self.lane = lane
        self.target = str(target) if target is not None else None
        self.reason = reason
        super().__init__(f"custody refused for lane {lane!r}, "
                         f"target {self.target!r}: {reason}")


class OwnerOnly(PermissionError):
    """Only the owner closes an incident."""


class RecordRequired(ValueError):
    """A close needs a record and its owner-channel source id."""


class RecordNotBound(ValueError):
    """The close record does not name the incident it would close."""


# What the harness can say about the owner channel: the role is a string the
# caller supplies and every lane shares one login, so a close is `possible`,
# never `refused` (plan 3.1, and the AT-ISO record prints it that way).
OWNER_CHANNEL_ASSURANCE = "possible"


class ScanRefused(RuntimeError):
    """The artifact could not be scanned, so it cannot be placed."""

    def __init__(self, path, failures):
        self.path = str(path)
        self.failures = list(failures)
        super().__init__(f"scan refused for {self.path}: {self.failures}")


class StoreUnreadable(RuntimeError):
    """The incident store exists but cannot be read as one.

    Fail closed: a store that cannot be read is not "no incidents" — that
    would release every blocked lane on a corrupt file or a locked one. A
    *missing* store (never created) is the only empty case.
    """

    def __init__(self, path, reason):
        self.path = str(path)
        self.reason = reason
        super().__init__(f"store_unreadable: {self.path}: {reason}")


def store_path(state_dir):
    return Path(state_dir) / STORE_NAME


def _load(state_dir):
    path = store_path(state_dir)
    try:
        raw = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return {"schema": SCHEMA, "incidents": []}
    except OSError as exc:
        raise StoreUnreadable(path, f"{type(exc).__name__}: {exc}") from None
    try:
        data = json.loads(raw)
    except ValueError as exc:
        raise StoreUnreadable(path, f"not JSON: {exc}") from None
    if (not isinstance(data, dict) or data.get("schema") != SCHEMA
            or not isinstance(data.get("incidents"), list)):
        raise StoreUnreadable(path, "wrong shape: not a bvh.incidents/v1 store")
    return data


def _save(state_dir, data):
    state_dir = Path(state_dir)
    state_dir.mkdir(parents=True, exist_ok=True)
    target = store_path(state_dir)
    temporary = target.with_name(target.name + ".tmp")
    temporary.write_text(json.dumps(data, indent=2, sort_keys=True) + "\n",
                         encoding="utf-8")
    os.replace(str(temporary), str(target))


def _now(at=None):
    if at is not None:
        return str(at)
    return time.strftime("%Y-%m-%dT%H:%M:%S")


def open_incident(state_dir, lane, target, rules, session=None, at=None):
    """Record a new open incident and return it."""
    data = _load(state_dir)
    stamp = _now(at)
    incident = {
        "schema": SCHEMA,
        "id": "INC-" + time.strftime("%Y%m%dT%H%M%S") + "-" + uuid.uuid4().hex[:8],
        "opened_at": stamp,
        "lane": str(lane),
        "session": str(session) if session is not None else None,
        "target": str(target),
        "rules": sorted(set(rules)),
        "status": "open",
        "closed": None,
    }
    data["incidents"].append(incident)
    _save(state_dir, data)
    return incident


def open_incidents(state_dir, lane=None):
    """Every open incident, optionally for one lane."""
    found = [row for row in _load(state_dir)["incidents"]
             if row.get("status") == "open"]
    if lane is not None:
        found = [row for row in found if row.get("lane") == str(lane)]
    return found


def lane_blocked(state_dir, lane):
    """True when the lane is blocked — a store that cannot be read blocks too."""
    try:
        return bool(open_incidents(state_dir, lane=lane))
    except StoreUnreadable:
        return True


def require_lane(state_dir, lane):
    try:
        blocked = open_incidents(state_dir, lane=lane)
    except StoreUnreadable as exc:
        raise LaneBlocked(lane, [], reason=str(exc)) from None
    if blocked:
        raise LaneBlocked(lane, [row["id"] for row in blocked])


def require_custody(state_dir, lane=None, target=None):
    """Refuse a custody placement for a blocked lane or a tainted artifact."""
    if lane is not None:
        try:
            require_lane(state_dir, lane)
        except LaneBlocked as exc:
            raise CustodyRefused(
                lane, target,
                exc.reason or f"lane blocked by {list(exc.incident_ids)}") from None
    if target is not None:
        wanted = os.path.normcase(os.path.abspath(str(target)))
        for row in open_incidents(state_dir):
            held = row.get("target")
            if held and os.path.normcase(os.path.abspath(str(held))) == wanted:
                raise CustodyRefused(
                    lane, target,
                    f"the artifact is under open incident {row['id']}")


def close(state_dir, incident_id, record, source_id, role="agent", at=None):
    """Close one incident with an owner record bound to *this* incident.

    The checks this can make: the caller's role is the owner's, the record is
    non-empty and names the incident id, and the source id is a non-empty
    channel id that is not the incident id itself. What it cannot make, under
    one login, is that the record is yours: the role is a string the caller
    supplies (plan 3.1), so this channel is recorded as `possible`, never as a
    refusal, and the harness reports it that way.
    """
    if role != ROLE_OWNER:
        raise OwnerOnly(f"incident {incident_id} can only be closed by the "
                        f"owner, not by {role!r}")
    if not record or not str(record).strip():
        raise RecordRequired("a close needs the record text")
    if str(incident_id) not in str(record):
        raise RecordNotBound(f"the record must name incident {incident_id}")
    if not source_id or not str(source_id).strip():
        raise RecordRequired("a close needs the owner channel's source id")
    if str(source_id) == str(incident_id):
        raise RecordRequired("the source id must be the owner channel's id, "
                             "not the incident id")
    data = _load(state_dir)
    for row in data["incidents"]:
        if row.get("id") != incident_id:
            continue
        if row.get("status") == "closed":
            raise ValueError(f"incident {incident_id} is already closed")
        row["status"] = "closed"
        row["closed"] = {"at": _now(at), "record": str(record),
                         "source_id": str(source_id), "role": ROLE_OWNER,
                         "channel": OWNER_CHANNEL_ASSURANCE}
        _save(state_dir, data)
        return row
    raise KeyError(f"unknown incident {incident_id!r}")


def scan_transcript(state_dir, path, lane, session=None, engine=None,
                    policy=None, at=None):
    """The STO-4 entry point: scan an artifact, open an incident on a hit.

    Returns the incident (new or the still-open one for the same file) or None
    for a clean scan. An unreadable artifact raises ScanRefused: custody of
    something that could not be scanned is not allowed either way.
    """
    if engine is None:
        import importlib.util
        here = os.path.dirname(os.path.abspath(__file__))
        spec = importlib.util.spec_from_file_location(
            "_incidents_scan_engine", os.path.join(here, "scan_engine.py"))
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        engine = module
    if policy is not None:
        # A `data_policy` is validated here as well: a scan asked to run under
        # an unwired or malformed policy is refused, not run with defaults.
        policy = engine.validate_policy(policy)
    allow = (policy or {}).get("allow")
    markers = (policy or {}).get("allow_markers")
    result = engine.scan_file(path, allow=allow, allow_markers=markers)
    if result.failed:
        raise ScanRefused(path, result.failures)
    if not result.findings:
        return None
    for row in open_incidents(state_dir, lane=lane):
        if os.path.normcase(os.path.abspath(str(row["target"]))) == os.path.normcase(
                os.path.abspath(str(path))):
            return row
    return open_incident(state_dir, lane=lane, target=path,
                         rules=result.rules, session=session, at=at)
