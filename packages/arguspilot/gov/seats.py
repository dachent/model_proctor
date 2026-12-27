#!/usr/bin/env python3
"""seats — the seat table, every leg preflighted, the in-place switch (S7a P5).

GOV-5 (R8/R9/R20): preflight and record every seat's model, the **orchestrator**
seat as well as the workers. A seat is a role (the lead's seat, a worker seat)
with an **ordered route chain**: the configured fallback legs, tried in order.
Before a seat is used, every leg of its chain is checked, so a dead first leg
falls to the configured next one and the record names the model that will run --
never a model that was merely configured.

Four things this module keeps apart (5.1 row 642), each with its own outcome
word, so one sentence cannot pass on another's evidence:

  * ``dead_leg``      -- no leg of the seat is alive: the seat does not start;
  * ``token_cleared`` -- an inherited credential value was removed from the
    environment **before** the seat's profile was read (a leg authenticates with
    what its profile says, never with what the launcher happened to inherit);
  * ``switch_refused`` -- an in-place model change under a profile that is
    itself model-scoped: seen at the seat's next start, recorded, and refused
    (the lane is resumed from the ledger);
  * ``switch_detected`` / ``UNPROVEN`` -- the same change under a profile that
    is not model-scoped: recorded, not prevented (R9/R20), and recorded
    ``UNPROVEN`` while no replayed comparison justifies it.

The model roster is **supplied** by the caller: the live catalog is read through
the shipped catalog reader by the process that dispatches, not imported here.
The governor loads nothing outside its own release (STO-1 R9), and a leg with no
roster to check it against is refused, never assumed alive.

**An in-place change** (finding 36: this control had no caller) is seen where the
product really sees a seat's model: at the seat's next start, against the ledger's
own record of the model that last ran there. The preflight's answer is the model
that will run; a `model_recorded` row is the model that ran; a detected change's
`observed` is what ran after it; a refused change leaves the recorded model
standing. The same change seen on two starts is one record: the first refused row
is read back as the standing model, and the first detected row's `observed` is.

Stdlib only, Python 3.10.
"""
import os
import sys
from typing import NamedTuple

_HERE = os.path.dirname(os.path.abspath(__file__))
_REPO = os.path.dirname(os.path.dirname(os.path.dirname(_HERE)))
for _path in (os.path.join(_REPO, "core"), _HERE):
    if _path not in sys.path:
        sys.path.insert(0, _path)

import interfaces as ifc  # noqa: E402

INTERFACE = "Seats"
ORCHESTRATOR = "orchestrator"
UNPROVEN = "UNPROVEN"
#: The order the preflight does its three steps in, recorded so a swapped order
#: is visible in the record and not only in a reader of the code (AC7).
ORDER = ("clear_inherited", "profile", "legs")
#: Closed outcome words. A record names the sentences it answers; no two of the
#: four sentences of row 642 share one.
OUTCOMES = ("dead_leg", "token_cleared", "model_recorded", "switch_refused",
            "switch_detected", "switch_unchanged")
CLEAR_NOTE = ("cleared by name; no credential value is read, stored or printed")
SEAT_KEYS = ("model_scoped", "routes")
ROUTE_KEYS = ("model", "credential_env", "provider")


class SeatRefused(RuntimeError):
    """A seat this module will not start, use or record."""

    def __init__(self, call, code, detail=None, record=None):
        self.call = call
        self.code = code
        self.detail = detail
        self.record = record
        super().__init__("%s refused (%s): %s" % (call, code, detail or ""))


class Leg(NamedTuple):
    """One route: the model, and the environment variable its provider reads."""

    model: str
    credential_env: object = None
    provider: object = None

    def as_dict(self):
        return {"model": self.model, "credential_env": self.credential_env,
                "provider": self.provider}


class Seat(NamedTuple):
    name: str
    routes: tuple
    model_scoped: bool

    @property
    def inject(self):
        """The names the launcher must inject: the chain's credentials, in order."""
        seen = []
        for leg in self.routes:
            if leg.credential_env and leg.credential_env not in seen:
                seen.append(leg.credential_env)
        return tuple(seen)


class Verdict(NamedTuple):
    """One seat, preflighted: the model that will run and the record of it."""

    seat: str
    ok: bool
    model: object
    routes: tuple
    record: dict

    def as_dict(self):
        """What dispatch asks for: one flat object, its routes as a list."""
        return {"seat": self.seat, "ok": self.ok, "model": self.model,
                "routes": [dict(row) for row in self.routes],
                "record": self.record}


