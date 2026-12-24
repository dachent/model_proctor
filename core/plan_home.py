#!/usr/bin/env python3
"""plan_home — PLN-1 and PLN-2: the ticket is the only home a plan has.

**PLN-1, the home.** One home per project and it is the ticket (the validated
config's `plan_home.kind`, `core/project_config.py`: a comment on the ticket).
The ledger holds a locator and a digest — `plans` (`core/state_schema.py`) has
no column a body could live in, so this module cannot become a second plan
store even by accident.

**PLN-2, existing or missing.** An existing **owner-authored** plan is used
as-is, with no plan council: the digest recorded is the digest the tracker
states for the body it holds, and this module never re-derives it. A body read
back with CRLF is the case that tells the two apart — recomputing here, with
or without a normalisation, would record a digest the tracker never stated.

The predicate behind "actionable" (A02) is closed, and an unusable plan is
refused rather than drafted or dispatched, in the two states that call for
different handling:

  * **content** — a body present without the port's approved marker
    (`is_approved_plan`, `packages/arguspilot/jira_plan.py`, the text layer
    only, never its transport), or with an open `BLOCKED_CLARIFICATION` line:
    `plan_not_actionable`, for the owner;
  * **technical** — the tracker cannot be read, or the plan it returns has no
    locator or no digest: `plan_unknown`, never "no plan" and never a draft.

A home with no plan (the adapter answers `ADAPTER_REFUSED`, or returns an
empty `PlanView`) is the one answer that becomes a planner-lane request. The
request names the field the council's round record binds — `plans.digest` —
and the draft the planner returns is recorded DRAFT by `drafted()` with its
own digest, so the round's artifact hash and the plan row's digest are the one
value.

Why `ADAPTER_REFUSED` means "no plan": the frozen `read_plan` returns a
`PlanView`, not an optional, so a home that holds nothing has to say so. An
adapter that is unreadable says `ADAPTER_UNKNOWN` and this module refuses;
an adapter that read the home and found no plan says `ADAPTER_REFUSED`. An
empty `PlanView` (no locator, no digest) is tolerated as the same answer.

Stdlib only, Python 3.10.

CLI (one home's plan, as read; no adapter, no ledger):

  python core/plan_home.py --plan <path>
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
import jira_plan  # noqa: E402
import ledger as ledger_module  # noqa: E402
import project_config  # noqa: E402

INTERFACE = "PlanHome"
SCHEMA = "bvh.plan_home/v1"

# The controls this module ships; core/control_registry.py scans it.
CONTROLS = ("ctl-pln-1-plan-home",)

EXISTING = "existing"
DRAFT = "draft"

PLAN_HOME_REFUSED = "plan_home_refused"
PLAN_NOT_ACTIONABLE = "plan_not_actionable"
PLAN_UNKNOWN = "plan_unknown"

#: The ledger field a missing plan's round record binds (PLN-2: "a round
#: record bound to the digest").
ROUND_BINDS = "plans.digest"
#: The entity a plan-home decision is recorded on; a run and a plan have their
#: own rows, and this is the record of what the home said.
ENTITY = "plan_home"
DRAFT_VERB = "plan_draft"
DRAFT_LOCATOR = "ticket:%s"

# Line-anchored, like the port's markers: an open clarification is a line of
# its own, and a line saying it is closed (or resolved, or answered) is not.
CLARIFICATION = re.compile(
    r"(?im)^[ \t>#*\-]*\[?blocked[\s_-]*clarification\b[^\n]*$")


class PlanRefused(RuntimeError):
    """A plan the harness will not use, with the code and what it found."""

    def __init__(self, call, code, detail=None):
        self.call = call
        self.code = code
        self.detail = detail
        super().__init__(f"{INTERFACE}.{call} refused: {code}"
                         + (f": {detail}" if detail else ""))


def digest_of(text):
    """The digest of a text we hold: the repo's one canonical text hash.

    CRLF and CR are LF, so a checkout and a tracker rendering of the same text
    agree. It is used for a text whose digest the harness must mint (a draft,
    the read-back comparison in `plan_publish`); a digest the tracker states
    for a plan it already holds is never replaced by this value.
    """
    return ledger_module.text_hash(text)


def same_text(one, other):
    """Whether two renderings are the same text under that one normalisation."""
    if not isinstance(one, str) or not isinstance(other, str):
        return False
    return digest_of(one) == digest_of(other)


def check_home(home):
    """The project's plan home, or a refusal: the ticket is the only one."""
    if not isinstance(home, dict):
        raise PlanRefused("check_home", PLAN_HOME_REFUSED,
                          "plan_home is an object with a kind (CFG-1)")
    kind = home.get("kind")
    if kind not in project_config.PLAN_HOME_KINDS:
        raise PlanRefused(
            "check_home", PLAN_HOME_REFUSED,
            "%r is not a plan home; the ticket is the only one: %s"
            % (kind, list(project_config.PLAN_HOME_KINDS)))
    authors = home.get("allowed_authors")
    if authors is None:
        authors = ()
    if isinstance(authors, str) or not isinstance(authors, (list, tuple)):
        raise PlanRefused("check_home", PLAN_HOME_REFUSED,
                          "allowed_authors is a list of author ids")
    allowed = []
    for author in authors:
        if not isinstance(author, str) or not author.strip():
            raise PlanRefused("check_home", PLAN_HOME_REFUSED,
                              "allowed_authors holds author ids, not %r"
                              % (author,))
        allowed.append(author)
    return {"kind": kind, "allowed_authors": tuple(allowed)}


