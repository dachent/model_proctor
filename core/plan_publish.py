#!/usr/bin/env python3
"""plan_publish — PLN-3: write the plan to the ticket through the one remote
write path, read it back, and only then let it be current.

**One way out (R3).** The write is `RemoteWriter.send` with kind
`plan_publish`: its lease, its intent row, its look-up and its settling. No
adapter call of `publish_plan` exists beside it, so a lost reply is an intent
the next reconcile settles rather than a second write. The intent key is the
ticket, the digest and the base version.

**Never write over what you have not read (R2).** `publish()` takes the
version of the read the plan was made on, from the caller. A home that has
moved since — or that holds an approved plan — is CONFLICT with nothing
written: the harness never publishes over an owner's plan, whatever the
version. After the write the read-back is compared and becomes current only
when it is still the version this publish made.

**The config decides what leaves (R6).** The config is read through
`core/project_config.py` only; the gate's `data_policy` *is* the config's (the
gate is built from it, never accepted from a caller); the ticket must be one of
`data_policy.publish.targets` when the project names targets; and a generated
plan needs `publish.auto_publish_generated` or the owner's recorded go.

**One dispatch gate (R4).** `dispatchable()` reads the home fresh, requires it
to be the current event's digest **and** locator, and requires
`Ledger.plan_digest` to approve that digest. An author who is not known is not
the owner: refused, typed. The caller records the returned digest in the run's
start event (S7a-B's dispatch is the production caller; the call is written in
`lanes/s1/S-PLN-C-seam.md`).

Stdlib only, Python 3.10.

CLI (a real store, and the home as a document; the registry's seed drives
`publish()` and `dispatchable()` themselves):

  python core/plan_publish.py --publish <path>
  python core/plan_publish.py --dispatch <path>
"""
import argparse
import copy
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
import ledger as ledger_module  # noqa: E402
import outbound_gate as gate_module  # noqa: E402
import outbound_shape  # noqa: E402
import plan_home  # noqa: E402
import project_config  # noqa: E402
import remote_writes  # noqa: E402

INTERFACE = "PlanPublish"
SCHEMA = "bvh.plan_publish/v1"

# The controls this module ships; core/control_registry.py scans it.
CONTROLS = ("ctl-pln-3-plan-publish",)

PUBLISHED = "published"
CONFLICT = "conflict"
UNVERIFIED = "unverified"

SURFACE = "plan"
KIND = "plan_publish"
PLAN_PUBLISH_REFUSED = "plan_publish_refused"

ENTITY = "plan_publish"
VERSION = re.compile(r"v(\d+)\Z")
_MISSING = object()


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
                 "detail", "plan_id", "recorded", "intent_key", "sent")

    def __init__(self, status, ticket_key=None, locator=None, digest=None,
                 version=None, body=None, detail=None, plan_id=None,
                 recorded=False, intent_key=None, sent=False):
        self.status = status
        self.ticket_key = ticket_key
        self.locator = locator
        self.digest = digest
        self.version = version
        self.body = body
        self.detail = detail
        self.plan_id = plan_id
        self.recorded = recorded
        self.intent_key = intent_key
        self.sent = sent

    @property
    def published(self):
        return self.status == PUBLISHED

    def as_dict(self):
        return {"schema": SCHEMA, "status": self.status,
                "ticket_key": self.ticket_key, "locator": self.locator,
                "digest": self.digest, "version": self.version,
                "plan_id": self.plan_id, "recorded": self.recorded,
                "intent_key": self.intent_key, "sent": self.sent,
                "detail": self.detail}


class Dispatch(object):
    """The plan one dispatch may code: the digest the run starts on (R4)."""

    __slots__ = ("ticket_key", "digest", "locator", "version")

    def __init__(self, ticket_key, digest, locator, version):
        self.ticket_key = ticket_key
        self.digest = digest
        self.locator = locator
        self.version = version

    def as_dict(self):
        return {"schema": SCHEMA, "ticket_key": self.ticket_key,
                "digest": self.digest, "locator": self.locator,
                "version": self.version}