def _text(value, call, name, required=True):
    if value is None or (isinstance(value, str) and not value.strip()):
        if required:
            raise SeatRefused(call, ifc.ARGUMENT_MISSING, "no %s" % name)
        return None
    if not isinstance(value, str):
        raise SeatRefused(call, ifc.ARGUMENT_MISSING, "%s is not text" % name)
    return value


def _stamp(at=None):
    if at is not None and str(at).strip():
        return str(at)
    from datetime import datetime, timezone
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S+00:00")


class Table:
    """The seats of one governor: their ordered chains and their profiles."""

    def __init__(self, seats):
        self.seats = dict(seats)

    @classmethod
    def from_config(cls, config):
        """Read the seat table; every leg's shape is checked, none is defaulted."""
        if not isinstance(config, dict):
            raise SeatRefused("from_config", ifc.SCHEMA_REFUSED,
                              "the seat table is an object")
        unknown = sorted(set(config) - {"seats"})
        if unknown:
            raise SeatRefused("from_config", ifc.REQUEST_INVALID,
                             "unknown key(s) %s" % (unknown,))
        raw = config.get("seats")
        if not isinstance(raw, dict) or not raw:
            raise SeatRefused("from_config", ifc.SCHEMA_REFUSED,
                              "the seat table names no seat")
        seats = {}
        for name, body in raw.items():
            _text(name, "from_config", "the seat name")
            if not isinstance(body, dict):
                raise SeatRefused("from_config", ifc.SCHEMA_REFUSED,
                                  "seat %r is not an object" % (name,))
            extra = sorted(set(body) - set(SEAT_KEYS))
            if extra:
                raise SeatRefused("from_config", ifc.REQUEST_INVALID,
                                  "seat %r names unknown key(s) %s"
                                  % (name, extra))
            routes = body.get("routes")
            if not isinstance(routes, list) or not routes:
                raise SeatRefused("from_config", ifc.SCHEMA_REFUSED,
                                  "seat %r has no route chain" % (name,))
            legs = tuple(_leg(name, entry) for entry in routes)
            scoped = body.get("model_scoped", False)
            if not isinstance(scoped, bool):
                raise SeatRefused("from_config", ifc.SCHEMA_REFUSED,
                                  "seat %r: model_scoped is not a boolean"
                                  % (name,))
            seats[name] = Seat(name, legs, scoped)
        if ORCHESTRATOR not in seats:
            raise SeatRefused(
                "from_config", ifc.SCHEMA_REFUSED,
                "the table names no %r seat; GOV-5 covers the orchestrator seat "
                "as well as the workers" % (ORCHESTRATOR,))
        return cls(seats)

    def seat(self, name):
        if name not in self.seats:
            raise SeatRefused("seat", ifc.ARGUMENT_MISSING,
                              "no seat %r; known: %s"
                              % (name, sorted(self.seats)))
        return self.seats[name]

    def names(self):
        return tuple(sorted(self.seats))

    def declared_env(self):
        """Every credential variable any leg names -- the set that is cleared."""
        names = []
        for seat in self.seats.values():
            for leg in seat.routes:
                if leg.credential_env and leg.credential_env not in names:
                    names.append(leg.credential_env)
        return tuple(names)

    def profile(self, name):
        """The seat's profile: the scope of its model, and what it injects."""
        seat = self.seat(name)
        return {"seat": seat.name, "model_scoped": seat.model_scoped,
                "inject": list(seat.inject)}


def served_credential(profile, leg):
    """Is this leg's credential served for this run?

    "Served" is what the seat's profile answered for in **this** run (the broker
    or the profile said so); a name that merely appears in the table's own inject
    list is not served, and a leg whose credential nobody served is not alive
    (review 1, ruling 11b).
    """
    if not leg.credential_env:
        return True
    served = profile.get("served")
    if not isinstance(served, (list, tuple)):
        return False
    return leg.credential_env in served


