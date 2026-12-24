#!/usr/bin/env python3
"""plan_watch — PLN-5: the run's own plan is the reference, and only the owner
ends a plan pause.

**The reference is the digest the run started on (R5).** Not "whatever is
current now": a run codes one plan, and the plan home may adopt a new one
before this tick runs — in that order the old watch said "unchanged" and the
run kept coding a plan nobody publishes any more. `run_digest()` reads the
digest the caller recorded in the run's own events (S7a-B's dispatch writes it
when it starts the run), and every comparison is against that.

One tick answers one of three things:

  * **unchanged** — the home still holds the run's digest. A label or a comment
    edit leaves `read_plan` answering the same digest, and the run goes on. If
    a plan pause is open and the home is back at the run's digest, the owner's
    revert is recorded once (`plan_watch` says `reverted`), so that state is not
    silent;
  * **material** — the home holds a different digest, or no plan at all. Each
    different digest is recorded once per pause, and the pause names its cause.
    A run that is paused for another reason (a budget) keeps that pause: the
    change is recorded, and the state is not moved by a plan tick;
  * **unreadable** — the read refused. Neither a change nor a pass: the run
    goes on, nothing is recorded, the next tick reads again.

**A pause ends by the owner's act, and only a plan pause ends this way.**
`resume()` ends a pause only when the newest plan event is a pause this module
made; the source must be one the authority register knows as the owner's word
(`rulings.author_kind = 'owner'`); and the run's digest becomes the digest the
owner accepted, written in the same unit as the state change.

Stdlib only, Python 3.10.

CLI (a real store, and the home as a document; the registry's seed drives
`watch()` and `resume()` themselves):

  python core/plan_watch.py --watch <path>
  python core/plan_watch.py --resume <path>
"""
import argparse
import datetime
import hashlib
import json
import os
import sys

_HERE = os.path.dirname(os.path.abspath(__file__))
if _HERE not in sys.path:
    sys.path.insert(0, _HERE)

import gate_base  # noqa: E402
import interfaces as ifc  # noqa: E402
import ledger as ledger_module  # noqa: E402
import plan_home  # noqa: E402

INTERFACE = "PlanWatch"
SCHEMA = "bvh.plan_watch/v1"

# The controls this module ships; core/control_registry.py scans it.
CONTROLS = ("ctl-pln-5-plan-watch", "ctl-pln-5-plan-resume")

UNCHANGED = "unchanged"
MATERIAL = "material"
UNREADABLE = "unreadable"
RESUMED = "resumed"
REVERTED = "reverted"

PLAN_WATCH_REFUSED = "plan_watch_refused"
PLAN_PAUSE_OWNER_ONLY = "plan_pause_owner_only"

ENTITY = "plan_watch"
PAUSED = "PAUSED"
ACTIVE = "ACTIVE"

DIGEST_MOVED = "digest_moved"
LOCATOR_MOVED = "locator_moved"
PLAN_REMOVED = "plan_removed"


class PlanRefused(RuntimeError):
    """A watch or a resume this module will not do, with the reason found."""

    def __init__(self, code, detail=None, call=None):
        self.code = code
        self.detail = detail
        self.call = call
        super().__init__(f"{INTERFACE}.{call or 'call'} refused: {code}"
                         + (f": {detail}" if detail else ""))


class Watch(object):
    """One tick's answer, and what the ledger now holds because of it."""

    __slots__ = ("status", "run_id", "ticket_key", "run_digest", "digest_now",
                 "locator_now", "reasons", "read_at", "run_state", "event_id",
                 "recorded", "detail", "owner_source_id", "accepted_digest",
                 "cause")

    def __init__(self, status, run_id=None, ticket_key=None, run_digest=None,
                 digest_now=None, locator_now=None, reasons=(), read_at=None,
                 run_state=None, event_id=None, recorded=False, detail=None,
                 owner_source_id=None, accepted_digest=None, cause=None):
        self.status = status
        self.run_id = run_id
        self.ticket_key = ticket_key
        self.run_digest = run_digest
        self.digest_now = digest_now
        self.locator_now = locator_now
        self.reasons = tuple(reasons)
        self.read_at = read_at
        self.run_state = run_state
        self.event_id = event_id
        self.recorded = recorded
        self.detail = detail
        self.owner_source_id = owner_source_id
        self.accepted_digest = accepted_digest
        self.cause = cause

    @property
    def material(self):
        return self.status == MATERIAL

    def as_dict(self):
        return {"schema": SCHEMA, "status": self.status, "run_id": self.run_id,
                "ticket_key": self.ticket_key, "run_digest": self.run_digest,
                "digest_now": self.digest_now, "locator_now": self.locator_now,
                "reasons": list(self.reasons), "read_at": self.read_at,
                "run_state": self.run_state, "event_id": self.event_id,
                "recorded": self.recorded, "detail": self.detail,
                "owner_source_id": self.owner_source_id,
                "accepted_digest": self.accepted_digest, "cause": self.cause}


