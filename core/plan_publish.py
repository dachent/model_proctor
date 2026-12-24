#!/usr/bin/env python3
"""plan_publish — PLN-3: write the plan to the ticket, read it back, record it.

A plan is published when four facts are true, and the record says so only
then:

  1. the project's `data_policy` opens the **plan** surface
     (`core/project_config.py::may_publish`, the one validated policy);
  2. the plan text carries no shape the project refuses to publish
     (`outbound_shape.shape_hit`, the one shape layer — the scan engine is the
     gate's job, this is the plan text's own);
  3. the write passes `OutboundGate.gated_tracker`, so the incident gate and
     the project's `data_policy` scan both see it; this module binds the gate
     itself, so a bare adapter never reaches a write (STO-6);
  4. a **fresh read** of the plan is the same text, under the one
     normalisation for CRLF and LF. The `Delivery` the adapter returns is not
     evidence: a tracker that answers "written" and keeps the old text is
     `unverified` (D3), and so is a read-back with no digest on it.

**The race.** The publish goes over the version that was read
(`publish_plan(..., expected_version)`), so a moved version is
`VERSION_CONFLICT`; the loser's body is returned intact, the tracker's text is
left as it is and no ledger row claims a publish. An adapter that ignores
`expected_version` is caught by leg 4, which needs no co-operation from the
platform (A06).

**Dispatch.** "Never code an unpublished plan" is `require_published`: it
reads the ledger on the caller's connection, and only a VERIFIED row for the
ticket whose digest is the one asked for is a plan. A DRAFT row — a plan the
planner lane drafted and nobody published — is not.

Recording one plan, once: `plans` has `UNIQUE (ticket_key, digest)`, so a
plan goes from the draft row to VERIFIED in place when the platform states the
same digest, and a platform digest of its own supersedes the draft (new row).
The plans row's locator follows the plan across that publish through
`Ledger.advance_plan(..., locator=...)`, which takes a locator only on the step
to PUBLISHED; nothing here updates `plans` itself.

Stdlib only, Python 3.10.

CLI (one plan as read, and the config it would be published under; no adapter,
no ledger):

  python core/plan_publish.py --plan <path>
"""
import argparse
import datetime
import hashlib
import json
import os
import re
import sys

_HERE = os.path.dirname(os.path.abspath(__file__))
if _HERE not in sys.path:
    sys.path.insert(0, _HERE)
_PKG = os.path.join(os.path.dirname(_HERE), "packages", "arguspilot")
if _PKG not in sys.path:
    sys.path.insert(0, _PKG)

import gate_base  # noqa: E402
import interfaces as ifc  # noqa: E402
import outbound_shape  # noqa: E402
import plan_home  # noqa: E402
import project_config  # noqa: E402

INTERFACE = "PlanPublish"
SCHEMA = "bvh.plan_publish/v1"

# The controls this module ships; core/control_registry.py scans it.
CONTROLS = ("ctl-pln-3-plan-publish",)

PUBLISHED = "published"
CONFLICT = "conflict"
UNVERIFIED = "unverified"

#: The outbound surface a plan goes out on (`core/scan_engine.py`).
SURFACE = "plan"
PLAN_PUBLISH_REFUSED = "plan_publish_refused"

ENTITY = "plan_publish"
VERSION = re.compile(r"v(\d+)\Z")


class PlanRefused(RuntimeError):
    """A plan this module will not publish or count, with the reason found."""

    def __init__(self, code, detail=None, call=None):
        self.code = code
        self.detail = detail
        self.call = call
        super().__init__(f"{INTERFACE}.{call or 'call'} refused: {code}"
                         + (f": {detail}" if detail else ""))


class Publication(object):
    """What one publish attempt did, and what the ledger now holds."""

    __slots__ = ("status", "ticket_key", "locator", "digest", "version", "body",
                 "detail", "plan_id", "recorded", "delivery")

    def __init__(self, status, ticket_key=None, locator=None, digest=None,
                 version=None, body=None, detail=None, plan_id=None,
                 recorded=False, delivery=None):
        self.status = status
        self.ticket_key = ticket_key
        self.locator = locator
        self.digest = digest
        self.version = version
        self.body = body
        self.detail = detail
        self.plan_id = plan_id
        self.recorded = recorded
        self.delivery = delivery

    @property
    def published(self):
        return self.status == PUBLISHED

    def as_dict(self):
        return {"schema": SCHEMA, "status": self.status,
                "ticket_key": self.ticket_key, "locator": self.locator,
                "digest": self.digest, "version": self.version,
                "plan_id": self.plan_id, "recorded": self.recorded,
                "detail": self.detail}

    def __repr__(self):
        return (f"Publication(status={self.status!r}, ticket={self.ticket_key!r}, "
                f"digest={self.digest!r})")


