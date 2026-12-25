#!/usr/bin/env python3
"""plan_home — PLN-1 and PLN-2: the ticket is the only home a plan has, and
which plan a ticket has is the ledger's newest "current" event.

**PLN-1, the home.** One home per project and it is the ticket (the validated
config's `plan_home.kind`, `core/project_config.py`: a comment on the ticket).
The ledger holds a locator and a digest — `plans` has no column a body could
live in — so this module cannot become a second plan store.

**Which plan is current is an event, not a row id (R1).** Every fact this
lane learns about a ticket's plan is written as one `plan_current` decision:
the ticket, the digest, the locator, the tracker's version and the author's
source, in the same unit as the plan row. The newest event decides; a row's
`rowid` and `created_at` decide nothing, and a `SUPERSEDED` row is not needed
for the decision. The same digest may become current again (A, B, A) or move
its locator: that is a new event and no new row. The event id carries the
digest, locator and version, so a repeat of one fact is one event and a new
fact is a new one.

**PLN-2, existing or missing.** An existing owner-authored plan is used as-is,
with no plan council: the digest recorded is the digest the tracker states for
the body it holds, and this module never re-derives it. A body read back with
CRLF is the case that tells the two apart.

A planless home is an **answer** (the lead's ruling of 2026-12-24):
`PlanView("", "", <the version a first publish takes as expected_version>,
None)`. Every refusal — `ADAPTER_REFUSED`, `ADAPTER_UNKNOWN`, anything else —
means "not known": no draft and no dispatch, because a refusal can also mean
"not allowed to read", and drafting over a plan that exists but cannot be read
is the fault PLN-2 forbids.

The request a missing plan becomes names the field the council's round record
binds (`plans.digest`) and the version the draft was made on, so `drafted()`
can refuse a home that moved since (R2): the caller passes that version, the
draft event stores it, and a home whose version is no longer it — or one that
now holds an owner's plan — is CONFLICT with nothing written.

A plan that is content-unusable is `plan_not_actionable`; a plan or a view
this module cannot trust is `plan_unknown`. One validator, `view()`, reads
every `PlanView` this lane sees, from any adapter and any document.

Stdlib only, Python 3.10.

CLI (one home's plan as a document; the registry's seed drives the same
`view()` and `actionable()` the product uses):

  python core/plan_home.py --plan <path>
"""
import argparse
import copy
import datetime
import hashlib
import json
import os
import re
import sys
from collections.abc import Mapping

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
import remote_writes  # noqa: E402

INTERFACE = "PlanHome"
SCHEMA = "bvh.plan_home/v1"

# The controls this module ships; core/control_registry.py scans it.
CONTROLS = ("ctl-pln-1-plan-home",)

PLANLESS = "planless"
EXISTING = "existing"
DRAFT = "draft"
CONFLICT = "conflict"

PLAN_HOME_REFUSED = "plan_home_refused"
PLAN_NOT_ACTIONABLE = "plan_not_actionable"
PLAN_UNKNOWN = "plan_unknown"

#: The ledger entity that decides which plan a ticket has (R1).
CURRENT = "plan_current"
#: The ledger entity a planner-lane request is recorded on.
DRAFT_REQUEST = "plan_draft"
ROUND_BINDS = "plans.digest"
DRAFT_LOCATOR = "ticket:%s"
#: A plan row whose digest_source says the owner wrote it (ledger.OWNER_PLAN_SOURCES).
OWNER_SOURCES = getattr(ledger_module, "OWNER_PLAN_SOURCES",
                        ("owner_comment", "owner_plan"))

CLARIFICATION = re.compile(
    r"(?im)^[ \t>#*\-]*\[?blocked[\s_-]*clarification\b[^\n]*$")


class PlanRefused(RuntimeError):
    """A plan the harness will not use, with the code and what it found."""

    def __init__(self, code, detail=None, call=None):
        self.code = code
        self.detail = detail
        self.call = call
        super().__init__(f"{INTERFACE}.{call or 'call'} refused: {code}"
                         + (f": {detail}" if detail else ""))