def _config(config, call):
    """The configuration, through `project_config` only (R6)."""
    if isinstance(config, project_config.Validated):
        # already validated, and read-only by its own guard: a deep copy of it is
        # refused, and there is nothing left to check
        return config
    try:
        return project_config.validate(copy.deepcopy(config))
    except ifc.InterfaceRefused as exc:
        raise PlanRefused("plan_publish_refused", "the config is not one "
                          "project_config validates: %s" % (exc.detail or
                                                            exc.code),
                          call=call) from None
    except (AttributeError, KeyError, TypeError, ValueError) as exc:
        raise PlanRefused("plan_publish_refused", "the config is not one "
                          "project_config validates (%s)"
                          % type(exc).__name__, call=call) from None


def _owner_go(conn, source):
    """Whether the authority register knows this source as the owner's word."""
    if not isinstance(source, str) or not source.strip():
        return False
    row = conn.execute("SELECT 1 FROM rulings WHERE source_id=? AND "
                       "author_kind='owner' LIMIT 1", (source,)).fetchone()
    return row is not None


def settle_open(adapter, store, ticket, body, config, *, lane, run_id=None,
                at=""):
    """P4's repair: settle this ticket's open publish intents, write nothing.

    The home already holds our text (a kill after the write, a lost reply): the
    writer's look-up settles the intent it left, and the caller records what the
    home holds. No second write is made — `send` with a doubt state goes to
    `settle`, and the call is never entered.
    """
    conn = store.connection()
    path = _db_path(conn)
    open_ones = plan_home.open_publish_intents(conn, ticket)
    if not open_ones or path is None:
        return []
    config = _config(config, "settle_open")
    gate = gate_module.OutboundGate(conn=conn, lane=lane,
                                    policy=config["data_policy"])
    gated = gate.gated_tracker(adapter)
    writer = remote_writes.RemoteWriter(
        path, lane=lane, policy=config["data_policy"],
        repo=config["code"]["repo"])
    view = ifc.PlanView(locator="", digest=plan_home.digest_of(body),
                        version="", body=body)
    out = []

    def call(watched, key):
        return watched.publish_plan(ticket, view, "", key)

    try:
        for one in open_ones:
            outcome = writer.send(gated, call, kind=KIND, target=ticket,
                                  body=body, key=one["key"], ticket_key=ticket,
                                  run_id=run_id)
            out.append(outcome.result.outcome if outcome.result is not None
                       else "no_result")
    finally:
        writer.close()
    return out


def _settled_absent(conn, key):
    row = conn.execute(
        "SELECT r.outcome FROM remote_write_intents i LEFT JOIN "
        "remote_write_results r ON r.intent_id = i.intent_id WHERE i.key=?",
        (key,)).fetchone()
    return row is not None and (row["outcome"] or "") == "NOT_FOUND"


def _attempt_key(conn, base_key):
    """A key a fresh attempt may use: the base one, or its next attempt.

    One write per key is the rule, and a lookup settled a key as absent (a kill
    before the write reached the tracker) must not stop the honest retry: that
    attempt gets its own key, and the old one stays as the record it is.
    """
    if not _settled_absent(conn, base_key):
        return base_key
    for attempt in range(2, 10):
        key = "%s-r%d" % (base_key, attempt)
        if conn.execute("SELECT 1 FROM remote_write_intents WHERE key=?",
                        (key,)).fetchone() is None:
            return key
    return base_key


def publishable(config, body, *, ticket=None, generated=False, owner_go=None,
                conn=None):
    """Whether this project may publish this plan text at all (before a write)."""
    config = _config(config, "publishable")
    if not project_config.may_publish(config, SURFACE):
        raise PlanRefused(
            "plan_publish_refused", "the project's data_policy does not open "
            "the %r surface (STO-7); it opens %s"
            % (SURFACE, sorted(project_config.publish_surfaces(config))),
            call="publishable")
    targets = tuple(config["data_policy"].get("publish", {}).get("targets", ()))
    if targets and ticket is not None and ticket not in targets:
        raise PlanRefused(
            "plan_publish_refused", "the project's data_policy publishes only "
            "to %s; %r is not one of them" % (list(targets), ticket),
            call="publishable")
    if not isinstance(body, str) or not body.strip():
        raise PlanRefused("plan_publish_refused", "there is no plan text to "
                          "publish", call="publishable")
    hit = outbound_shape.shape_hit(body)
    if hit is not None:
        raise PlanRefused("plan_publish_refused", "the plan carries a shape "
                          "the project refuses to publish (%s)" % hit,
                          call="publishable")
    if generated and not config["publish"].get("auto_publish_generated"):
        # P7/L3: the go is the owner's line for exactly this text — `PLAN
        # <KEY> <digest>` — never any older ruling about something else
        act = plan_home.owner_act(conn, owner_go) if conn is not None else None
        digest = plan_home.digest_of(body)
        if act is None or act[0] != ticket or act[1] != digest:
            raise PlanRefused(
                "plan_publish_refused", "a generated plan is published only "
                "with publish.auto_publish_generated or the owner's line %r; "
                "neither is here (the go found: %r)"
                % (plan_home.owner_line(ticket or "<ticket>", digest), act),
                call="publishable")
    return True