def publishable(config, body):
    """Whether this project may publish this plan text at all (before a write)."""
    if not isinstance(config, dict):
        raise PlanRefused("plan_publish_refused", "a validated project config is required (CFG-1)", call="publishable")
    if not project_config.may_publish(config, SURFACE):
        raise PlanRefused("plan_publish_refused", "the project's data_policy does not open the %r surface (STO-7); "
            "it opens %s" % (SURFACE,
                             sorted(project_config.publish_surfaces(config))), call="publishable")
    if not isinstance(body, str) or not body.strip():
        raise PlanRefused("plan_publish_refused", "there is no plan text to publish", call="publishable")
    hit = outbound_shape.shape_hit(body)
    if hit is not None:
        raise PlanRefused("plan_publish_refused", "the plan carries a shape the project refuses to publish (%s); "
            "nothing was written" % hit, call="publishable")
    return True


def next_version(current):
    """The version a plan publishes as, from the one it is at.

    The simple scheme (`v1`, `v2`, ...) is the only one this module advances by
    itself: any other version is the platform's own and the caller names the
    next one, rather than a guess being written over it.
    """
    if not current:
        return "v1"
    match = VERSION.match(str(current))
    if match is None:
        raise PlanRefused("plan_publish_refused", "the tracker's version %r is not one this module advances; name "
            "the next one (version=)" % (current,), call="next_version")
    return "v%d" % (int(match.group(1)) + 1)


def _utc(at):
    if at:
        return str(at)
    return datetime.datetime.now(datetime.timezone.utc).strftime(
        "%Y-%m-%dT%H:%M:%S")


def _plan_id(ticket_key, digest):
    return "plan-" + hashlib.sha256(
        ("%s:%s" % (ticket_key, digest)).encode("utf-8")).hexdigest()[:24]


def _event_id(ticket_key, digest, version):
    seed = "%s:%s:%s" % (ticket_key, digest, version)
    return "plan-publish-" + hashlib.sha256(seed.encode("utf-8")).hexdigest()[:24]


def _read_home(tracker, ticket_key):
    """The plan the home holds now: a `PlanView`, or None for none.

    Ruling of 2026-12-24: `PlanView(locator="", digest="", version=<what a
    first publish takes as expected_version>, body=None)` is the answer for a
    home with no plan. Any refusal means "not known": a publish over a home
    that could not be read would be a write on a guess, so it is refused.
    """
    try:
        view = tracker.read_plan(ticket_key)
    except ifc.InterfaceRefused as exc:
        raise PlanRefused("plan_publish_refused", "the plan home could not be read (%s: %s); nothing is published "
            "over a home that did not answer"
            % (exc.code, exc.detail or "no detail"), call="read_home") from None
    if view is None:
        raise PlanRefused("plan_publish_refused", "the adapter answered no PlanView at all", call="read_home")
    locator = (view.locator or "").strip()
    digest = (view.digest or "").strip()
    if not locator and not digest:
        return None, view.version
    if not locator or not digest:
        raise PlanRefused("plan_publish_refused", "the plan home answered half a plan (locator %r, digest %r); a "
            "publish will not write over that" % (view.locator, view.digest), call="read_home")
    return view, view.version