def digest_of(text):
    """The digest of a text we hold: the repo's one canonical text hash."""
    return ledger_module.text_hash(text)


def same_text(one, other):
    """Whether two renderings are the same text under that one normalisation."""
    if not isinstance(one, str) or not isinstance(other, str):
        return False
    return digest_of(one) == digest_of(other)


def document_text(text):
    """The one form of a plan's text: no trailing line breaks, exactly one.

    J2: the home gives the text back without its last line break, so both sides
    use this form — `plan_publish` normalises what it sends and digests, and the
    Jira adapter's `document_text` is the same one line. A digest approved before
    this form existed (a text already ending in one line break) keeps its meaning.
    """
    return (text or "").rstrip("\n") + "\n"


def check_home(home):
    """The project's plan home, or a refusal: the ticket is the only one."""
    if not isinstance(home, Mapping):   # a validated config is read-only
        raise PlanRefused("plan_home_refused", "plan_home is an object with a "
                          "kind (CFG-1)", call="check_home")
    kind = home.get("kind")
    if kind not in project_config.PLAN_HOME_KINDS:
        raise PlanRefused("plan_home_refused",
                          "%r is not a plan home; the ticket is the only one: %s"
                          % (kind, list(project_config.PLAN_HOME_KINDS)),
                          call="check_home")
    authors = home.get("allowed_authors")
    if authors is None:
        authors = ()
    if isinstance(authors, str) or not isinstance(authors, (list, tuple)):
        raise PlanRefused("plan_home_refused",
                          "allowed_authors is a list of author ids",
                          call="check_home")
    allowed = []
    for author in authors:
        if not isinstance(author, str) or not author.strip():
            raise PlanRefused("plan_home_refused",
                              "allowed_authors holds author ids, not %r"
                              % (author,), call="check_home")
        allowed.append(author)
    return {"kind": kind, "allowed_authors": tuple(allowed)}


def view(value, call="view"):
    """The one reader of a `PlanView`, or None for a home that holds no plan.

    Every module of this lane reads an adapter's answer through this: a text
    where a view belongs, a number where a locator or digest belongs, half a
    plan, or no view at all is `plan_unknown`; both fields empty is the
    planless answer (the lead's ruling).
    """
    if value is None:
        raise PlanRefused("plan_unknown", "the adapter answered no PlanView",
                          call=call)
    if not isinstance(value, ifc.PlanView):
        raise PlanRefused("plan_unknown", "the adapter answered a %s, not a "
                          "PlanView" % type(value).__name__, call=call)
    for name in ("locator", "digest", "version"):
        field = getattr(value, name)
        if not isinstance(field, str):
            raise PlanRefused("plan_unknown", "the plan's %s is a %s, not text"
                              % (name, type(field).__name__), call=call)
    if value.body is not None and not isinstance(value.body, str):
        raise PlanRefused("plan_unknown", "the plan's body is a %s, not text"
                          % type(value.body).__name__, call=call)
    locator = value.locator.strip()
    digest = value.digest.strip()
    if not locator and not digest:
        return None
    if not locator or not digest:
        raise PlanRefused("plan_unknown",
                          "the plan home answered half a plan (locator %r, "
                          "digest %r); an answer is both, or neither"
                          % (value.locator, value.digest), call=call)
    return value


def open_clarification(body):
    """The first line still open as a clarification, or None."""
    for match in CLARIFICATION.finditer(body):
        line = match.group(0).lower()
        if not any(word in line for word in ("closed", "resolved", "answered")):
            return match.group(0).strip()
    return None


