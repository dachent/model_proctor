#!/usr/bin/env python3
"""readiness — TRK-1: the dependency graph, one order, and the block.

Readiness is three facts and one record:

  * **The graph is read, not assumed.** `ready()` walks the adapter's pages and
    builds the edges from `TicketView.dependencies`, which every adapter
    normalises into "must be complete first" (A24: the project's config names
    which link means that, default the provider's inward one). A cycle — or a
    ticket that depends on itself — is a refused input, named by its keys, never
    an order nobody can complete.
  * **A page that was not read is not an empty board.** A 403/404 raises
    `ADAPTER_UNKNOWN` from the adapter, and it comes back as BLOCKED with the
    page named; so does paging that cannot be shown complete — a page repeated,
    a page with nothing new on it, or more pages than the bound (all
    `pagination_unverified`) — and an answer that is not a page at all. The one
    thing readiness never returns is an empty list that reads as "nothing to do"
    (D4): an empty board is BLOCKED with `no_ready_work`.
  * **Paging by the lead's ruling of 2026-12-24.** `page` from 1 and `page_size`
    travel in the query the frozen signature already takes, and the read goes on
    until an **empty** page: a server may cap a page below what was asked, so a
    short page is not the end. A ticket on two pages counts once.
  * **One order.** Dependencies first, ties by key, so two ticks choose the same
    ticket from the same board.

The block is a ledger row, not a print: `ReadinessHandlers` gives
`StateCommands` one verb (`readiness_scan`), and the handler writes the answer
as one `decision` event on the connection and inside the unit the spool row and
the answer are written on — P01's rules, no second queue and no second writer.
GOV-1's escalation then has a record to read.

Stdlib only, Python 3.10.

CLI:
  python core/readiness.py --graph <path>
"""
import argparse
import hashlib
import json
import os
import sys

_HERE = os.path.dirname(os.path.abspath(__file__))
if _HERE not in sys.path:
    sys.path.insert(0, _HERE)

import gate_base  # noqa: E402
import interfaces as ifc  # noqa: E402

INTERFACE = "Readiness"
SCHEMA = "bvh.readiness/v1"

# The controls this module ships; core/control_registry.py scans it.
CONTROLS = ("ctl-trk-1-readiness",)

# The verbs this module answers through StateCommands; a closed set, given at
# construction.
HANDLER_VERBS = ("readiness_scan",)

READY = "READY"
BLOCKED = "BLOCKED"

NO_READY_WORK = "no_ready_work"
ADAPTER_UNKNOWN = "adapter_unknown"
PAGINATION_UNVERIFIED = "pagination_unverified"
PAGINATION_NO_NEW = "no_new_tickets"
PAGINATION_PAGE_CAP = "page_cap"
ANSWER_NOT_A_PAGE = "answer_not_a_page"
CYCLE = "cycle"

PAGE_SIZE = 50
MAX_PAGES = 200


class Readiness(object):
    """One answer: an order, or the reason there is none."""

    __slots__ = ("status", "ready", "blocked", "pages", "reason")

    def __init__(self, status, ready=(), blocked=(), pages=0, reason=None):
        self.status = status
        self.ready = tuple(ready)
        self.blocked = tuple(blocked)
        self.pages = pages
        self.reason = reason

    @property
    def ok(self):
        return self.status == READY

    def keys(self):
        return [one.key for one in self.ready]

    def as_dict(self):
        return {"schema": SCHEMA, "status": self.status, "reason": self.reason,
                "ready": self.keys(), "blocked": [dict(one) for one in self.blocked],
                "pages": self.pages}

    def __repr__(self):
        return (f"Readiness(status={self.status!r}, reason={self.reason!r}, "
                f"ready={self.keys()!r}, pages={self.pages})")


def _blocked(reason, pages=0, **record):
    record.setdefault("reason", reason)
    record.setdefault("pages", pages)
    return Readiness(BLOCKED, blocked=(record,), pages=pages, reason=reason)