def _record(store, conn, ticket_key, published_digest, locator, version,
            intent_key, at):
    """One plan, one row: verified, or advanced to it. Returns (id, changed).

    The row moves to where the plan was published through the ledger's own
    `advance_plan(..., locator=...)`, accepted there only on the step to
    PUBLISHED (the lead's ruling of 2026-12-24: no UPDATE of `plans` outside
    `core/ledger.py`).
    """
    same = conn.execute(
        "SELECT * FROM plans WHERE ticket_key=? AND digest=?",
        (ticket_key, published_digest)).fetchone()
    drafts = conn.execute(
        "SELECT * FROM plans WHERE ticket_key=? AND state='DRAFT'",
        (ticket_key,)).fetchall()
    changed = False
    if same is not None:
        plan_id = same["id"]
        state = same["state"]
        if state in ("DRAFT", "PUBLISHED"):
            if state == "DRAFT":
                store.advance_plan(conn, plan_id, "PUBLISHED",
                                   store.current_revision(conn, "plan", plan_id),
                                   at=at, locator=locator)
            store.advance_plan(conn, plan_id, "VERIFIED",
                               store.current_revision(conn, "plan", plan_id),
                               at=at)
            changed = True
    else:
        plan_id = _plan_id(ticket_key, published_digest)
        store.record_plan(conn, plan_id, ticket_key, locator, published_digest,
                          state="VERIFIED", digest_source="read_back", at=at)
        changed = True
    for row in drafts:
        if row["id"] == plan_id:
            continue
        store.advance_plan(conn, row["id"], "SUPERSEDED",
                           store.current_revision(conn, "plan", row["id"]),
                           at=at)
        changed = True
    return plan_id, changed


def publish(gate, adapter, store, conn, ticket_key, body, config, *,
            version=None, intent_key=None, at=""):
    """Publish one plan text over the tracker's own version, and read it back."""
    if not isinstance(ticket_key, str) or not ticket_key.strip():
        raise ifc.InterfaceRefused(INTERFACE, "publish", ifc.ARGUMENT_MISSING,
                                   "a ticket key")
    publishable(config, body)
    at = _utc(at)
    tracker = gate.gated_tracker(adapter)
    current, first_version = _read_home(tracker, ticket_key)
    expected = current.version if current is not None else (first_version or "")
    new_version = version or next_version(expected)
    digest = plan_home.digest_of(body)
    intent_key = intent_key or "bvh:publish-%s:%s" % (ticket_key, digest[:16])
    outbound = ifc.PlanView(locator=current.locator if current is not None else "",
                            digest=digest, version=new_version, body=body)
    try:
        delivery = tracker.publish_plan(ticket_key, outbound, expected,
                                        intent_key)
    except ifc.InterfaceRefused as exc:
        if exc.code == ifc.VERSION_CONFLICT:
            try:
                winner, _first = _read_home(tracker, ticket_key)
                at_version = winner.version if winner is not None else "no plan"
            except PlanRefused:
                at_version = "unknown"
            return Publication(
                CONFLICT, ticket_key=ticket_key, digest=digest,
                version=new_version, body=body,
                detail=("the tracker's version moved under this publish: "
                        "expected %r, it is at %r (%s); the text here is "
                        "unchanged and nothing was recorded"
                        % (expected, at_version,
                           exc.detail or "version_conflict")))
        raise

    try:
        read_back = tracker.read_plan(ticket_key)
    except ifc.InterfaceRefused as exc:
        return Publication(
            UNVERIFIED, ticket_key=ticket_key, digest=digest,
            version=new_version, body=body, delivery=delivery,
            detail="the written plan could not be read back (%s: %s); nothing "
                   "is recorded as published, and the next attempt reads it "
                   "again" % (exc.code, exc.detail or "no detail"))
    try:
        tracker.validate_delivery(ticket_key, delivery)
    except ifc.InterfaceRefused as exc:
        return Publication(UNVERIFIED, ticket_key=ticket_key, digest=digest,
                           version=new_version, body=body, delivery=delivery,
                           detail="the written delivery did not read back as "
                                  "the same object: %s"
                                  % (exc.detail or exc.code))
    if read_back is None or read_back.body is None:
        return Publication(UNVERIFIED, ticket_key=ticket_key, digest=digest,
                           version=new_version, body=body, delivery=delivery,
                           detail="the tracker returned no plan body to read "
                                  "back")
    if not plan_home.same_text(read_back.body, body):
        return Publication(
            UNVERIFIED, ticket_key=ticket_key, digest=digest,
            version=new_version, body=body, delivery=delivery,
            detail="the tracker kept another text than the one written; "
                   "nothing is recorded as published")
    published_digest = (read_back.digest or "").strip()
    if not published_digest:
        return Publication(UNVERIFIED, ticket_key=ticket_key, digest=digest,
                           version=new_version, body=body, delivery=delivery,
                           detail="the plan read back with no digest on it")
    if not (read_back.locator or "").strip():
        return Publication(UNVERIFIED, ticket_key=ticket_key,
                           digest=published_digest, version=new_version,
                           body=body, delivery=delivery,
                           detail="the plan read back with no locator on it")

    plan_id, changed = _record(store, conn, ticket_key, published_digest,
                               read_back.locator, read_back.version, intent_key,
                               at)
    if changed:
        event = ifc.Event(
            event_id=_event_id(ticket_key, published_digest, read_back.version),
            kind="decision", entity_type=ENTITY, entity_id=ticket_key, at=at,
            actor="governor", actor_role="governor", ticket_key=ticket_key,
            evidence_hash=published_digest,
            payload={"status": PUBLISHED, "plan_id": plan_id,
                     "locator": read_back.locator, "digest": published_digest,
                     "version": read_back.version, "intent_key": intent_key})
        store.append(conn, event,
                     store.current_revision(conn, ENTITY, ticket_key))
    return Publication(PUBLISHED, ticket_key=ticket_key,
                       locator=read_back.locator, digest=published_digest,
                       version=read_back.version, body=body,
                       plan_id=plan_id, recorded=changed, delivery=delivery)