def actionable(plan, home=None, author=None):
    """The closed predicate (A02): or a typed refusal, never a silent pass.

    An author the home cannot name is not the owner: with `allowed_authors`
    set, an unattributed plan is refused, not adopted (PLN-2's "owner-authored
    is used as-is" says what an unattributed one is not).
    """
    if plan.body is not None:
        if not jira_plan.is_approved_plan(plan.body):
            raise PlanRefused("plan_not_actionable", "the plan body carries no "
                              "approved marker (PLN-2)", call="actionable")
        marker = open_clarification(plan.body)
        if marker is not None:
            raise PlanRefused("plan_not_actionable",
                              "the plan carries an open clarification: %s"
                              % marker, call="actionable")
    allowed = (home or {}).get("allowed_authors") or ()
    if allowed:
        if author is None:
            raise PlanRefused("plan_not_actionable",
                              "the plan's author is not known, so it is not an "
                              "owner-authored plan (%s are allowed)"
                              % list(allowed), call="actionable")
        if author not in allowed:
            raise PlanRefused("plan_not_actionable",
                              "the plan's author %r is not one the home allows "
                              "(%s)" % (author, list(allowed)),
                              call="actionable")
    return True


def owner_authored(plan, home, author):
    """Whether this plan is one the owner wrote, as the home can tell."""
    allowed = (home or {}).get("allowed_authors") or ()
    if allowed:
        return author in allowed
    return author is not None


# -- whose text is in the home? One pure function (P1) ---------------------

EMPTY = "empty"
OURS = "ours"
OWNER = "owner"
STRANGER = "stranger"


def whose(view, facts):
    """Whose text the home holds: EMPTY, OURS, OWNER or STRANGER — purely.

    The one answer the tick, `drafted`, `publish`, `dispatchable` and the watch
    all use, on the view just read:

      * **EMPTY** — no plan (`view` is None, the planless answer);
      * **OURS** — the view's digest is the digest of a draft or a publish
        intent of this ledger (`facts["ours"]`), or it begins with the digest a
        publish intent's key carries (`facts["ours_prefixes"]`): a write whose
        reply was lost is still our text;
      * **OWNER** — the author's account id is one the project names in
        `plan_home.allowed_authors` (absent or empty means nobody) and is not
        the harness's own account (`facts["harness_account"]`);
      * **STRANGER** — anything else.

    The approved marker, the body's words, a cause name and a row's state
    decide nothing here: they say what a text is, never whose it is.
    """
    if view is None:
        return EMPTY
    digest = getattr(view, "digest", None)
    if isinstance(digest, str) and digest:
        if digest in (facts.get("ours") or ()):
            return OURS
        for prefix in facts.get("ours_prefixes") or ():
            if prefix and digest.startswith(prefix):
                return OURS
    author = facts.get("author")
    allowed = tuple(facts.get("allowed") or ())
    own = facts.get("harness_account")
    if isinstance(author, str) and author and author in allowed:
        if not (isinstance(own, str) and own and author == own):
            return OWNER
    return STRANGER


#: The intent key a publish writes: `bvh:publish-<KEY>-<digest12>-<base>`.
PUBLISH_KEY = "bvh:publish-%s-%s-%s"


def intent_digest_prefix(key, ticket):
    """The digest prefix a publish intent's key carries, or None."""
    head = "bvh:publish-%s-" % ticket
    if not isinstance(key, str) or not key.startswith(head):
        return None
    rest = key[len(head):]
    part = rest.split("-", 1)[0]
    return part if part and all(c in "0123456789abcdef" for c in part) else None


def our_prefixes(conn, ticket):
    """The digest prefixes of this ticket's publish intents (P1's OURS leg)."""
    out = set()
    for row in conn.execute(
            "SELECT key FROM remote_write_intents WHERE kind='plan_publish' "
            "AND ticket_key=?", (ticket,)).fetchall():
        part = intent_digest_prefix(row[0], ticket)
        if part:
            out.add(part)
    return out


def our_digests(conn, ticket, body=None):
    """The digests this ledger holds as a draft or a read-back of ours.

    J5: the body-hash leg is gone. The writer hashes the text *plus its key
    line*, so a body's own hash never matched an intent's `body_hash`; the
    intent key's digest prefix (`our_prefixes`) covers that case and is what
    `whose()` reads.
    """
    out = set()
    for row in conn.execute(
            "SELECT digest FROM plans WHERE ticket_key=? AND digest_source IN "
            "('drafted', 'read_back', 'harness')", (ticket,)).fetchall():
        out.add(row[0])
    return out