def _whole(value, default):
    """A page size a caller gave: a whole number, or the default, or a refusal."""
    if value is None:
        return default
    if isinstance(value, bool) or not isinstance(value, int):
        raise ifc.InterfaceRefused(INTERFACE, "ready", ifc.ARGUMENT_MISSING,
                                   "page_size and max_pages are whole numbers")
    return value


def order_of(tickets):
    """The eligible order of one board: dependencies first, ties by key.

    A dependency that is not on the board is complete as far as the adapter is
    concerned (it said the dependent is ready), so it adds no edge. Nothing is
    dropped: a key inside a cycle refuses the whole board by name, because half
    an order would read as a plan.
    """
    by_key = {}
    for one in tickets:
        by_key.setdefault(one.key, one)
    edges = {}
    for key, one in by_key.items():
        edges[key] = sorted(set(dep for dep in one.dependencies
                                if dep in by_key))
    cycle = _cycle_in(edges)
    if cycle:
        raise ifc.InterfaceRefused(
            INTERFACE, "ready", ifc.SCHEMA_REFUSED,
            "%s: %s: the graph cannot be ordered, so nothing here is ready"
            % (CYCLE, " -> ".join(cycle)))
    blocked_by = dict((key, len(deps)) for key, deps in edges.items())
    open_keys = [key for key, count in blocked_by.items() if count == 0]
    order = []
    while open_keys:
        open_keys.sort()
        key = open_keys.pop(0)
        order.append(by_key[key])
        for other, deps in edges.items():
            if key in deps:
                blocked_by[other] -= 1
                if blocked_by[other] == 0:
                    open_keys.append(other)
    if len(order) != len(by_key):
        # Kahn leaves a node behind only through a cycle, which is refused above
        raise ifc.InterfaceRefused(INTERFACE, "ready", ifc.SCHEMA_REFUSED,
                                   "%s: the order is incomplete" % CYCLE)
    return tuple(order)


def _cycle_in(edges):
    """One cycle as a list of keys, or None. Deterministic: the lowest key first."""
    state = {}
    for start in sorted(edges):
        if state.get(start):
            continue
        stack = []
        walk = [(start, iter(edges[start]))]
        state[start] = "open"
        stack.append(start)
        while walk:
            node, children = walk[-1]
            stepped = False
            for child in children:
                if state.get(child) == "open":
                    return stack[stack.index(child):] + [child]
                if not state.get(child):
                    state[child] = "open"
                    stack.append(child)
                    walk.append((child, iter(edges[child])))
                    stepped = True
                    break
            if not stepped:
                state[node] = "done"
                walk.pop()
                stack.pop()
    return None


def classify(tickets, pages=0, query=None):
    """One page set, answered: the order, or BLOCKED with its reason."""
    tickets = list(tickets)
    if not tickets:
        return _blocked(NO_READY_WORK, pages=pages, query=dict(query or {}))
    return Readiness(READY, ready=order_of(tickets), pages=pages)