def next_version(current):
    """The version a plan publishes as, from the one it is at."""
    if not current:
        return "v1"
    match = VERSION.match(str(current))
    if match is None:
        raise PlanRefused("plan_publish_refused", "the tracker's version %r is "
                          "not one this module advances; name the next one "
                          "(version=)" % (current,), call="next_version")
    return "v%d" % (int(match.group(1)) + 1)


def _utc(at):
    if at:
        return str(at)
    return datetime.datetime.now(datetime.timezone.utc).strftime(
        "%Y-%m-%dT%H:%M:%S")


def _intent_key(ticket, digest, base_version):
    base = base_version if base_version else "first"
    return "bvh:publish-%s-%s-%s" % (ticket, digest[:12], base)


def _db_path(conn):
    """The control.db file behind this connection, or None for memory."""
    try:
        rows = conn.execute("PRAGMA database_list").fetchall()
    except Exception:
        return None
    for row in rows:
        if row[1] == "main" and row[2]:
            return row[2]
    return None


def publish(adapter, store, ticket, body, config, *, lane, base_version,
            generated=False, owner_go=None, version=None, run_id=None,
            writer=None, home=None, gate=None, at=""):
    """Publish one plan text over the version it was made on, and read it back.

    `base_version` is the version of the read the plan was made from (the empty
    view's version for a first publish); `home` is that read as a `PlanView`
    when the caller still holds it, and is read again here when not.
    """
    if not isinstance(ticket, str) or not ticket.strip():
        raise ifc.InterfaceRefused(INTERFACE, "publish", ifc.ARGUMENT_MISSING,
                                   "a ticket key")
    if not isinstance(base_version, str):
        raise ifc.InterfaceRefused(INTERFACE, "publish", ifc.ARGUMENT_MISSING,
                                   "the version the plan was made on")
    config = _config(config, "publish")
    publishable(config, body, ticket=ticket, generated=generated,
                owner_go=owner_go, conn=store.connection())
    at = _utc(at)
    path = _db_path(store.connection())
    if path is None:
        raise PlanRefused("plan_publish_refused", "the store has no file, so "
                          "there is no remote-write lease to take", call="publish")

    if home is None:
        try:
            raw = adapter.read_plan(ticket)
        except ifc.InterfaceRefused as exc:
            raise PlanRefused("plan_publish_refused", "the plan home could not "
                              "be read (%s: %s); nothing is published over a "
                              "home that did not answer"
                              % (exc.code, exc.detail or "no detail"),
                              call="publish") from None
        home = plan_home.view(raw, call="publish")
    conn = store.connection()
    digest = plan_home.digest_of(body)
    author = None
    if home is not None:
        author = plan_home.author_of(adapter, ticket, home)
    facts = plan_home.facts_for(conn, ticket, config["plan_home"], home,
                               author, body=body)
    side = plan_home.whose(home, facts)
    if side in (plan_home.OWNER, plan_home.STRANGER):
        # P2: the harness writes only over an empty home or its own text,
        # whatever the version says and whatever the ledger holds
        return Publication(
            CONFLICT, ticket_key=ticket, body=body,
            version=home.version if home is not None else "",
            detail="the home holds %s text (%r at %r); the harness publishes "
                   "only over an empty home or its own plan (PLN-2, P2); "
                   "nothing was written"
                   % (side, home.locator if home is not None else None,
                      home.version if home is not None else None))
    new_version = version or next_version(base_version)
    intent_key = _attempt_key(conn, _intent_key(ticket, digest, base_version))
    # The tracker gives the published plan its own locator (the interface's
    # words, and finding 13 of the review): an outbound view carries none, and
    # the read-back below is where the locator comes from.
    outbound = ifc.PlanView(locator="", digest=digest,
                            version=new_version, body=body)
    gate = gate or gate_module.OutboundGate(conn=store.connection(), lane=lane,
                                           policy=config["data_policy"])
    # The gate's policy must be the project's `data_policy` (R6): a caller may
    # hand one in (one verified store per run), and one wired to another policy
    # would let a plan leave under a rule the config did not state. The policy
    # has no public reader on the gate, so this is the one private read this
    # lane makes, and its absence refuses.
    held = getattr(gate, "_policy", _MISSING)
    if held is _MISSING or held != config["data_policy"]:
        raise PlanRefused("plan_publish_refused", "the gate's data_policy is "
                          "not the project's config's; nothing leaves under "
                          "another project's rule", call="publish")
    gated = gate.gated_tracker(adapter)
    if writer is None:
        writer = remote_writes.RemoteWriter(
            path, lane=lane, policy=config["data_policy"],
            repo=config["code"]["repo"])

    def call(watched, key):
        return watched.publish_plan(ticket, outbound, base_version, key)

    # P4: the publish starts with its own intent. Our text is already in the
    # home (a kill after the write, a lost read-back, a retry): settle that
    # intent and record it, never write a second time. This is checked before
    # the version, because after a kill the home is a version ahead of the base
    # the publish was made on and that is exactly the case to repair.
    if home is not None and side == plan_home.OURS \
            and plan_home.same_text(home.body, body):
        open_ones = plan_home.open_publish_intents(conn, ticket, body)
        outcome = None
        for one in open_ones:
            outcome = writer.send(gated, call, kind=KIND, target=ticket,
                                  body=body, key=one["key"], ticket_key=ticket,
                                  run_id=run_id)
        if outcome is not None:
            intent_key = outcome.intent.key
        return _record_it(store, conn, ticket, home, body, new_version,
                          intent_key, at, sent=bool(open_ones))

    if home is not None and home.version != base_version:
        return Publication(CONFLICT, ticket_key=ticket, body=body,
                           version=base_version,
                           detail="the home moved since the plan was made: it "
                                  "is at %r, the plan was made on %r; nothing "
                                  "was written" % (home.version, base_version))

    based_on = plan_home.current(conn, ticket)
    outcome = writer.send(gated, call, kind=KIND, target=ticket, body=body,
                          key=intent_key, ticket_key=ticket, run_id=run_id)
    result = outcome.result
    landed = result is not None and result.outcome == "LANDED"
    if not landed:
        return Publication(
            UNVERIFIED, ticket_key=ticket, digest=digest, version=new_version,
            body=body, intent_key=intent_key, sent=outcome.sent,
            detail="the write is not confirmed (%s: %s); the intent %s is "
                   "settled by the next reconcile, and nothing is recorded as "
                   "published" % (result.outcome if result is not None
                                  else "no result", outcome.why, intent_key))

    try:
        read_back = plan_home.view(adapter.read_plan(ticket), call="read_back")
    except (ifc.InterfaceRefused, plan_home.PlanRefused) as exc:
        return Publication(
            UNVERIFIED, ticket_key=ticket, digest=digest, version=new_version,
            body=body, intent_key=intent_key, sent=True,
            detail="the written plan could not be read back (%s); nothing is "
                   "recorded as published; the next publish settles the intent"
                   % getattr(exc, "code", type(exc).__name__))
    try:
        adapter.validate_delivery(ticket, ifc.Delivery(
            "written", key=intent_key,
            remote_id=getattr(outcome.result, "remote_id", None)))
    except ifc.InterfaceRefused as exc:
        return Publication(UNVERIFIED, ticket_key=ticket, digest=digest,
                           version=new_version, body=body,
                           intent_key=intent_key, sent=True,
                           detail="the delivery does not name the object the "
                                  "tracker holds (%s)" % exc.code)
    if read_back is None or read_back.body is None:
        return Publication(UNVERIFIED, ticket_key=ticket, digest=digest,
                           version=new_version, body=body,
                           intent_key=intent_key, sent=True,
                           detail="the tracker returned no plan body to read "
                                  "back; nothing is recorded as published")
    if not plan_home.same_text(read_back.body, body):
        return Publication(UNVERIFIED, ticket_key=ticket, digest=digest,
                           version=new_version, body=body,
                           intent_key=intent_key, sent=True,
                           detail="the tracker kept another text than the one "
                                  "written; nothing is recorded as published")
    if read_back.version != new_version:
        return Publication(CONFLICT, ticket_key=ticket, digest=digest,
                           version=new_version, body=body,
                           intent_key=intent_key, sent=True,
                           detail="another writer moved the plan while this one "
                                  "was read back (this publish made %r, the "
                                  "home is at %r); nothing is recorded as "
                                  "current" % (new_version, read_back.version))

    # P6: the record's unit first checks that no newer "plan current" event
    # exists than the one the write was based on; if one does, the home is read
    # again and what is there now is recorded, never this publish.
    with store.unit(conn):
        now = plan_home.current(conn, ticket)
        based = None if based_on is None else (
            based_on.get("digest"), based_on.get("locator"),
            based_on.get("version"))
        seen = None if now is None else (
            now.get("digest"), now.get("locator"), now.get("version"))
        if seen != based:
            fresh = plan_home.view(adapter.read_plan(ticket), call="published")
            if fresh is not None:
                plan_home.record_current(
                    store, conn, ticket, digest=fresh.digest,
                    locator=fresh.locator, version=fresh.version,
                    author_source="unknown", cause="observed", at=at)
            return Publication(
                CONFLICT, ticket_key=ticket, digest=digest,
                version=new_version, body=body, intent_key=intent_key, sent=True,
                detail="another writer recorded a newer current plan in the gap "
                       "between this write and its record; what the home holds "
                       "now is recorded and this publish is not")
        plan_id = _record_rows(store, conn, ticket, read_back, at)
        fact, created = plan_home.record_current(
            store, conn, ticket, digest=read_back.digest,
            locator=read_back.locator, version=read_back.version,
            author_source="harness", cause="published", at=at)
    # `published` only if our text is still the home's at that moment
    still = plan_home.view(adapter.read_plan(ticket), call="published")
    if still is None or not plan_home.same_text(still.body, body):
        return Publication(CONFLICT, ticket_key=ticket, digest=digest,
                           version=new_version, body=body,
                           intent_key=intent_key, sent=True,
                           detail="the home moved again before this publish "
                                  "could be answered; the record follows the "
                                  "home, not this write")
    return Publication(PUBLISHED, ticket_key=ticket,
                       locator=read_back.locator, digest=read_back.digest,
                       version=read_back.version, body=body, plan_id=plan_id,
                       recorded=created, intent_key=intent_key, sent=True)