def facts_for(conn, ticket, home, view, author, harness_account=None,
              body=None):
    """The facts `whose()` reads, built from the ledger and the project's home."""
    return {"ours": our_digests(conn, ticket, body),
            "ours_prefixes": our_prefixes(conn, ticket),
            "allowed": tuple((home or {}).get("allowed_authors") or ()),
            "author": author, "harness_account": harness_account}


def written_body(adapter, ticket, plan):
    """The bytes the write is known by: what this adapter posts for this plan.

    An adapter that puts its own note above the text says so (`plan_body`);
    the writer compares the hash of these bytes with what the tracker holds, so
    the bare text there would leave every landed publish in doubt.
    """
    own = getattr(adapter, "plan_body", None)
    return own(ticket, plan) if own is not None else plan.body


def open_publish_intents(conn, ticket, body=None):
    """Our publish intents for the ticket that are still open, with their keys."""
    out = []
    for row in conn.execute(
            "SELECT key, state, body_hash FROM remote_write_intents WHERE "
            "kind='plan_publish' AND ticket_key=? AND state IN "
            "('INTENDED', 'WRITTEN', 'OUTCOME_UNKNOWN')", (ticket,)).fetchall():
        # the writer's own hash: of the text with its key line, not of the text
        if body is None or row["body_hash"] == remote_writes.body_hash(
                remote_writes.body_with_key(body, row["key"])):
            out.append({"key": row["key"], "state": row["state"]})
    return out


# -- the owner's act, as a line (P7) --------------------------------------

OWNER_LINE = re.compile(r"(?im)^[ \t*\-]*PLAN[ \t]+([A-Za-z0-9][A-Za-z0-9._-]*)"
                        r"[ \t]+([0-9a-f]{64})[ \t]*$")


def owner_line(ticket, digest):
    """The line the owner's act carries: `PLAN <KEY> <digest>`."""
    return "PLAN %s %s" % (ticket, digest)


def owner_act(conn, source_id):
    """(ticket, digest) the owner's own word names, or None.

    The register holds the line (`rulings.text`), and only a ruling the
    register knows as owner-authored counts; the last such line that parses
    wins, so one act names one ticket and one digest. A quoted line is not the
    owner's act (a quote is somebody writing about a line), and neither is a
    line inside quotes.
    """
    if not isinstance(source_id, str) or not source_id.strip():
        return None
    for row in conn.execute(
            "SELECT text FROM rulings WHERE source_id=? AND "
            "author_kind='owner' ORDER BY rowid DESC", (source_id,)).fetchall():
        text = row[0] or ""
        match = OWNER_LINE.search(text)
        if match is None:
            continue
        line = match.group(0)
        if '"' in line or "'" in line:
            continue
        return match.group(1), match.group(2)
    return None


def owner_endorsement(conn, ticket, digest):
    """The source id of the owner's line for exactly this digest, or None.

    The ruling of 2026-12-24 (L6): the owner's line for the digest the home
    holds **now** makes that text actionable — whoever wrote it. The text stays
    its author's; one changed byte ends the acceptance.
    """
    if not isinstance(ticket, str) or not isinstance(digest, str):
        return None
    for row in conn.execute(
            "SELECT source_id, text FROM rulings WHERE author_kind='owner' "
            "ORDER BY rowid DESC").fetchall():
        text = row[1] or ""
        for match in OWNER_LINE.finditer(text):
            line = match.group(0)
            if '"' in line or "'" in line:
                continue
            if match.group(1) == ticket and match.group(2) == digest:
                return row[0]
    return None


