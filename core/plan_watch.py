#!/usr/bin/env python3
"""plan_watch — PLN-5: a material plan change pauses the run, and only the owner ends it.

One tick compares the plan the ledger published with the plan the ticket holds
now, and answers one of three things:

  * **unchanged** — the same locator and the same digest. A label, a comment or
    any other ticket edit that leaves the plan alone is this answer, and the
    run goes on;
  * **material** — the digest moved, the plan is gone, or the same body now
    lives under a new locator. The locator is material on its own because a
    dispatch is bound to locator **and** digest (PLN-4): a re-comment of the
    same words is a different plan to the run that is coding one. The run is
    paused (`runs.state` PAUSED, the schema's own state) and one `decision`
    event records the digest before, the digest read now, both locators and
    when they were read — that read is the re-verification, and it never
    adopts the new plan: the published `plans` row is left exactly as it was
    published;
  * **unreadable** — `read_plan` refused (any code). Under the lead's ruling of
    2026-12-24 a home with no plan is an empty `PlanView`, not a refusal, so a
    refusal means "not known": that is neither a change nor a pass. The run
    keeps running, nothing is recorded, and the next tick reads again. Pausing
    on a failed read would stop every run at the first network fault and
    recording "unchanged" would be a lie.

**The pause ends by the owner's act.** `resume` needs an owner source id and
refuses without one (`plan_pause_owner_only`); the watcher never resumes on its
own, so a run stays paused until the owner has accepted the new plan (usually
by publishing it again through PLN-3, then resuming). The event that ends the
pause carries the source, so the ledger says who ended it.

Stdlib only, Python 3.10.

CLI (the decision, without a store):

  python core/plan_watch.py --watch <path>     the tick's answer
  python core/plan_watch.py --resume <path>    is this an owner's act?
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

INTERFACE = "PlanWatch"
SCHEMA = "bvh.plan_watch/v1"

# The controls this module ships; core/control_registry.py scans it.
CONTROLS = ("ctl-pln-5-plan-watch",)

UNCHANGED = "unchanged"
MATERIAL = "material"
UNREADABLE = "unreadable"
RESUMED = "resumed"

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

    __slots__ = ("status", "run_id", "ticket_key", "digest_before",
                 "digest_now", "locator_before", "locator_now", "reasons",
                 "read_at", "run_state", "event_id", "recorded", "detail",
                 "owner_source_id")

    def __init__(self, status, run_id=None, ticket_key=None,
                 digest_before=None, digest_now=None, locator_before=None,
                 locator_now=None, reasons=(), read_at=None, run_state=None,
                 event_id=None, recorded=False, detail=None,
                 owner_source_id=None):
        self.status = status
        self.run_id = run_id
        self.ticket_key = ticket_key
        self.digest_before = digest_before
        self.digest_now = digest_now
        self.locator_before = locator_before
        self.locator_now = locator_now
        self.reasons = tuple(reasons)
        self.read_at = read_at
        self.run_state = run_state
        self.event_id = event_id
        self.recorded = recorded
        self.detail = detail
        self.owner_source_id = owner_source_id

    @property
    def material(self):
        return self.status == MATERIAL

    def as_dict(self):
        return {"schema": SCHEMA, "status": self.status, "run_id": self.run_id,
                "ticket_key": self.ticket_key,
                "digest_before": self.digest_before,
                "digest_now": self.digest_now,
                "locator_before": self.locator_before,
                "locator_now": self.locator_now, "reasons": list(self.reasons),
                "read_at": self.read_at, "run_state": self.run_state,
                "event_id": self.event_id, "recorded": self.recorded,
                "detail": self.detail, "owner_source_id": self.owner_source_id}

    def __repr__(self):
        return (f"Watch(status={self.status!r}, run={self.run_id!r}, "
                f"reasons={list(self.reasons)!r})")


def material(published, plan):
    """Why the plan now is not the plan that was published: a list, or [].

    `published` is the ledger's VERIFIED row (locator, digest); `plan` is the
    `PlanView` read now, or None for a home that no longer holds one. A row's
    dict and a view's field read the same way, so the CLI's documents and the
    adapter's answer share this one comparison.
    """
    if plan is None:
        return [PLAN_REMOVED]
    reasons = []
    if _field(plan, "digest") != published["digest"]:
        reasons.append(DIGEST_MOVED)
    if _field(plan, "locator") != published["locator"]:
        reasons.append(LOCATOR_MOVED)
    return reasons


def _field(plan, name):
    if isinstance(plan, dict):
        return plan.get(name)
    return getattr(plan, name, None)


def owner_act(owner_source_id):
    """Whether a resume names the owner's act: a non-empty source id."""
    if not isinstance(owner_source_id, str) or not owner_source_id.strip():
        raise PlanRefused("plan_pause_owner_only", "a pause ends only by the owner's act: the resume names the owner "
            "channel's source id, and %r is not one" % (owner_source_id,), call="resume")
    return owner_source_id