def _plan_id(ticket, digest):
    return "plan-" + hashlib.sha256(
        ("%s:%s" % (ticket, digest)).encode("utf-8")).hexdigest()[:24]


def _record_rows(store, conn, ticket, view, at):
    """One path for rows (P5): drafted -> published -> verified, also new ones."""
    plan_id = _plan_id(ticket, view.digest)
    row = conn.execute("SELECT * FROM plans WHERE ticket_key=? AND digest=?",
                       (ticket, view.digest)).fetchone()
    if row is None:
        store.record_plan(conn, plan_id, ticket, view.locator, view.digest,
                          state="DRAFT", digest_source="read_back", at=at)
        row = conn.execute("SELECT * FROM plans WHERE ticket_key=? AND "
                           "digest=?", (ticket, view.digest)).fetchone()
    state = row["state"]
    revision = store.current_revision(conn, "plan", plan_id)
    if state == "DRAFT":
        store.advance_plan(conn, plan_id, "PUBLISHED", revision, at=at,
                           locator=view.locator)
        state, revision = "PUBLISHED", store.current_revision(conn, "plan",
                                                              plan_id)
    if state == "PUBLISHED":
        store.advance_plan(conn, plan_id, "VERIFIED", revision, at=at)
    return plan_id


def _record_it(store, conn, ticket, view, body, version, intent_key, at,
               sent):
    """P4's repair: our text is already the home's — record it, write nothing."""
    with store.unit(conn):
        plan_id = _record_rows(store, conn, ticket, view, at)
        fact, created = plan_home.record_current(
            store, conn, ticket, digest=view.digest, locator=view.locator,
            version=view.version, author_source="harness", cause="published",
            at=at)
    return Publication(PUBLISHED, ticket_key=ticket, locator=view.locator,
                       digest=view.digest, version=view.version, body=body,
                       plan_id=plan_id, recorded=created, intent_key=intent_key,
                       sent=sent)