def _utc(at):
    if at:
        return str(at)
    return datetime.datetime.now(datetime.timezone.utc).strftime(
        "%Y-%m-%dT%H:%M:%S")


def _event_id(kind, run_id, value):
    seed = "%s:%s:%s" % (kind, run_id, value or "")
    return "plan-watch-" + hashlib.sha256(seed.encode("utf-8")).hexdigest()[:24]


def _run(store, conn, run_id):
    row = conn.execute("SELECT * FROM runs WHERE id=?", (run_id,)).fetchone()
    if row is None:
        raise PlanRefused("plan_watch_refused", "no run %r" % (run_id,),
                          call="run")
    return dict(row)


def run_digest(conn, run_id):
    """The plan digest this run started on, as its own events carry it (R5)."""
    for row in conn.execute(
            "SELECT payload FROM events WHERE entity_type='run' AND "
            "entity_id=? ORDER BY seq DESC", (run_id,)).fetchall():
        try:
            payload = json.loads(row[0] or "{}")
        except ValueError:
            continue
        digest = payload.get("plan_digest") if isinstance(payload, dict) else None
        if isinstance(digest, str) and digest.strip():
            return digest
    return None


def plan_event(conn, run_id):
    """The newest `plan_watch` event for the run, as a dict, or None."""
    row = conn.execute(
        "SELECT payload, id FROM events WHERE entity_type=? AND "
        "entity_id=? ORDER BY seq DESC LIMIT 1", (ENTITY, run_id)).fetchone()
    if row is None:
        return None
    try:
        payload = json.loads(row[0] or "{}")
    except ValueError:
        return None
    if not isinstance(payload, dict):
        return None
    payload["event_id"] = row[1]
    return payload


def _pause_is_plan(payload):
    return bool(payload) and payload.get("status") == MATERIAL \
        and payload.get("cause") == "plan_change"


def _record(store, conn, run_id, ticket_key, payload, at, value):
    event = ifc.Event(
        event_id=_event_id(payload.get("status", "event"), run_id, value),
        kind="decision", entity_type=ENTITY, entity_id=run_id, at=at,
        actor="governor", actor_role="governor", ticket_key=ticket_key,
        run_id=run_id, evidence_hash=payload.get("digest_now") or
        payload.get("run_digest"),
        payload=payload)
    store.append(conn, event,
                 store.current_revision(conn, ENTITY, run_id))
    return event.event_id


def material(run_digest_value, plan):
    """Why the home is not the plan the run started on: a list, or []."""
    if plan is None:
        return [PLAN_REMOVED]
    reasons = []
    if plan.digest != run_digest_value:
        reasons.append(DIGEST_MOVED)
    return reasons