def author_of(adapter, ticket, plan):
    """The plan's author when the home can be attributed, else None."""
    try:
        comments = adapter.read_comments(ticket)
    except ifc.InterfaceRefused as exc:
        raise PlanRefused("plan_unknown", "the plan's comments cannot be read "
                          "(%s: %s)" % (exc.code, exc.detail or "no detail"),
                          call="author_of") from None
    tail = plan.locator.rsplit("/", 1)[-1] if plan.locator else ""
    for comment in comments:
        if tail and getattr(comment, "comment_id", None) == tail:
            return getattr(comment, "author_id", None)
    if plan.body:
        for comment in comments:
            body = getattr(comment, "body", None)
            if isinstance(body, str) and same_text(body, plan.body):
                return getattr(comment, "author_id", None)
    return None


# -- the current plan (R1) -------------------------------------------------

def _event_id(kind, ticket, value):
    seed = "%s:%s:%s" % (kind, ticket, value or "")
    return "plan-home-" + hashlib.sha256(seed.encode("utf-8")).hexdigest()[:24]


def current(conn, ticket):
    """The newest `plan_current` fact for the ticket, or None (R1: by seq)."""
    row = conn.execute(
        "SELECT payload FROM events WHERE entity_type=? AND entity_id=? "
        "ORDER BY seq DESC LIMIT 1", (CURRENT, ticket)).fetchone()
    if row is None:
        return None
    try:
        payload = json.loads(row[0] or "{}")
    except ValueError:
        return None
    return payload if isinstance(payload, dict) else None


def record_current(store, conn, ticket, *, digest, locator, version,
                   author_source, cause, at=""):
    """Write one current-plan event, inside the caller's unit.

    A repeat of the fact the newest event already holds writes nothing and
    returns it (`created=False`): one fact is one event. Any other fact is a
    new event, even when the digest is one the ledger has seen before.
    """
    at = at or datetime.datetime.now(datetime.timezone.utc).strftime(
        "%Y-%m-%dT%H:%M:%S")
    fact = {"ticket_key": ticket, "digest": digest, "locator": locator,
            "version": version, "author_source": author_source, "cause": cause}
    known = current(conn, ticket)
    if known is not None and all(known.get(key) == value
                                 for key, value in fact.items()):
        return known, False
    revision = store.current_revision(conn, CURRENT, ticket)
    event = ifc.Event(
        event_id=_event_id("current", ticket,
                           "%s|%s|%s|%d" % (digest, locator, version, revision)),
        kind="decision", entity_type=CURRENT, entity_id=ticket, at=at,
        actor="governor", actor_role="governor", ticket_key=ticket,
        evidence_hash=digest, payload=fact)
    store.append(conn, event,
                 store.current_revision(conn, CURRENT, ticket))
    return fact, True


def draft_request(ticket, home, base_version):
    return {"schema": SCHEMA, "verb": "plan_draft", "ticket_key": ticket,
            "home": {"kind": home["kind"],
                     "allowed_authors": list(home["allowed_authors"])},
            "base_version": base_version, "digest": None,
            "round_binds": ROUND_BINDS,
            "council": "the ticket's tier, plan path only (COU-4)",
            "rules": {"owner_plan_used_as_is": True,
                      "no_plan_council_for_an_owner_plan": True,
                      "no_code_without_a_verified_plan": True}}


class Resolution(object):
    """What the home answered: a plan used as-is, or a request to draft one."""

    __slots__ = ("status", "ticket", "plan", "digest", "locator", "version",
                 "author", "author_source", "request", "event_id", "recorded",
                 "plan_id", "base_version")

    def __init__(self, status, ticket=None, plan=None, digest=None,
                 locator=None, version=None, author=None, author_source=None,
                 request=None, event_id=None, recorded=False, plan_id=None,
                 base_version=None):
        self.status = status
        self.ticket = ticket
        self.plan = plan
        self.digest = digest
        self.locator = locator
        self.version = version
        self.author = author
        self.author_source = author_source
        self.request = request
        self.event_id = event_id
        self.recorded = recorded
        self.plan_id = plan_id
        self.base_version = base_version

    @property
    def existing(self):
        return self.status == EXISTING

    def as_dict(self):
        return {"schema": SCHEMA, "status": self.status,
                "ticket_key": self.ticket.key if self.ticket else None,
                "locator": self.locator, "digest": self.digest,
                "version": self.version, "author": self.author,
                "author_source": self.author_source, "plan_id": self.plan_id,
                "recorded": self.recorded, "event_id": self.event_id,
                "base_version": self.base_version, "request": self.request}