def _utc(at):
    if at:
        return str(at)
    return datetime.datetime.now(datetime.timezone.utc).strftime(
        "%Y-%m-%dT%H:%M:%S")


def _event_id(verb, run_id, value):
    seed = "%s:%s:%s" % (verb, run_id, value or "")
    return "plan-watch-" + hashlib.sha256(seed.encode("utf-8")).hexdigest()[:24]


def _run(store, conn, run_id):
    row = conn.execute("SELECT * FROM runs WHERE id=?", (run_id,)).fetchone()
    if row is None:
        raise PlanRefused("plan_watch_refused", "no run %r" % (run_id,),
                          call="run")
    return dict(row)


def verified_plan(conn, ticket_key):
    """The ticket's newest VERIFIED plan row, or None (PLN-1's locator+digest)."""
    row = conn.execute(
        "SELECT * FROM plans WHERE ticket_key=? AND state='VERIFIED' "
        "ORDER BY rowid DESC LIMIT 1", (ticket_key,)).fetchone()
    return dict(row) if row is not None else None


def _reasons_recorded(conn, run_id):
    """The reason sets already recorded for this run, newest last."""
    out = []
    for row in conn.execute(
            "SELECT payload FROM events WHERE entity_type=? AND entity_id=? "
            "ORDER BY seq", (ENTITY, run_id)).fetchall():
        try:
            payload = json.loads(row[0] or "{}")
        except ValueError:
            continue
        if payload.get("status") == MATERIAL:
            out.append(tuple(payload.get("reasons") or ()))
    return out


def watch(adapter, store, conn, run_id, *, at=""):
    """One tick: compare the published plan with the ticket's plan, and pause."""
    if not isinstance(run_id, str) or not run_id.strip():
        raise ifc.InterfaceRefused(INTERFACE, "watch", ifc.ARGUMENT_MISSING,
                                   "a run id")
    at = _utc(at)
    run = _run(store, conn, run_id)
    ticket_key = run["ticket_key"]
    published = verified_plan(conn, ticket_key)
    if published is None:
        raise PlanRefused("plan_watch_refused", "%r has no verified plan to watch: a run codes only a published "
            "plan (PLN-3), so there is nothing a change could be measured "
            "against" % (ticket_key,), call="watch")

    try:
        plan = adapter.read_plan(ticket_key)
    except ifc.InterfaceRefused as exc:
        return Watch(UNREADABLE, run_id=run_id, ticket_key=ticket_key,
                     digest_before=published["digest"],
                     locator_before=published["locator"], read_at=at,
                     run_state=run["state"],
                     detail="the plan could not be read (%s: %s); the run "
                            "goes on and the next tick reads again"
                            % (exc.code, exc.detail or "no detail"))
    if plan is not None:
        locator = (getattr(plan, "locator", "") or "").strip()
        digest = (getattr(plan, "digest", "") or "").strip()
        if not locator and not digest:
            plan = None            # the home holds no plan now: removed
        elif not locator or not digest:
            return Watch(UNREADABLE, run_id=run_id, ticket_key=ticket_key,
                         digest_before=published["digest"],
                         locator_before=published["locator"], read_at=at,
                         run_state=run["state"],
                         detail="the plan home answered half a plan (locator "
                                "%r, digest %r); that is not a change this "
                                "tick can act on"
                                % (getattr(plan, "locator", None),
                                   getattr(plan, "digest", None)))

    reasons = material(published, plan)
    digest_now = _field(plan, "digest") if plan is not None else None
    locator_now = _field(plan, "locator") if plan is not None else None
    answer = Watch(UNCHANGED if not reasons else MATERIAL, run_id=run_id,
                   ticket_key=ticket_key, digest_before=published["digest"],
                   digest_now=digest_now,
                   locator_before=published["locator"],
                   locator_now=locator_now, reasons=reasons, read_at=at,
                   run_state=run["state"])
    if not reasons:
        return answer

    if run["state"] not in (ACTIVE, PAUSED):
        raise PlanRefused("plan_watch_refused", "the run is %s and cannot be paused; the plan changed and this "
            "run is not one a pause applies to" % (run["state"],), call="watch")
    already = tuple(reasons) in _reasons_recorded(conn, run_id)
    if run["state"] == PAUSED and already:
        # the change was recorded when the run paused; a second tick with the
        # same change names nothing new
        return answer

    if run["state"] == ACTIVE:
        store.advance_run(conn, run_id, PAUSED,
                          store.current_revision(conn, "run", run_id), at=at,
                          reason="the published plan changed: %s"
                                 % ", ".join(reasons))
    # One event per change: also written for a run that is already paused with
    # no record of why — a kill between the state and the event leaves exactly
    # that, and the next tick finishes it rather than leaving it unrecorded.
    revision = store.current_revision(conn, ENTITY, run_id)
    event = ifc.Event(
        event_id=_event_id(MATERIAL, run_id, str(revision)),
        kind="decision", entity_type=ENTITY, entity_id=run_id, at=at,
        actor="governor", actor_role="governor", ticket_key=ticket_key,
        run_id=run_id, evidence_hash=published["digest"],
        payload={"status": MATERIAL, "reasons": list(reasons),
                 "state_from": ACTIVE, "state_to": PAUSED,
                 "digest_before": published["digest"], "digest_now": digest_now,
                 "locator_before": published["locator"],
                 "locator_now": locator_now, "read_at": at,
                 "owner_act_required": True})
    store.append(conn, event,
                 store.current_revision(conn, ENTITY, run_id))
    answer.run_state = PAUSED
    answer.event_id = event.event_id
    answer.recorded = True
    return answer