def open_clarification(body):
    """The first line still open as a clarification, or None.

    `BLOCKED_CLARIFICATION: ...` refuses the plan; the same line with `closed`,
    `resolved` or `answered` after it is the record that it was settled.
    """
    for match in CLARIFICATION.finditer(body):
        line = match.group(0).lower()
        if not any(word in line for word in ("closed", "resolved", "answered")):
            return match.group(0).strip()
    return None


def actionable(plan, home=None, author=None):
    """The closed predicate (A02): or a typed refusal, never a silent pass."""
    if not isinstance(plan, ifc.PlanView):
        raise PlanRefused("actionable", PLAN_UNKNOWN, "no PlanView was read")
    if not (plan.locator or "").strip():
        raise PlanRefused("actionable", PLAN_UNKNOWN,
                          "the tracker returned a plan with no locator")
    if not (plan.digest or "").strip():
        raise PlanRefused("actionable", PLAN_UNKNOWN,
                          "the tracker returned a plan with no digest")
    body = plan.body
    if body is not None:
        if not isinstance(body, str):
            raise PlanRefused("actionable", PLAN_UNKNOWN,
                              "the plan body is not text")
        if not jira_plan.is_approved_plan(body):
            raise PlanRefused(
                "actionable", PLAN_NOT_ACTIONABLE,
                "the plan body carries no approved marker (PLN-2)")
        marker = open_clarification(body)
        if marker is not None:
            raise PlanRefused(
                "actionable", PLAN_NOT_ACTIONABLE,
                "the plan carries an open clarification: %s" % marker)
    allowed = (home or {}).get("allowed_authors") or ()
    if allowed and author is not None and author not in allowed:
        raise PlanRefused(
            "actionable", PLAN_NOT_ACTIONABLE,
            "the plan's author %r is not one the home allows (%s): an "
            "owner-authored plan is used as-is, another is drafted (PLN-2)"
            % (author, list(allowed)))
    return True


class Resolution(object):
    """What the home answered: a plan used as-is, or a request to draft one."""

    __slots__ = ("status", "ticket", "plan", "digest", "locator", "author",
                 "request", "event_id", "recorded", "plan_id")

    def __init__(self, status, ticket=None, plan=None, digest=None,
                 locator=None, author=None, request=None, event_id=None,
                 recorded=False, plan_id=None):
        self.status = status
        self.ticket = ticket
        self.plan = plan
        self.digest = digest
        self.locator = locator
        self.author = author
        self.request = request
        self.event_id = event_id
        self.recorded = recorded
        self.plan_id = plan_id

    @property
    def existing(self):
        return self.status == EXISTING

    def as_dict(self):
        return {"schema": SCHEMA, "status": self.status,
                "ticket_key": self.ticket.key if self.ticket else None,
                "locator": self.locator, "digest": self.digest,
                "author": self.author, "plan_id": self.plan_id,
                "recorded": self.recorded, "event_id": self.event_id,
                "request": self.request}

    def __repr__(self):
        return (f"Resolution(status={self.status!r}, ticket={getattr(self.ticket, 'key', None)!r}, "
                f"digest={self.digest!r})")


def draft_request(ticket, home):
    """The planner-lane request a missing plan becomes (PLN-2)."""
    return {"schema": SCHEMA, "verb": DRAFT_VERB, "ticket_key": ticket.key,
            "home": {"kind": home["kind"],
                     "allowed_authors": list(home["allowed_authors"])},
            "digest": None, "round_binds": ROUND_BINDS,
            "council": "the ticket's tier, plan path only (COU-4)",
            "rules": {"owner_plan_used_as_is": True,
                      "no_plan_council_for_an_owner_plan": True,
                      "no_code_without_a_verified_plan": True}}


def _read_ticket(adapter, ticket_key):
    try:
        return adapter.read_ticket(ticket_key)
    except ifc.InterfaceRefused as exc:
        if exc.code == ifc.ADAPTER_UNKNOWN:
            raise PlanRefused("read_ticket", PLAN_UNKNOWN,
                              "the ticket cannot be read: %s"
                              % (exc.detail or ifc.ADAPTER_UNKNOWN)) from None
        raise