def _leg(seat_name, entry):
    if not isinstance(entry, dict):
        raise SeatRefused("from_config", ifc.SCHEMA_REFUSED,
                          "seat %r has a route that is not an object"
                          % (seat_name,))
    extra = sorted(set(entry) - set(ROUTE_KEYS))
    if extra:
        raise SeatRefused("from_config", ifc.REQUEST_INVALID,
                          "seat %r names unknown route key(s) %s"
                          % (seat_name, extra))
    model = _text(entry.get("model"), "from_config",
                  "seat %r route model" % (seat_name,))
    env = entry.get("credential_env")
    if env is not None:
        env = _text(env, "from_config", "seat %r credential_env" % (seat_name,))
    provider = entry.get("provider")
    if provider is not None:
        provider = _text(provider, "from_config",
                         "seat %r provider" % (seat_name,))
    return Leg(model, env, provider)


def clear_inherited(environ, names):
    """(the names that were present, the environment without them).

    A leg authenticates with the value its profile names, injected by the
    launcher for that dispatch; an inherited value of the same name is a stale
    credential nobody chose. It is removed before the profile is read, so it
    cannot be what the leg ends up using (AC7).
    """
    env = dict(environ or {})
    cleared = tuple(sorted(name for name in names if name in env))
    for name in cleared:
        env.pop(name, None)
    return cleared, env


def preflight(name, *, table, models=None, environ=None, lock=None,
              observed=None, read_profile=None, at=None):
    """Check every leg of one seat, in order; the model that will run or a refusal.

    `models` is the live roster (an iterable of model ids) the caller read
    through the shipped catalog reader. `lock`/`observed` are the RUN-1 host
    capability lock and its readings, when the caller has them.
    """
    if not isinstance(table, Table):
        raise SeatRefused("preflight", ifc.ARGUMENT_MISSING,
                          "the seat table of this governor")
    seat = table.seat(name)
    stamp = _stamp(at)
    cleared, environment = clear_inherited(environ, table.declared_env())
    order = [ORDER[0]]
    reader = read_profile or (lambda env: table.profile(name))
    profile = reader(environment)
    order.append(ORDER[1])
    if not isinstance(profile, dict):
        raise SeatRefused("preflight", ifc.SCHEMA_REFUSED,
                          "the seat's profile is not an object")
    inject = tuple(profile.get("inject") or ())
    scope = "model_scoped" if seat.model_scoped else "shared"
    if lock is None:
        record = {"seat": name, "at": stamp, "state": "refused",
                  "refused": True, "model": None, "routes": [], "cleared": [],
                  "clear_note": CLEAR_NOTE, "order": order,
                  "profile_scope": scope, "inject": list(inject),
                  "outcomes": ["dead_leg"], "page": None,
                  "why": "no host-capability lock was supplied, so no leg can be "
                         "shown alive"}
        raise SeatRefused(
            "preflight", ifc.CHECK_REFUSED,
            "no host-capability lock was supplied: a seat is refused rather than "
            "run against a host nobody checked (RUN-1)", record=record)

    def refused(detail, routes, page=None):
        record = {"seat": name, "at": stamp, "state": "refused", "refused": True,
                  "model": None, "routes": routes, "cleared": list(cleared),
                  "clear_note": CLEAR_NOTE, "order": order,
                  "profile_scope": scope, "inject": list(inject),
                  "outcomes": ["dead_leg"], "page": page}
        return SeatRefused("preflight", ifc.CHECK_REFUSED, detail, record=record)

    if models is None:
        raise refused("no live catalog was supplied, so no leg of %r can be "
                      "shown alive; a leg that cannot be checked is not alive"
                      % (name,), [])
    roster = set(models)
    if not roster:
        raise refused("the live catalog is empty, so no leg of %r can be shown "
                      "alive; an empty list is not the roster given at install"
                      % (name,), [])
    order.append(ORDER[2])
    problems = _host_gate(lock, observed)
    routes = []
    for leg in seat.routes:
        row = leg.as_dict()
        if problems:
            row.update(state="dead_leg", why=list(problems))
        elif leg.model not in roster:
            row.update(state="dead_leg",
                       why="not in the live catalog")
        elif not served_credential(profile, leg):
            row.update(state="dead_leg",
                       why="no credential was served for this leg in this run "
                           "(the profile answered for %r)"
                           % (list(profile.get("served") or []),))
        else:
            row.update(state="model_recorded")
            if not row["provider"]:
                row["provider"] = _provider_of(leg.model)
        routes.append(row)
    live = [row["model"] for row in routes if row["state"] == "model_recorded"]
    if not live:
        dead = sorted({row["model"] for row in routes})
        if problems:
            detail = ("the host does not match its lock (%s): no leg of %r is "
                      "alive" % ("; ".join(problems), name))
        else:
            detail = "no leg of %r is alive: %s" % (name, ", ".join(dead))
        raise refused(detail, routes,
                      page=_host_page(problems, lock, observed))
    outcomes = ["model_recorded"]
    if cleared:
        outcomes.insert(0, "token_cleared")
    record = {"seat": name, "at": stamp, "state": "model_recorded",
              "refused": False, "model": live[0], "routes": routes,
              "cleared": list(cleared), "clear_note": CLEAR_NOTE, "order": order,
              "profile_scope": scope, "inject": list(inject),
              "outcomes": outcomes, "host_gate": _gate_state(lock),
              "page": None}
    return Verdict(name, True, live[0], tuple(routes), record)