def ready(adapter, query=None, *, page_size=None, max_pages=None):
    """Read every page and answer with one order, or BLOCKED and its reason.

    Paging (lead ruling 2026-12-24): `page` from 1 and `page_size` in the query
    the frozen signature already takes; the read goes on until an **empty**
    page, because a server may cap the page below what was asked and a short
    page would then lose the rest in silence. A page that carries nothing new, a
    page repeated, or more pages than the bound is `pagination_unverified` and
    BLOCKED — a part of the board is never reported as the board.
    """
    page_size = _whole(page_size, PAGE_SIZE)
    max_pages = _whole(max_pages, MAX_PAGES)
    if page_size < 1 or max_pages < 1:
        raise ifc.InterfaceRefused(INTERFACE, "ready", ifc.ARGUMENT_MISSING,
                                   "page_size and max_pages are whole numbers "
                                   "of at least 1")
    query = dict(query or {})
    tickets = []
    seen = set()
    page = 1
    while True:
        request = dict(query)
        request["page"] = page
        request["page_size"] = page_size
        try:
            answer = adapter.list_ready(request)
        except ifc.InterfaceRefused as exc:
            # a 403/404 (or any other refusal) is a page nobody read: BLOCKED
            # with the page named, never an empty board
            reason = ADAPTER_UNKNOWN if exc.code == ifc.ADAPTER_UNKNOWN \
                else exc.code
            return _blocked(reason, pages=page - 1,
                            page=page, code=exc.code, detail=str(exc),
                            query=dict(query))
        if not isinstance(answer, (list, tuple)):
            return _blocked(ANSWER_NOT_A_PAGE, pages=page - 1, page=page,
                            got=type(answer).__name__, query=dict(query))
        for one in answer:
            if not hasattr(one, "key") or not hasattr(one, "dependencies"):
                # a page of something that is not a ticket is an adapter fault
                # to name, not a traceback out of the governor's tick
                return _blocked(ANSWER_NOT_A_PAGE, pages=page - 1, page=page,
                                got=type(one).__name__, query=dict(query))
        if not answer:
            return classify(tickets, pages=page - 1, query=query)
        fresh = [one for one in answer if one.key not in seen]
        if not fresh:
            # the same tickets again with nothing new: paging cannot be shown
            # complete, so this is not the whole board
            return _blocked(PAGINATION_UNVERIFIED, pages=page, page=page,
                            detail=PAGINATION_NO_NEW,
                            repeated=[one.key for one in answer],
                            query=dict(query))
        seen.update(one.key for one in fresh)
        tickets.extend(fresh)
        if page >= max_pages:
            return _blocked(PAGINATION_UNVERIFIED, pages=page, page=page,
                            detail=PAGINATION_PAGE_CAP, max_pages=max_pages,
                            query=dict(query))
        page += 1


class ReadinessHandlers(object):
    """The one verb readiness adds to `StateCommands`, and its record.

    Build it once per governor with the project's adapter and hand `mapping()`
    to `StateCommands(..., handlers=...)`. The handler writes its one `decision`
    event on the connection it is given: it opens, commits and publishes
    nothing.
    """

    def __init__(self, adapter, *, clock=None):
        self.adapter = adapter
        self._clock = clock

    def mapping(self):
        return {verb: getattr(self, verb) for verb in HANDLER_VERBS}

    def readiness_scan(self, conn, ledger, request):
        payload = getattr(request, "payload", None) or {}
        project = payload.get("project_id")
        if not isinstance(project, str) or not project.strip():
            # a decision with no subject is not a record
            raise ifc.InterfaceRefused(
                INTERFACE, "readiness_scan", ifc.REQUEST_INVALID,
                "the payload names the project_id the answer belongs to")
        query = payload.get("query") or {}
        if not isinstance(query, dict):
            raise ifc.InterfaceRefused(
                INTERFACE, "readiness_scan", ifc.REQUEST_INVALID,
                "query is an object of adapter keys")
        answer = ready(self.adapter, query,
                       page_size=payload.get("page_size"),
                       max_pages=payload.get("max_pages"))
        event = ifc.Event(
            event_id=readiness_event_id(request, project, answer),
            kind="decision", entity_type="readiness", entity_id=project,
            at=_utc(self._clock), actor="governor", actor_role="governor",
            register_revision=request.register_revision,
            payload=answer.as_dict())
        ledger.append(conn, event,
                      ledger.current_revision(conn, "readiness", project))
        body = answer.as_dict()
        body["event_id"] = event.event_id
        return body


def readiness_event_id(request, project, answer):
    """One id per (request, project, order): a replay cannot mint a second."""
    seed = "%s:%s:%s:%s" % (request.sid, request.request_id, project,
                            ",".join(answer.keys()) or answer.reason)
    return "readiness-" + hashlib.sha256(seed.encode("utf-8")).hexdigest()[:24]