def watch(adapter, store, conn, run_id, *, at="", home=None):
    """One tick: compare the home with the digest the run started on."""
    if not isinstance(run_id, str) or not run_id.strip():
        raise ifc.InterfaceRefused(INTERFACE, "watch", ifc.ARGUMENT_MISSING,
                                   "a run id")
    at = _utc(at)
    run = _run(store, conn, run_id)
    ticket = run["ticket_key"]
    started = run_digest(conn, run_id)
    if started is None:
        raise PlanRefused("plan_watch_refused", "the run %r records no plan "
                          "digest in its events, so there is nothing to compare "
                          "the home with (S7a-B's dispatch writes it when the "
                          "run starts)" % (run_id,), call="watch")

    if home is None:
        try:
            raw = adapter.read_plan(ticket)
        except ifc.InterfaceRefused as exc:
            return Watch(UNREADABLE, run_id=run_id, ticket_key=ticket,
                         run_digest=started, read_at=at,
                         run_state=run["state"],
                         detail="the plan could not be read (%s: %s); the run "
                                "goes on and the next tick reads again"
                                % (exc.code, exc.detail or "no detail"))
        try:
            home = plan_home.view(raw, call="watch")
        except plan_home.PlanRefused as exc:
            return Watch(UNREADABLE, run_id=run_id, ticket_key=ticket,
                         run_digest=started, read_at=at,
                         run_state=run["state"], detail=exc.detail)

    reasons = material(started, home)
    answer = Watch(UNCHANGED if not reasons else MATERIAL, run_id=run_id,
                   ticket_key=ticket, run_digest=started,
                   digest_now=home.digest if home is not None else None,
                   locator_now=home.locator if home is not None else None,
                   reasons=reasons, read_at=at, run_state=run["state"],
                   cause="plan_change" if reasons else None)
    last = plan_event(conn, run_id)

    if not reasons:
        if _pause_is_plan(last) and last.get("digest_now") != started:
            # the owner put the plan back; the pause stays, and the revert is
            # recorded once so the ledger is not silent about it
            key = "revert|%s" % started
            existing = conn.execute(
                "SELECT 1 FROM events WHERE entity_type=? AND entity_id=? AND "
                "id=?", (ENTITY, run_id,
                         _event_id(REVERTED, run_id, key))).fetchone()
            if existing is None:
                payload = {"status": REVERTED, "cause": "owner_reverted",
                           "run_digest": started, "digest_now": started,
                           "read_at": at,
                           "detail": "the home is back at the digest the run "
                                     "started on; the pause stays until the "
                                     "owner resumes"}
                answer.event_id = _record(store, conn, run_id, ticket, payload,
                                          at, key)
                answer.recorded = True
                answer.status = REVERTED
        return answer

    if run["state"] not in (ACTIVE, PAUSED):
        raise PlanRefused("plan_watch_refused", "the run is %s and cannot be "
                          "paused; the plan changed and this run is not one a "
                          "pause applies to" % (run["state"],), call="watch")
    if _pause_is_plan(last) and last.get("digest_now") == answer.digest_now \
            and answer.digest_now is not None:
        return answer              # this change is already recorded

    payload = {"status": MATERIAL, "cause": "plan_change",
               "reasons": list(reasons), "run_digest": started,
               "digest_now": answer.digest_now,
               "locator_now": answer.locator_now, "read_at": at,
               "owner_act_required": True}
    if run["state"] == PAUSED and not _pause_is_plan(last):
        payload["paused_elsewhere"] = (last or {}).get("cause") or "not a plan"
        answer.event_id = _record(store, conn, run_id, ticket, payload, at,
                                  "%s|%s" % (answer.digest_now,
                                             store.current_revision(
                                                 conn, ENTITY, run_id)))
        answer.recorded = True
        return answer
    with store.unit(conn):
        if run["state"] == ACTIVE:
            store.advance_run(conn, run_id, PAUSED,
                              store.current_revision(conn, "run", run_id),
                              at=at, reason="the plan changed: %s"
                             % ", ".join(reasons))
            payload["state_from"] = ACTIVE
            payload["state_to"] = PAUSED
        answer.event_id = _record(store, conn, run_id, ticket, payload, at,
                                  "%s|%s" % (answer.digest_now,
                                             store.current_revision(
                                                 conn, ENTITY, run_id)))
    answer.recorded = True
    answer.run_state = PAUSED if run["state"] == ACTIVE else run["state"]
    return answer