def _provider_of(model):
    return model.split("/", 1)[0] if "/" in model else None


def _host_gate(lock, observed):
    """RUN-1's lock checked here too, when the caller has it."""
    if lock is None:
        return []
    import preflight as lock_module
    try:
        return lock_module.check(lock, observed or {})
    except (KeyError, TypeError) as exc:                 # a malformed lock
        raise SeatRefused("preflight", ifc.SCHEMA_REFUSED,
                          "the host lock cannot be read: %s" % (exc,)) from None


def _host_page(problems, lock, observed):
    """One page for a host that moved on by itself, keyed by both versions.

    Only the host's **version** earns the "the host moved on" page and the void
    S3 receipt: another component out of step is a lock problem with its own
    text (review 1, ruling 10).

    The key is stable for the pair, so a governor that says the same thing on
    every tick pages once (the page path refuses a second comment for one key)
    and says it again only when one of the two versions changes.
    """
    if not problems:
        return None
    if not any(problem.startswith("kimi_code:") for problem in problems):
        return {"reason": "host_lock_mismatch",
                "key": "bvh:host-lock-%s" % _key_of(problems),
                "once": True, "locked": None, "observed": None,
                "body": "The host does not match its lock: %s. The start is "
                        "refused; the receipt is not void, the machine is out of "
                        "step with the lock." % ("; ".join(problems),)}
    locked = ((lock or {}).get("components") or {}).get("kimi_code") or {}
    seen = (observed or {}).get("kimi_code") or {}
    if not seen.get("version"):
        # a host that is closed or unreadable has not moved on: nothing is known.
        # The body carries no detail: it would name a path of this machine.
        return {"reason": "host_version_unreadable",
                "key": "bvh:host-version-unreadable-%s" % (locked.get("version"),),
                "once": True, "locked": locked.get("version"), "observed": None,
                "body": "The host app's version cannot be read (it may be "
                        "closed); the lock names %s. The start is refused until "
                        "it can be read; the receipt is not void."
                        % (locked.get("version"),)}
    return {"reason": "host_capability_moved",
            "key": "bvh:host-capability-%s-%s"
                   % (locked.get("version"), seen.get("version")),
            "once": True,
            "locked": locked.get("version"),
            "observed": seen.get("version"),
            "body": ("The host moved on by itself: the lock names %s, the machine "
                     "has %s. The start is refused and S3's receipt is void until "
                     "a reviewed lock names the new version; nothing accepts it by "
                     "itself." % (locked.get("version"), seen.get("version")))}


def _key_of(problems):
    """A page key that is the same in every process (Y4).

    `hash()` is salted per process: three runs made three keys and every
    governor restart paged the same condition again. sha256 of the sorted
    problems is the same everywhere, so one condition is one page.
    """
    import hashlib
    import json
    material = json.dumps(sorted(str(one) for one in problems or ()),
                          sort_keys=True).encode("utf-8", "surrogatepass")
    return hashlib.sha256(material).hexdigest()[:16]


def _gate_state(lock):
    return "not_supplied" if lock is None else "checked"


def seat_rows(conn, seat):
    """The seat's rows, newest first: what the ledger says happened to it."""
    import json
    try:
        rows = conn.execute("SELECT payload FROM events WHERE "
                            "entity_type='seat' AND entity_id=? ORDER BY seq DESC",
                            (str(seat),)).fetchall()
    except Exception:                      # noqa: BLE001 - no store, no record
        return []
    out = []
    for row in rows:
        try:
            body = json.loads(row["payload"] or "{}")
        except (TypeError, ValueError):
            continue
        if isinstance(body, dict):
            out.append(body)
    return out