def _utc(clock):
    import datetime
    moment = clock() if callable(clock) else None
    if moment is None:
        moment = datetime.datetime.now(datetime.timezone.utc).timestamp()
    return datetime.datetime.fromtimestamp(
        float(moment), datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S")


def _tickets_from(document):
    """A graph document -> TicketViews. A shape nobody defined is a refusal."""
    if not isinstance(document, dict):
        raise ifc.InterfaceRefused(INTERFACE, "classify", ifc.SCHEMA_REFUSED,
                                   "the document is an object with tickets")
    unknown = sorted(set(document) - {"schema", "query", "tickets"})
    if unknown:
        raise ifc.InterfaceRefused(INTERFACE, "classify", ifc.SCHEMA_REFUSED,
                                   "unknown key: %s" % unknown)
    if "schema" in document and document["schema"] != SCHEMA:
        # a document is not believed about what it is: the version it claims is
        # the version this module reads, or it is refused
        raise ifc.InterfaceRefused(INTERFACE, "classify", ifc.SCHEMA_REFUSED,
                                   "schema: the document says %r, this reader "
                                   "reads %r" % (document["schema"], SCHEMA))
    rows = document.get("tickets")
    if not isinstance(rows, list):
        raise ifc.InterfaceRefused(INTERFACE, "classify", ifc.SCHEMA_REFUSED,
                                   "tickets is a list")
    tickets = []
    for row in rows:
        if not isinstance(row, dict):
            raise ifc.InterfaceRefused(INTERFACE, "classify", ifc.SCHEMA_REFUSED,
                                       "every ticket is an object")
        extra = sorted(set(row) - {"key", "state", "revision", "title",
                                   "dependencies"})
        if extra:
            raise ifc.InterfaceRefused(INTERFACE, "classify", ifc.SCHEMA_REFUSED,
                                       "unknown ticket key: %s" % extra)
        key = row.get("key")
        if not isinstance(key, str) or not key.strip():
            raise ifc.InterfaceRefused(INTERFACE, "classify", ifc.SCHEMA_REFUSED,
                                       "every ticket names its key")
        deps = row.get("dependencies", [])
        if not isinstance(deps, list) or any(not isinstance(dep, str) or
                                            not dep.strip() for dep in deps):
            raise ifc.InterfaceRefused(INTERFACE, "classify", ifc.SCHEMA_REFUSED,
                                       "%s: dependencies are key strings" % key)
        revision = row.get("revision", 1)
        if isinstance(revision, bool) or not isinstance(revision, int):
            raise ifc.InterfaceRefused(INTERFACE, "classify", ifc.SCHEMA_REFUSED,
                                       "%s: revision is a whole number" % key)
        tickets.append(ifc.TicketView(
            key=key, state=str(row.get("state") or "READY"), revision=revision,
            title=row.get("title"), dependencies=tuple(deps)))
    return tickets


def main(argv=None):
    parser = argparse.ArgumentParser(
        description="Answer one dependency graph's eligibility order (TRK-1).")
    parser.add_argument("--graph", required=True, metavar="PATH")
    args = parser.parse_args(sys.argv[1:] if argv is None else list(argv))
    try:
        document = gate_base.read_json_file(args.graph, name="graph")
        answer = classify(_tickets_from(document),
                          query=document.get("query") if isinstance(
                              document, dict) else None)
    except gate_base.InputRefused as exc:
        print(json.dumps({"ok": False, "code": exc.code, "detail": str(exc),
                          "counts": exc.counts}, indent=2))
        return 1
    except ifc.InterfaceRefused as exc:
        print(json.dumps({"ok": False, "code": exc.code, "field": exc.call,
                          "detail": exc.detail}, indent=2))
        return 1
    report = answer.as_dict()
    report["ok"] = answer.ok
    print(json.dumps(report, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    sys.exit(main())