def _read_plan(adapter, ticket_key):
    """The plan the home holds, or None for a home that holds nothing."""
    try:
        plan = adapter.read_plan(ticket_key)
    except ifc.InterfaceRefused as exc:
        if exc.code == ifc.ADAPTER_REFUSED:
            return None
        if exc.code == ifc.ADAPTER_UNKNOWN:
            raise PlanRefused("read_plan", PLAN_UNKNOWN,
                              "the plan home cannot be read: %s"
                              % (exc.detail or ifc.ADAPTER_UNKNOWN)) from None
        raise
    if plan is None:
        return None
    if not (plan.locator or "").strip() and not (plan.digest or "").strip():
        return None
    return plan


def _author(adapter, ticket_key, plan):
    """The plan's author when the home can be attributed, else None.

    The locator names the comment the plan lives in (`.../comment/<id>`); when
    it does not, the comment whose body is the plan's is the plan. A home with
    an allowed-author list needs one of the two to bind the author.
    """
    try:
        comments = adapter.read_comments(ticket_key)
    except ifc.InterfaceRefused as exc:
        if exc.code == ifc.ADAPTER_UNKNOWN:
            raise PlanRefused("read_comments", PLAN_UNKNOWN,
                              "the plan's comments cannot be read: %s"
                              % (exc.detail or ifc.ADAPTER_UNKNOWN)) from None
        raise
    tail = plan.locator.rsplit("/", 1)[-1] if plan.locator else ""
    for comment in comments:
        if tail and comment.comment_id == tail:
            return comment.author_id
    if plan.body:
        for comment in comments:
            if comment.body is not None and same_text(comment.body, plan.body):
                return comment.author_id
    return None


def _event_id(kind, ticket_key, value):
    seed = "%s:%s:%s" % (kind, ticket_key, value or "")
    return "plan-home-" + hashlib.sha256(seed.encode("utf-8")).hexdigest()[:24]


def _plan_id(ticket_key, digest):
    return "plan-" + hashlib.sha256(
        ("%s:%s" % (ticket_key, digest)).encode("utf-8")).hexdigest()[:24]


def _record(store, conn, event):
    store.append(conn, event,
                 store.current_revision(conn, event.entity_type,
                                        event.entity_id))


def _utc(at):
    if at:
        return str(at)
    return datetime.datetime.now(datetime.timezone.utc).strftime(
        "%Y-%m-%dT%H:%M:%S")


def recorded_plan(store, conn, ticket_key):
    """The ticket's newest VERIFIED plan row, or None (the ledger's own read)."""
    row = conn.execute(
        "SELECT * FROM plans WHERE ticket_key=? AND state='VERIFIED' "
        "ORDER BY rowid DESC LIMIT 1", (ticket_key,)).fetchone()
    return dict(row) if row is not None else None


def existing_or_draft(adapter, store, conn, ticket_key, home, *, at=""):
    """The plan to work from: an owner plan as-is, or a request to draft one."""
    if not isinstance(ticket_key, str) or not ticket_key.strip():
        raise ifc.InterfaceRefused(INTERFACE, "existing_or_draft",
                                   ifc.ARGUMENT_MISSING, "a ticket key")
    home = check_home(home)
    at = _utc(at)
    ticket = _read_ticket(adapter, ticket_key)
    plan = _read_plan(adapter, ticket_key)

    if plan is None:
        request = draft_request(ticket, home)
        event = ifc.Event(
            event_id=_event_id("draft", ticket_key, home["kind"]),
            kind="decision", entity_type=ENTITY, entity_id=ticket_key, at=at,
            actor="governor", actor_role="governor", ticket_key=ticket_key,
            payload=request)
        _record(store, conn, event)
        return Resolution(DRAFT, ticket=ticket, request=request,
                          event_id=event.event_id)

    author = _author(adapter, ticket_key, plan) if home["allowed_authors"] \
        else None
    actionable(plan, home, author)

    current = recorded_plan(store, conn, ticket_key)
    superseded = None
    if current is not None:
        if current["digest"] == plan.digest and \
                current["locator"] == plan.locator:
            return Resolution(EXISTING, ticket=ticket, plan=plan,
                              digest=plan.digest, locator=plan.locator,
                              author=author, plan_id=current["id"],
                              recorded=False)
        superseded = current["id"]

    plan_id = _plan_id(ticket_key, plan.digest)
    store.record_plan(conn, plan_id, ticket_key, plan.locator, plan.digest,
                      state="VERIFIED", digest_source="owner_plan",
                      owner_source_id=plan.locator, at=at)
    if superseded is not None:
        store.advance_plan(conn, superseded, "SUPERSEDED",
                           store.current_revision(conn, "plan", superseded),
                           at=at)
    event = ifc.Event(
        event_id=_event_id("consumed", ticket_key, plan.digest),
        kind="decision", entity_type=ENTITY, entity_id=ticket_key, at=at,
        actor="governor", actor_role="governor", ticket_key=ticket_key,
        evidence_hash=plan.digest,
        payload={"status": EXISTING, "plan_id": plan_id, "locator": plan.locator,
                 "digest": plan.digest, "author": author,
                 "superseded": superseded, "round_binds": ROUND_BINDS})
    _record(store, conn, event)
    return Resolution(EXISTING, ticket=ticket, plan=plan, digest=plan.digest,
                      locator=plan.locator, author=author,
                      event_id=event.event_id, recorded=True, plan_id=plan_id)