def _ticket_row(adapter, ticket):
    try:
        return adapter.read_ticket(ticket)
    except ifc.InterfaceRefused as exc:
        raise PlanRefused("plan_unknown", "the ticket cannot be read (%s: %s)"
                          % (exc.code, exc.detail or "no detail"),
                          call="read_ticket") from None


def _read(adapter, ticket):
    """(the adapter's answer as read, the plan or None for a planless home)."""
    try:
        raw = adapter.read_plan(ticket)
    except ifc.InterfaceRefused as exc:
        raise PlanRefused("plan_unknown", "the plan home could not be read "
                          "(%s: %s); a plan that exists but cannot be read is "
                          "never drafted over"
                          % (exc.code, exc.detail or "no detail"),
                          call="read_plan") from None
    return raw, view(raw, call="read_plan")


def _plan_id(ticket, digest):
    return "plan-" + hashlib.sha256(
        ("%s:%s" % (ticket, digest)).encode("utf-8")).hexdigest()[:24]


def _plan_row(conn, ticket, digest):
    return conn.execute("SELECT * FROM plans WHERE ticket_key=? AND digest=?",
                        (ticket, digest)).fetchone()


def existing_or_draft(adapter, store, conn, ticket, home, *, config=None,
                      lane=None, at=""):
    """The plan to work from: an owner plan as-is, a draft request, or — when
    the home already holds our text after a kill or a lost reply — that text,
    settled and recorded (P4)."""
    if not isinstance(ticket, str) or not ticket.strip():
        raise ifc.InterfaceRefused(INTERFACE, "existing_or_draft",
                                   ifc.ARGUMENT_MISSING, "a ticket key")
    home = check_home(home)
    at = at or datetime.datetime.now(datetime.timezone.utc).strftime(
        "%Y-%m-%dT%H:%M:%S")
    row = _ticket_row(adapter, ticket)
    raw, plan = _read(adapter, ticket)

    if plan is None:
        base = raw.version
        request = draft_request(ticket, home, base)
        event_id = _event_id("draft", ticket, base)
        existing = conn.execute(
            "SELECT payload FROM events WHERE entity_type=? AND entity_id=? "
            "AND id=?", (DRAFT_REQUEST, ticket, event_id)).fetchone()
        if existing is not None:
            return Resolution(DRAFT, ticket=row,
                              request=json.loads(existing[0] or "{}"),
                              event_id=event_id, base_version=base)
        event = ifc.Event(
            event_id=_event_id("draft", ticket, base), kind="decision",
            entity_type=DRAFT_REQUEST, entity_id=ticket, at=at,
            actor="governor", actor_role="governor", ticket_key=ticket,
            payload=request)
        store.append(conn, event,
                     store.current_revision(conn, DRAFT_REQUEST, ticket))
        return Resolution(DRAFT, ticket=row, request=request,
                          event_id=event.event_id, base_version=base)

    author = _author_or_none(adapter, ticket, plan, home)
    facts = facts_for(conn, ticket, home, plan, author, body=plan.body)
    side = whose(plan, facts)
    if side == STRANGER:
        endorsed = owner_endorsement(conn, ticket, plan.digest)
        if endorsed is None:
            raise PlanRefused(
                "plan_not_actionable", "the plan in the home (%r) is not the "
                "owner's: the author %r is not one the project names in "
                "plan_home.allowed_authors, it is not a text this harness "
                "drafted or published, and the owner has not written the line "
                "%r" % (plan.locator, author,
                        owner_line(ticket, plan.digest)),
                call="existing_or_draft")
        # L6: the owner's line for exactly this digest makes the text
        # actionable. It stays its author's text — the row keeps the home's
        # author as the source of what stands there, and the line as the
        # approval — and one changed byte ends the acceptance.
        with store.unit(conn):
            made = _plan_row(conn, ticket, plan.digest)
            if made is None:
                store.record_plan(
                    conn, _plan_id(ticket, plan.digest), ticket, plan.locator,
                    plan.digest, state="VERIFIED",
                    digest_source="owner_plan", owner_source_id=endorsed,
                    at=at)
            fact, created = record_current(
                store, conn, ticket, digest=plan.digest,
                locator=plan.locator, version=plan.version,
                author_source=author or "unknown", cause="owner_endorsed",
                at=at)
        return Resolution(EXISTING, ticket=row, plan=plan, digest=plan.digest,
                          locator=plan.locator, version=plan.version,
                          author=author, author_source=author or "unknown",
                          event_id=_event_id("current", ticket,
                                             "%s|%s|%s" % (plan.digest,
                                                           plan.locator,
                                                           plan.version)),
                          recorded=created, plan_id=_plan_id(ticket,
                                                             plan.digest),
                          base_version=plan.version)
    if side == OWNER:
        actionable(plan, home, author)
        source = author
        digest_source = "owner_plan"
        cause = "owner_plan_consumed"
        author_source = author
    else:                     # OURS (P3): the harness's plan stays the harness's
        source = None
        digest_source = "read_back"
        cause = "harness_plan_consumed"
        author_source = "harness"
        if config is not None and open_publish_intents(
                conn, ticket, written_body(adapter, ticket, plan)):
            # P4 by the tick too: settle our own intent and record it, never a
            # second write
            import plan_publish                      # noqa: PLC0415 - a cycle
            plan_publish.settle_open(adapter, store, ticket, plan.body, config,
                                     lane=lane or "governor",
                                     at=at)

    made = _plan_row(conn, ticket, plan.digest)
    with store.unit(conn):
        if made is None:
            store.record_plan(
                conn, _plan_id(ticket, plan.digest), ticket, plan.locator,
                plan.digest, state="VERIFIED", digest_source=digest_source,
                owner_source_id=source, at=at)
        fact, created = record_current(
            store, conn, ticket, digest=plan.digest, locator=plan.locator,
            version=plan.version, author_source=author_source,
            cause=cause, at=at)
    return Resolution(EXISTING, ticket=row, plan=plan, digest=plan.digest,
                      locator=plan.locator, version=plan.version, author=author,
                      author_source=author or "unknown",
                      event_id=_event_id("current", ticket,
                                         "%s|%s|%s" % (plan.digest,
                                                       plan.locator,
                                                       plan.version)),
                      recorded=created, plan_id=_plan_id(ticket, plan.digest),
                      base_version=plan.version)