def dispatchable(conn, adapter, ticket, *, store=None):
    """One dispatch gate (R4): the home, the current event, the ledger's approval.

    A fresh read of the home must be the current event's digest **and**
    locator, and `Ledger.plan_digest` must approve that digest — an owner
    source with its author known, or a council PASS for exactly this artifact.
    """
    store = store or ledger_module.Ledger(conn=conn)
    if not isinstance(ticket, str) or not ticket.strip():
        raise ifc.InterfaceRefused(INTERFACE, "dispatchable",
                                   ifc.ARGUMENT_MISSING, "a ticket key")
    known = plan_home.current(conn, ticket)
    if known is None:
        raise PlanRefused("plan_publish_refused", "the ledger holds no current "
                          "plan for %r; an unpublished plan is not dispatched "
                          "(PLN-3)" % (ticket,), call="dispatchable")
    try:
        raw = adapter.read_plan(ticket)
    except ifc.InterfaceRefused as exc:
        raise PlanRefused("plan_publish_refused", "the plan home cannot be read "
                          "(%s: %s), so a dispatch cannot be bound to it"
                          % (exc.code, exc.detail or "no detail"),
                          call="dispatchable") from None
    home = plan_home.view(raw, call="dispatchable")
    if home is None:
        raise PlanRefused("plan_publish_refused", "the ticket holds no plan "
                          "any more; the ledger's current plan is not on it",
                          call="dispatchable")
    if home.digest != known.get("digest") or home.locator != known.get("locator"):
        raise PlanRefused("plan_publish_refused",
                          "the ticket has moved since the ledger's current plan "
                          "(home: %r at %r; current: %r at %r); the next plan "
                          "tick must record it and a fresh approval is needed"
                          % (home.digest, home.locator, known.get("digest"),
                             known.get("locator")), call="dispatchable")
    approved = store.plan_approved(conn, ticket, home.digest)
    if not approved:
        raise PlanRefused("plan_publish_refused",
                          "the ledger has not approved this digest (%r): an "
                          "owner plan from a known author, the owner's own "
                          "`PLAN <KEY> <digest>` line, or a council PASS for "
                          "exactly this artifact is required" % (home.digest,),
                          call="dispatchable")
    return Dispatch(ticket, home.digest, home.locator, home.version)