def resume(store, conn, run_id, owner_source_id, *, at=""):
    """End a plan pause — only the owner's word, only a plan pause (R5)."""
    if not isinstance(run_id, str) or not run_id.strip():
        raise ifc.InterfaceRefused(INTERFACE, "resume", ifc.ARGUMENT_MISSING,
                                   "a run id")
    at = _utc(at)
    run = _run(store, conn, run_id)
    last = plan_event(conn, run_id)
    if not _pause_is_plan(last) or last.get("status") == RESUMED:
        raise PlanRefused("plan_watch_refused", "the run %r has no open plan "
                          "pause; only a pause this module made is ended by "
                          "resume" % (run_id,), call="resume")
    if run["state"] != PAUSED:
        raise PlanRefused("plan_watch_refused", "the run is %s, not paused"
                          % (run["state"],), call="resume")
    if not isinstance(owner_source_id, str) or not owner_source_id.strip():
        raise PlanRefused("plan_pause_owner_only", "a pause ends only by the "
                          "owner's act: the resume names the owner channel's "
                          "source id, and %r is not one" % (owner_source_id,),
                          call="resume")
    owner = conn.execute("SELECT 1 FROM rulings WHERE source_id=? AND "
                         "author_kind='owner' LIMIT 1",
                         (owner_source_id,)).fetchone()
    if owner is None:
        raise PlanRefused("plan_pause_owner_only", "the authority register does "
                          "not know %r as the owner's word; only a person the "
                          "register knows as owner ends a pause"
                          % (owner_source_id,), call="resume")
    accepted = last.get("digest_now")
    with store.unit(conn):
        store.append(conn, ifc.Event(
            event_id=_event_id("accepted", run_id, "%s|%s"
                               % (accepted, owner_source_id)),
            kind="decision", entity_type="run", entity_id=run_id, at=at,
            actor="governor", actor_role="governor", ticket_key=run["ticket_key"],
            run_id=run_id, evidence_hash=accepted,
            payload={"plan_digest": accepted, "cause": "owner_accepted",
                     "owner_source_id": owner_source_id}),
            store.current_revision(conn, "run", run_id))
        store.advance_run(conn, run_id, ACTIVE,
                          store.current_revision(conn, "run", run_id), at=at,
                          reason="the plan pause ended by the owner's act (%s)"
                                 % owner_source_id)
        payload = {"status": RESUMED, "cause": "owner_act",
                   "owner_source_id": owner_source_id,
                   "accepted_digest": accepted,
                   "run_digest": accepted, "read_at": at,
                   "state_from": PAUSED, "state_to": ACTIVE}
        event_id = _record(store, conn, run_id, run["ticket_key"], payload, at,
                           "%s|%s" % (accepted,
                                      store.current_revision(conn, ENTITY,
                                                             run_id)))
    return Watch(RESUMED, run_id=run_id, ticket_key=run["ticket_key"],
                 run_digest=accepted, digest_now=accepted, read_at=at,
                 run_state=ACTIVE, event_id=event_id, recorded=True,
                 owner_source_id=owner_source_id, accepted_digest=accepted,
                 cause="owner_act")


# -- the CLI ---------------------------------------------------------------
#
# The registry's seed drives `watch()` and `resume()` themselves over a real
# store; `_DocumentHome` is the seed's home, used by nothing the governor calls.

class _DocumentHome(object):
    """A home a seed document holds, as the adapter would answer it."""

    def __init__(self, plan):
        self.plan = plan

    def read_plan(self, key):
        if self.plan is not None:
            return self.plan
        return ifc.PlanView(locator="", digest="", version="", body=None)


def _scene(document):
    """A store a seed document describes, built with the shipped calls only."""
    import incidents
    import incidents_migrate
    import tempfile

    folder = tempfile.mkdtemp(prefix="pln-watch-")
    db = os.path.join(folder, "control.db")
    ticket = document["ticket"]["key"]
    store = ledger_module.Ledger.create(db)
    conn = store.connection()
    store.create_ticket(conn, ticket, document["ticket"].get("title")
                        or "a seed ticket")
    incidents_migrate.import_no_source(conn, None, actor="seed-operator",
                                       source_id="seed-1",
                                       role=incidents.ROLE_OWNER)
    run = document.get("run") or {}
    run_id = run.get("id") or "RUN-1"
    store.open_run(conn, run_id, ticket, at="2026-12-24T00:00:00")
    store.advance_run(conn, run_id, "ACTIVE", 1, at="2026-12-24T00:01:00")
    if run.get("plan_digest"):
        store.append(conn, ifc.Event(
            event_id="seed-run-start-" + hashlib.sha256(
                run_id.encode("utf-8")).hexdigest()[:12],
            kind="decision", entity_type="run", entity_id=run_id,
            at="2026-12-24T00:01:00", ticket_key=ticket, run_id=run_id,
            evidence_hash=run["plan_digest"],
            payload={"plan_digest": run["plan_digest"],
                     "cause": "dispatch_start"}),
            store.current_revision(conn, "run", run_id))
    plan = document.get("current_plan")
    if isinstance(plan, dict) and plan.get("digest"):
        plan_home.record_current(
            store, conn, ticket, digest=plan["digest"],
            locator=plan.get("locator") or "", version=plan.get("version") or "",
            author_source=plan.get("author_source") or "owner",
            cause="seed", at="2026-12-24T00:02:00")
    paused = run.get("paused_for_plan_digest")
    if paused:
        store.advance_run(conn, run_id, "PAUSED",
                          store.current_revision(conn, "run", run_id),
                          at="2026-12-24T00:03:00",
                          reason="the plan changed: digest_moved")
        import grant_register
        _record(store, conn, run_id, ticket,
                {"status": MATERIAL, "cause": "plan_change",
                 "reasons": [DIGEST_MOVED],
                 "run_digest": run.get("plan_digest") or "",
                 "digest_now": paused, "locator_now": "", "read_at":
                 "2026-12-24T00:03:00", "owner_act_required": True},
                "2026-12-24T00:03:00", paused)
    for ruling in document.get("rulings") or []:
        import grant_register
        ledger_store = store
        grant_register.AuthorityRegister(ledger_store).record_ruling(
            ifc.Ruling(ruling_id=ruling["id"], kind="owner_rule",
                       text=ruling.get("text") or "the owner's word",
                       text_hash="h" * 64, source_id=ruling["source_id"],
                       author_kind="owner"))
    store.close()
    return ledger_module.Ledger.open(db), run_id