def _author_or_none(adapter, ticket, plan, home):
    """The author, when the home can be attributed; a refusal otherwise.

    Without `allowed_authors` the platform's own restriction is the home's
    rule (a comment nobody may write is not a plan), so an unattributed plan is
    accepted there and refused where the home says who may author one.
    """
    allowed = home.get("allowed_authors") or ()
    if not allowed and not plan.locator:
        return None
    try:
        return author_of(adapter, ticket, plan)
    except PlanRefused:
        if allowed:
            raise
        return None


def drafted(store, conn, ticket, body, home, base_version, *, at=""):
    """Record the planner lane's draft, over the version the draft was based on."""
    if not isinstance(ticket, str) or not ticket.strip():
        raise ifc.InterfaceRefused(INTERFACE, "drafted", ifc.ARGUMENT_MISSING,
                                   "a ticket key")
    home = check_home(home)
    if not isinstance(body, str) or not body.strip():
        raise ifc.InterfaceRefused(INTERFACE, "drafted", ifc.ARGUMENT_MISSING,
                                   "a draft plan body")
    if not isinstance(base_version, str):
        raise ifc.InterfaceRefused(INTERFACE, "drafted", ifc.ARGUMENT_MISSING,
                                   "the version the draft was based on")
    at = at or datetime.datetime.now(datetime.timezone.utc).strftime(
        "%Y-%m-%dT%H:%M:%S")
    digest = digest_of(body)
    known = current(conn, ticket)
    if known is not None:
        if known.get("version") != base_version:
            return {"status": CONFLICT, "digest": digest,
                    "base_version": base_version, "written": False,
                    "detail": "the home moved since the draft was based on it: "
                              "the ledger's current plan is at %r, this draft "
                              "was made on %r"
                              % (known.get("version"), base_version)}
        if known.get("cause") != "harness_plan_consumed":
            return {"status": CONFLICT, "digest": digest,
                    "base_version": base_version, "written": False,
                    "detail": "the ticket holds a plan that is not the "
                              "harness's (cause %r); the harness does not "
                              "draft over it (PLN-2)"
                              % (known.get("cause"),)}
    plan_id = _plan_id(ticket, digest)
    locator = DRAFT_LOCATOR % ticket
    event_id = _event_id("drafted", ticket, "%s|%s" % (digest, base_version))
    existing = conn.execute(
        "SELECT payload FROM events WHERE entity_type=? AND entity_id=? AND "
        "id=?", (DRAFT_REQUEST, ticket, event_id)).fetchone()
    if existing is not None:
        return {"status": DRAFT, "plan_id": plan_id, "digest": digest,
                "locator": locator, "base_version": base_version,
                "round_binds": ROUND_BINDS, "event_id": event_id,
                "written": False}
    with store.unit(conn):
        if _plan_row(conn, ticket, digest) is None:
            store.record_plan(conn, plan_id, ticket, locator, digest,
                              state="DRAFT", digest_source="drafted", at=at)
        event = ifc.Event(
            event_id=event_id,
            kind="decision", entity_type=DRAFT_REQUEST, entity_id=ticket,
            at=at, actor="planner", actor_role="planner", ticket_key=ticket,
            evidence_hash=digest,
            payload={"status": DRAFT, "plan_id": plan_id, "digest": digest,
                     "locator": locator, "base_version": base_version,
                     "round_binds": ROUND_BINDS,
                     "council": "the ticket's tier, plan path only (COU-4)"})
        store.append(conn, event,
                     store.current_revision(conn, DRAFT_REQUEST, ticket))
    return {"status": DRAFT, "plan_id": plan_id, "digest": digest,
            "locator": locator, "base_version": base_version,
            "round_binds": ROUND_BINDS, "event_id": event.event_id,
            "written": True}