# -- the CLI ---------------------------------------------------------------
#
# The registry's seed drives `publish()` and `dispatchable()` themselves, and
# no adapter exists in product code; a seed therefore names the home it reads
# and writes. `_DocumentHome` is that seam, and nothing the governor calls
# touches it.

class _DocumentHome(object):
    """A home a seed document holds: read, and written as the adapter would.

    Like the platform (the interface's words, and A's fake), it gives the plan
    it stores its own locator, so an outbound view with none reads back named.
    """

    def __init__(self, plan):
        self.plan = plan
        self.keys = {}
        self.written = 0

    def read_ticket(self, key):
        return ifc.TicketView(key=key, state="CODING", revision=1)

    def read_comments(self, key):
        return []

    def read_plan(self, key):
        if self.plan is not None:
            return self.plan
        return ifc.PlanView(locator="", digest="", version="", body=None)

    def publish_plan(self, key, plan, expected_version, intent_key):
        current = self.plan.version if self.plan is not None else ""
        if current != expected_version:
            raise ifc.InterfaceRefused("TrackerAdapter", "publish_plan",
                                       ifc.VERSION_CONFLICT, current)
        self.written += 1
        locator = plan.locator or "comment:%s-%d" % (key.lower(), self.written)
        self.plan = ifc.PlanView(locator, plan.digest, plan.version, plan.body)
        self.keys[intent_key] = ifc.Found(intent_key, "plan-" + key, "plan")
        return ifc.Delivery("read_back", key=intent_key, read_back=plan.digest)

    def lookup_by_key(self, intent_key):
        found = self.keys.get(intent_key)
        if found is None:
            raise ifc.InterfaceRefused("TrackerAdapter", "lookup_by_key",
                                       ifc.KEY_LOOKUP_MISSING, intent_key)
        return found

    def validate_delivery(self, key, expected):
        return expected