def classify(document, resume_act=False):
    """The CLI's answer over a document (see `_DocumentHome`)."""
    if not isinstance(document, dict):
        raise ifc.InterfaceRefused(INTERFACE, "classify", ifc.SCHEMA_REFUSED,
                                   "the document is an object")
    unknown = sorted(set(document) - {"schema", "ticket", "run", "current_plan",
                                      "current", "owner_source_id", "store",
                                      "rulings"})
    if unknown:
        raise ifc.InterfaceRefused(INTERFACE, "classify", ifc.SCHEMA_REFUSED,
                                   "unknown key: %s" % unknown)
    ticket = document.get("ticket") or {}
    if not isinstance(ticket, dict) or not isinstance(ticket.get("key"), str):
        raise ifc.InterfaceRefused(INTERFACE, "classify", ifc.SCHEMA_REFUSED,
                                   "ticket.key is required")
    run = document.get("run")
    if run is not None:
        if not isinstance(run, dict) or not isinstance(run.get("id"), str):
            raise ifc.InterfaceRefused(INTERFACE, "classify",
                                       ifc.SCHEMA_REFUSED,
                                       "run is an object with an id")
    _document_plan(document.get("current"))
    _document_plan(document.get("current_plan"),
                   keys=("locator", "digest", "version", "author_source"))
    return document


def _document_plan(row, keys=("locator", "digest", "version", "body")):
    if row is None:
        return None
    if not isinstance(row, dict):
        raise ifc.InterfaceRefused(INTERFACE, "classify", ifc.SCHEMA_REFUSED,
                                   "a plan is an object or absent")
    unknown = sorted(set(row) - set(keys))
    if unknown:
        raise ifc.InterfaceRefused(INTERFACE, "classify", ifc.SCHEMA_REFUSED,
                                   "unknown plan key: %s" % unknown)
    for name in ("locator", "digest", "version"):
        value = row.get(name, "")
        if value is not None and not isinstance(value, str):
            raise ifc.InterfaceRefused(
                INTERFACE, "classify", ifc.SCHEMA_REFUSED,
                "plan.%s is text, not a %s" % (name, type(value).__name__))
    plan = ifc.PlanView(locator=row.get("locator") or "",
                        digest=row.get("digest") or "",
                        version=row.get("version") or "",
                        body=row.get("body"))
    return plan_home.view(plan, call="classify")


def main(argv=None):
    parser = argparse.ArgumentParser(
        description="One plan watch, or an owner's resume, over a real store.")
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--watch", metavar="PATH")
    group.add_argument("--resume", metavar="PATH")
    args = parser.parse_args(sys.argv[1:] if argv is None else list(argv))
    path = args.watch or args.resume
    try:
        document = gate_base.read_json_file(path, name="watch")
        classify(document, resume_act=args.resume is not None)
        store, run_id = _scene(document)
        try:
            conn = store.connection()
            if args.resume is not None:
                answer = resume(store, conn, run_id,
                                document.get("owner_source_id"),
                                at="2026-12-24T00:30:00")
            else:
                home = _DocumentHome(_document_plan(document.get("current")))
                answer = watch(home, store, conn, run_id,
                               at="2026-12-24T00:30:00")
        finally:
            store.close()
    except gate_base.InputRefused as exc:
        print(json.dumps({"ok": False, "code": exc.code, "detail": str(exc),
                          "counts": exc.counts}, indent=2))
        return 1
    except PlanRefused as exc:
        print(json.dumps({"ok": False, "code": exc.code, "call": exc.call,
                          "detail": exc.detail}, indent=2))
        return 1
    except ifc.InterfaceRefused as exc:
        print(json.dumps({"ok": False, "code": exc.code, "field": exc.call,
                          "detail": exc.detail}, indent=2))
        return 1
    report = answer.as_dict()
    report["ok"] = True
    print(json.dumps(report, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    sys.exit(main())