def resume(store, conn, run_id, owner_source_id, *, at=""):
    """End a pause — only with the owner's act, and only a paused run."""
    if not isinstance(run_id, str) or not run_id.strip():
        raise ifc.InterfaceRefused(INTERFACE, "resume", ifc.ARGUMENT_MISSING,
                                   "a run id")
    owner_act(owner_source_id)
    at = _utc(at)
    run = _run(store, conn, run_id)
    if run["state"] != PAUSED:
        raise PlanRefused("plan_watch_refused", "the run is %s, not paused; there is no plan pause to end"
            % (run["state"],), call="resume")
    store.advance_run(conn, run_id, ACTIVE,
                      store.current_revision(conn, "run", run_id), at=at,
                      reason="the plan pause ended by the owner's act (%s)"
                             % owner_source_id)
    revision = store.current_revision(conn, ENTITY, run_id)
    event = ifc.Event(
        event_id=_event_id(RESUMED, run_id, str(revision)),
        kind="decision", entity_type=ENTITY, entity_id=run_id, at=at,
        actor="governor", actor_role="governor",
        ticket_key=run["ticket_key"], run_id=run_id,
        payload={"status": RESUMED, "owner_source_id": owner_source_id,
                 "state_from": PAUSED, "state_to": ACTIVE})
    store.append(conn, event,
                 store.current_revision(conn, ENTITY, run_id))
    return Watch(RESUMED, run_id=run_id, ticket_key=run["ticket_key"],
                 read_at=at, run_state=ACTIVE, event_id=event.event_id,
                 recorded=True, owner_source_id=owner_source_id)


def _plan_row(row):
    if row is None:
        return None
    if not isinstance(row, dict):
        raise ifc.InterfaceRefused(INTERFACE, "classify", ifc.SCHEMA_REFUSED,
                                   "a plan is an object or absent")
    unknown = sorted(set(row) - {"locator", "digest", "version", "body"})
    if unknown:
        raise ifc.InterfaceRefused(INTERFACE, "classify", ifc.SCHEMA_REFUSED,
                                   "unknown plan key: %s" % unknown)
    for name in ("locator", "digest", "version"):
        value = row.get(name)
        if value is not None and not isinstance(value, str):
            raise ifc.InterfaceRefused(
                INTERFACE, "classify", ifc.SCHEMA_REFUSED,
                "plan.%s is text or absent, not a %s"
                % (name, type(value).__name__))
    return row


def classify(document, resume_act=False):
    """The CLI's answer: the tick's decision, or whether a resume is an act."""
    if not isinstance(document, dict):
        raise ifc.InterfaceRefused(INTERFACE, "classify", ifc.SCHEMA_REFUSED,
                                   "the document is an object")
    allowed = {"schema", "published", "current", "owner_source_id"}
    unknown = sorted(set(document) - allowed)
    if unknown:
        raise ifc.InterfaceRefused(INTERFACE, "classify", ifc.SCHEMA_REFUSED,
                                   "unknown key: %s" % unknown)
    if resume_act:
        owner_act(document.get("owner_source_id"))
        return {"schema": SCHEMA, "resumable": True,
                "owner_source_id": document["owner_source_id"]}
    published = _plan_row(document.get("published"))
    if published is None or not published.get("digest"):
        raise ifc.InterfaceRefused(INTERFACE, "classify", ifc.SCHEMA_REFUSED,
                                   "published is a plan with a digest")
    current = _plan_row(document.get("current"))
    reasons = material(published, current)
    return {"schema": SCHEMA, "status": UNCHANGED if not reasons else MATERIAL,
            "reasons": reasons, "digest_before": published.get("digest"),
            "digest_now": (current or {}).get("digest"),
            "locator_before": published.get("locator"),
            "locator_now": (current or {}).get("locator")}


def main(argv=None):
    parser = argparse.ArgumentParser(
        description="Answer one plan watch: unchanged, material, or an owner's "
                    "resume.")
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--watch", metavar="PATH")
    group.add_argument("--resume", metavar="PATH")
    args = parser.parse_args(sys.argv[1:] if argv is None else list(argv))
    path = args.watch or args.resume
    try:
        document = gate_base.read_json_file(path, name="watch")
        answer = classify(document, resume_act=args.resume is not None)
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
    answer["ok"] = True
    print(json.dumps(answer, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    sys.exit(main())