def recorded_model(conn, seat):
    """The model the ledger records for this seat: the one that ran.

    A `model_recorded` row names the model that ran; a detected change's
    `observed` is what ran after it; a refused change leaves the recorded model
    standing (`expected`). Nothing else in a seat row names a model that ran.
    """
    for body in seat_rows(conn, seat):
        state = str(body.get("state") or "")
        if state == "model_recorded":
            return body.get("model") or None
        if state == "switch_detected":
            return body.get("observed") or None
        if state == "switch_refused":
            return body.get("expected") or None
        if body.get("model"):
            return body["model"]
    return None


def change(seat_name, seat, expected, observed, at=None):
    """The record for a change in place, or None when the seat's model did not move.

    R9/R20: refused only where the seat's configured profile is itself scoped to
    its recorded model; under a shared profile the change is recorded as
    detection, not prevented. No replayed comparison exists here, so the change
    is `UNPROVEN` (AC9) -- a proper seat change is the session ended and resumed
    from the ledger, which is another act with another record.
    """
    if not expected or not observed or str(expected) == str(observed):
        return None
    scoped = bool(getattr(seat, "model_scoped", False))
    state = "switch_refused" if scoped else "switch_detected"
    return {"seat": seat_name, "at": _stamp(at), "state": state,
            "refused": scoped, "expected": str(expected),
            "observed": str(observed),
            "profile_scope": "model_scoped" if scoped else "shared",
            "verdict": UNPROVEN, "replay": "none", "outcomes": [state],
            "detail": ("the profile is model-scoped: the change in place is "
                       "refused and the lane is resumed from the ledger"
                       if scoped else
                       "the profile is not model-scoped: the change is recorded "
                       "as detection, not prevented"),
            "page": None}


def _same_change(body, record):
    """Is this newest row the same change, already recorded?"""
    if not isinstance(body, dict):
        return False
    return (str(body.get("state")) == record["state"]
            and str(body.get("expected")) == record["expected"]
            and str(body.get("observed")) == record["observed"])


def record_change(conn, store, governor, seat_name, seat, observed, *,
                  ticket=None, at=None):
    """One record for one change in place; the answer is the record or None.

    The same change seen at the next start is the same row: a refused change is
    still the standing model's refusal, and a detected one's `observed` is the
    model now recorded, so neither is written twice.
    """
    record = change(seat_name, seat, recorded_model(conn, seat_name), observed,
                    at=at)
    if record is None:
        return None
    newest = (seat_rows(conn, seat_name) or [None])[0]
    if _same_change(newest, record):
        return record
    if record["refused"]:
        record["page"] = page_or_record(governor, record)
    write(conn, store, record, ticket=ticket)
    return record


def outcomes_of(record):
    """The sentences a record answers; the closed words are this module's own."""
    if not isinstance(record, dict):
        return ()
    return tuple(record.get("outcomes") or ())


def write(conn, store, record, *, ticket=None):
    """One `session` event for a seat verdict or switch record; returns its id.

    A pass with no model is refused by name: the seat's record must name the
    model that will run, or the record says nothing about what ran (AC6).
    """
    if not isinstance(record, dict) or not record.get("seat"):
        raise SeatRefused("write", ifc.ARGUMENT_MISSING, "no seat record")
    if record.get("state") == "model_recorded" and not record.get("model"):
        raise SeatRefused("write", ifc.ARGUMENT_MISSING,
                          "a seat record with no model names nothing that ran")
    if conn is None or store is None:
        raise SeatRefused("write", ifc.ARGUMENT_MISSING,
                          "the record needs the ledger and its connection")
    seat = record["seat"]
    stamp = record.get("at") or _stamp()
    revision = store.current_revision(conn, "seat", seat)
    attempt = int(revision) + 1
    event_id = "seat:%s:%s:%s:%s:%d" % (seat, record.get("state"),
                                        ticket or "-", stamp, attempt)
    event = ifc.Event(event_id=event_id, kind="session", entity_type="seat",
                      entity_id=seat, at=stamp, ticket_key=ticket,
                      payload=dict(record))
    store.append(conn, event, revision)
    return event_id