# -- the CLI ---------------------------------------------------------------

def classify(document):
    """The CLI's answer over a plan document: `view()` and `actionable()`."""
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
                          request=draft_request(key, home, ""))
    if not isinstance(row, dict):
        raise ifc.InterfaceRefused(INTERFACE, "classify", ifc.SCHEMA_REFUSED,
                                   "plan is an object or absent")
    unknown = sorted(set(row) - {"locator", "digest", "version", "body",
                                 "author"})
    if unknown:
        raise ifc.InterfaceRefused(INTERFACE, "classify", ifc.SCHEMA_REFUSED,
                                   "unknown plan key: %s" % unknown)
    author = row.get("author")
    if author is not None and not isinstance(author, str):
        raise ifc.InterfaceRefused(INTERFACE, "classify", ifc.SCHEMA_REFUSED,
                                   "plan.author is text or absent")
    plan = view(ifc.PlanView(locator=row.get("locator", ""),
                             digest=row.get("digest", ""),
                             version=row.get("version", ""),
                             body=row.get("body")), call="classify")
    if plan is None:
        return Resolution(DRAFT, ticket=ticket,
                          request=draft_request(key, home, ""))
    actionable(plan, home, author)
    return Resolution(EXISTING, ticket=ticket, plan=plan, digest=plan.digest,
                      locator=plan.locator, version=plan.version,
                      author=author, base_version=plan.version)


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