def drafted(store, conn, ticket_key, body, home, *, plan_id=None, at=""):
    """Record the planner lane's draft, with the digest its round binds."""
    if not isinstance(ticket_key, str) or not ticket_key.strip():
        raise ifc.InterfaceRefused(INTERFACE, "drafted", ifc.ARGUMENT_MISSING,
                                   "a ticket key")
    home = check_home(home)
    if not isinstance(body, str) or not body.strip():
        raise ifc.InterfaceRefused(INTERFACE, "drafted", ifc.ARGUMENT_MISSING,
                                   "a draft plan body")
    at = _utc(at)
    digest = digest_of(body)
    plan_id = plan_id or _plan_id(ticket_key, digest)
    locator = DRAFT_LOCATOR % ticket_key
    store.record_plan(conn, plan_id, ticket_key, locator, digest,
                      state="DRAFT", digest_source="drafted", at=at)
    event = ifc.Event(
        event_id=_event_id("drafted", ticket_key, digest), kind="decision",
        entity_type=ENTITY, entity_id=ticket_key, at=at, actor="planner",
        actor_role="planner", ticket_key=ticket_key, evidence_hash=digest,
        payload={"status": DRAFT, "plan_id": plan_id, "digest": digest,
                 "locator": locator, "round_binds": ROUND_BINDS,
                 "council": "the ticket's tier, plan path only (COU-4)"})
    _record(store, conn, event)
    return {"plan_id": plan_id, "digest": digest, "locator": locator,
            "round_binds": ROUND_BINDS, "state": DRAFT,
            "event_id": event.event_id}


def classify(document):
    """The CLI's one answer: the predicate over a plan as a document holds it."""
    if not isinstance(document, dict):
        raise ifc.InterfaceRefused(INTERFACE, "classify", ifc.SCHEMA_REFUSED,
                                   "the document is an object")
    unknown = sorted(set(document) - {"schema", "home", "ticket", "plan"})
    if unknown:
        raise ifc.InterfaceRefused(INTERFACE, "classify", ifc.SCHEMA_REFUSED,
                                   "unknown key: %s" % unknown)
    home = check_home(document.get("home"))
    ticket_row = document.get("ticket") or {}
    if not isinstance(ticket_row, dict):
        raise ifc.InterfaceRefused(INTERFACE, "classify", ifc.SCHEMA_REFUSED,
                                   "ticket is an object with a key")
    key = ticket_row.get("key")
    if not isinstance(key, str) or not key.strip():
        raise ifc.InterfaceRefused(INTERFACE, "classify", ifc.SCHEMA_REFUSED,
                                   "ticket.key is required")
    ticket = ifc.TicketView(key=key, state="PLAN_DRAFT", revision=0)
    row = document.get("plan")
    if row is None:
        return Resolution(DRAFT, ticket=ticket,
                          request=draft_request(ticket, home))
    if not isinstance(row, dict):
        raise ifc.InterfaceRefused(INTERFACE, "classify", ifc.SCHEMA_REFUSED,
                                   "plan is an object or absent")
    unknown = sorted(set(row) - {"locator", "digest", "version", "body",
                                 "author"})
    if unknown:
        raise ifc.InterfaceRefused(INTERFACE, "classify", ifc.SCHEMA_REFUSED,
                                   "unknown plan key: %s" % unknown)
    plan = ifc.PlanView(locator=row.get("locator") or "",
                        digest=row.get("digest") or "",
                        version=row.get("version") or "",
                        body=row.get("body"))
    actionable(plan, home, row.get("author"))
    return Resolution(EXISTING, ticket=ticket, plan=plan, digest=plan.digest,
                      locator=plan.locator, author=row.get("author"))


def main(argv=None):
    parser = argparse.ArgumentParser(
        description="Answer one plan home's plan: used as-is, or to be drafted.")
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
    report = answer.as_dict()
    report["ok"] = True
    print(json.dumps(report, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    sys.exit(main())