def _scene(document, path):
    """A store a seed document describes, built with the shipped calls only."""
    import incidents  # noqa: F401 - the role constant
    import incidents_migrate
    import tempfile

    folder = tempfile.mkdtemp(prefix="pln-seed-")
    db = os.path.join(folder, "control.db")
    ticket = document["ticket"]["key"]
    store = ledger_module.Ledger.create(db)
    store.create_ticket(store.connection(), ticket,
                        document["ticket"].get("title") or "a seed ticket")
    incidents_migrate.import_no_source(
        store.connection(), None, actor="seed-operator", source_id="seed-1",
        role=incidents.ROLE_OWNER)
    store.close()
    return ledger_module.Ledger.open(db)


def classify(document):
    """The CLI's answer: the config rules over a plan, or a dispatch's answer."""
    if not isinstance(document, dict):
        raise ifc.InterfaceRefused(INTERFACE, "classify", ifc.SCHEMA_REFUSED,
                                   "the document is an object")
    unknown = sorted(set(document) - {"schema", "config", "ticket", "plan",
                                      "generated", "owner_go", "version",
                                      "base_version", "lane", "store"})
    if unknown:
        raise ifc.InterfaceRefused(INTERFACE, "classify", ifc.SCHEMA_REFUSED,
                                   "unknown key: %s" % unknown)
    if "config" not in document:
        raise ifc.InterfaceRefused(INTERFACE, "classify", ifc.SCHEMA_REFUSED,
                                   "config is required (CFG-1)")
    ticket_row = document.get("ticket") or {}
    if not isinstance(ticket_row, dict) or not isinstance(ticket_row.get("key"),
                                                          str):
        raise ifc.InterfaceRefused(INTERFACE, "classify", ifc.SCHEMA_REFUSED,
                                   "ticket.key is required")
    row = document.get("plan")
    if not isinstance(row, dict):
        raise PlanRefused("plan_publish_refused", "there is no plan text to "
                          "publish", call="classify")
    unknown = sorted(set(row) - {"locator", "version", "body"})
    if unknown:
        raise ifc.InterfaceRefused(INTERFACE, "classify", ifc.SCHEMA_REFUSED,
                                   "unknown plan key: %s" % unknown)
    publishable(document["config"], row.get("body"),
                ticket=ticket_row["key"],
                generated=bool(document.get("generated")),
                owner_go=document.get("owner_go"), conn=None)
    version = next_version(row.get("version") or "")
    return {"schema": SCHEMA, "publishable": True, "surface": SURFACE,
            "ticket_key": ticket_row["key"], "version": version,
            "digest": plan_home.digest_of(row.get("body"))}


def _document_plan(row):
    if row is None:
        return None
    if not isinstance(row, dict):
        raise ifc.InterfaceRefused(INTERFACE, "classify", ifc.SCHEMA_REFUSED,
                                   "a plan is an object or absent")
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


def _run_scene(document, path):
    """`publish()` or `dispatchable()` over the seed's store and home."""
    store = _scene(document, path)
    try:
        home = _DocumentHome(_document_plan(document.get("plan")))
        lane = document.get("lane") or "s1/seed"
        ticket = document["ticket"]["key"]
        if "plan" in document and document.get("base_version") is not None:
            answer = publish(
                home, store, ticket, (document.get("plan") or {}).get("body"),
                document["config"], lane=lane,
                base_version=document.get("base_version") or "",
                generated=bool(document.get("generated")),
                owner_go=document.get("owner_go"),
                version=document.get("version"),
                home=plan_home.view(home.read_plan(ticket), call="seed"))
            return answer.as_dict()
        return dispatchable(store.connection(), home, ticket).as_dict()
    finally:
        store.close()


def main(argv=None):
    parser = argparse.ArgumentParser(
        description="Publish a plan through the one write path, or answer a "
                    "dispatch.")
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--plan", metavar="PATH")
    group.add_argument("--publish", metavar="PATH")
    group.add_argument("--dispatch", metavar="PATH")
    args = parser.parse_args(sys.argv[1:] if argv is None else list(argv))
    path = args.plan or args.publish or args.dispatch
    try:
        document = gate_base.read_json_file(path, name="plan")
        if args.plan is not None:
            answer = classify(document)
        else:
            answer = _run_scene(document, path)
    except gate_base.InputRefused as exc:
        print(json.dumps({"ok": False, "code": exc.code, "detail": str(exc),
                          "counts": exc.counts}, indent=2))
        return 1
    except PlanRefused as exc:
        print(json.dumps({"ok": False, "code": exc.code, "call": exc.call,
                          "detail": exc.detail}, indent=2))
        return 1
    except remote_writes.RemoteWriteRefused as exc:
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