def published(conn, ticket_key):
    """The ticket's newest VERIFIED plan row, or None."""
    row = conn.execute(
        "SELECT * FROM plans WHERE ticket_key=? AND state='VERIFIED' "
        "ORDER BY rowid DESC LIMIT 1", (ticket_key,)).fetchone()
    return dict(row) if row is not None else None


def require_published(conn, ticket_key, digest=None):
    """The verified plan row a dispatch may code, or a refusal (row 2).

    A missing row and a row for another digest are told apart in the detail; a
    row that is DRAFT or PUBLISHED is not a verified plan and is not returned.
    """
    row = published(conn, ticket_key)
    if row is None:
        raise PlanRefused("plan_publish_refused", "no verified plan for %r: a plan is published only after its "
            "read-back, and an unpublished plan is not dispatched (PLN-3)"
            % (ticket_key,), call="require_published")
    if digest is not None and row["digest"] != digest:
        raise PlanRefused("plan_publish_refused", "the verified plan's digest is not the one this dispatch is bound "
            "to: the ledger holds %r, the dispatch asked for %r"
            % (row["digest"], digest), call="require_published")
    return row


def classify(document):
    """The CLI's one answer: could this project publish this plan, and as what."""
    if not isinstance(document, dict):
        raise ifc.InterfaceRefused(INTERFACE, "classify", ifc.SCHEMA_REFUSED,
                                   "the document is an object")
    unknown = sorted(set(document) - {"schema", "config", "ticket", "plan"})
    if unknown:
        raise ifc.InterfaceRefused(INTERFACE, "classify", ifc.SCHEMA_REFUSED,
                                   "unknown key: %s" % unknown)
    if "config" not in document:
        raise ifc.InterfaceRefused(INTERFACE, "classify", ifc.SCHEMA_REFUSED,
                                   "config is required (CFG-1)")
    config = project_config.validate(document["config"])
    ticket_row = document.get("ticket") or {}
    if not isinstance(ticket_row, dict) or not ticket_row.get("key"):
        raise ifc.InterfaceRefused(INTERFACE, "classify", ifc.SCHEMA_REFUSED,
                                   "ticket.key is required")
    row = document.get("plan")
    if not isinstance(row, dict):
        raise PlanRefused("plan_publish_refused", "there is no plan text to publish", call="classify")
    unknown = sorted(set(row) - {"locator", "version", "body"})
    if unknown:
        raise ifc.InterfaceRefused(INTERFACE, "classify", ifc.SCHEMA_REFUSED,
                                   "unknown plan key: %s" % unknown)
    body = row.get("body")
    publishable(config, body)
    version = next_version(row.get("version") or "")
    return {"schema": SCHEMA, "publishable": True, "surface": SURFACE,
            "ticket_key": ticket_row["key"], "version": version,
            "digest": plan_home.digest_of(body)}


def main(argv=None):
    parser = argparse.ArgumentParser(
        description="Answer whether a project may publish a plan, and as what.")
    parser.add_argument("--plan", required=True, metavar="PATH")
    args = parser.parse_args(sys.argv[1:] if argv is None else list(argv))
    try:
        document = gate_base.read_json_file(args.plan, name="plan")
        answer = classify(document)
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