def verdict_for(table, *, models=None, environ=None, lock=None, observed=None,
                read_profile=None, governor=None):
    """The callable P2's dispatch asks for (Y1: one contract).

    `bound(target, *, models, lock, observed)` — the dispatch target, the roster
    the tick read, the host-capability lock the tick loaded and the readings the
    tick took. The lock and the readings are the tick's, once per tick: a seat is
    judged against what the tick measured, never against what was true when the
    hook was installed.

    The record is written in the governor's own ledger (the governor is given at
    install), and a refusal is **recorded and paged once** before it is raised
    (review 1, ruling 9).
    """
    roster = models
    locked_at_install = lock
    observed_at_install = observed

    def bound(target=None, *, models=None, lock=None, observed=None, seat=None,
              ticket=None):
        """The contract: `(target, models=…, lock=…, observed=…)` (Y1).

        `seat=` and `ticket=` name the seat and the ledger row when the caller is
        not the tick (S7a-C's own cases); the lock and the readings are the
        caller's, and the ones given at install are used only when it gives
        none — the tick always gives both, once a tick.

        The seat's model is recorded here, and so is a change in place: the
        preflight's answer against the ledger's record of the model that ran
        (`record_change`). A model-scoped profile refuses the start; a shared one
        records the change and goes on. A caller with no governor writes no row
        and sees no change — a seat whose history nobody keeps has none.
        """
        if models is None:
            # absent falls back to the roster given at install; an EMPTY list is
            # what the catalog answered and refuses (Q1). The tick always passes
            # its own list, so this fallback is for a caller outside the tick.
            models = roster
            if models is None:
                raise SeatRefused("verdict_for", ifc.ARGUMENT_MISSING,
                                  "no roster: neither the call nor the install "
                                  "names one")
        if lock is None:
            lock = locked_at_install
        if observed is None:
            observed = observed_at_install
        parent = governor if governor is not None else (
            target if hasattr(target, "_store") else None)
        name = seat or getattr(target, "seat", None) or ORCHESTRATOR
        at = parent.now() if parent is not None else None
        key = ticket or getattr(target, "key", None)
        chosen = models
        try:
            verdict = preflight(name, table=table, models=chosen,
                                environ=environ, lock=lock, observed=observed,
                                read_profile=read_profile, at=at)
        except SeatRefused as exc:
            if parent is not None and isinstance(exc.record, dict):
                exc.record["page"] = page_or_record(parent, exc.record)
                store = parent._store()
                write(store.connection(), store, exc.record, ticket=key)
            raise
        if parent is not None:
            store = parent._store()
            conn = store.connection()
            # R9/R20: a seat whose model moved in place is recorded here, once,
            # and refused before the start when its profile is model-scoped
            moved = record_change(conn, store, parent, name, table.seat(name),
                                  verdict.model, ticket=key, at=at)
            if moved is not None and moved["refused"]:
                raise SeatRefused("switch", ifc.POLICY_REFUSED,
                                  moved["detail"], record=None)
            write(conn, store, verdict.record, ticket=key)
        return verdict.as_dict()
    return bound


def page_or_record(governor, record):
    """Page a refusal once, through the governor's own page function.

    `tick.Governor._page` is the one page path (4.3a item 2): the condition is
    opened once per code and digest, the comment is read back by id, and a
    repeated refusal is the same condition, not a second comment. A refusal is
    still recorded when the page cannot go out, and the record says which of the
    two happened.
    """
    import hashlib
    import json
    import types
    page = record.get("page") or {}
    code = page.get("reason") or "seat_refused"
    body = page.get("body") or ("The seat %s was refused: %s. Nothing is "
                                "dispatched under it."
                                % (record.get("seat"),
                                   record.get("why") or code))
    digest = hashlib.sha256(
        json.dumps({"seat": record.get("seat"),
                    "outcomes": record.get("outcomes"),
                    "routes": record.get("routes")},
                   sort_keys=True, default=str).encode("utf-8")).hexdigest()
    report = types.SimpleNamespace(named=[])
    try:
        entry = governor._page(code, digest, body, report,
                               at=governor.now())
    except Exception as exc:                             # noqa: BLE001
        return {"code": code, "state": "not_delivered",
                "detail": "%s: %s" % (type(exc).__name__, exc)}
    entry = dict(entry)
    entry["reason"] = code
    if entry.get("state") == "refused":
        entry["code_"] = entry.get("code_", code)
    return entry


def install(table, *, governor=None, **options):
    """Register the `seats` seam for the governor's dispatch.

    The governor is given here so that a refusal can be recorded and paged even
    though dispatch calls the hook with its target alone.
    """
    package = os.path.dirname(_HERE)
    if package not in sys.path:
        sys.path.insert(0, package)
    import gov
    bound = verdict_for(table, governor=governor, **options)
    gov.register("seats", bound)
    return bound
