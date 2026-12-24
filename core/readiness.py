#!/usr/bin/env python3
"""readiness — TRK-1: the board, what may start, and what waits for what.

The adapter offers the **board**: every ticket of the selection that is not
finished, with its state and its links, the members of a cycle included. This
module alone judges it (lead ruling 2026-12-24, points 1-3):

  * **ready** = the ticket's own state lets work begin or go on, *and* every
    blocker is complete. Everything else is in `blocked`, one entry per ticket,
    naming the blocker and the reason;
  * a blocker that is on no page is read with `read_ticket`; one that cannot be
    read leaves its dependent BLOCKED with `blocker_unknown`;
  * **complete** = the tracker says done *and*, where our ledger knows the
    blocker, its ledger state is DONE too (`not_landed` when it is not);
  * a cycle blocks its members and whatever hangs on them, each named with the
    cycle, and the rest of the board stays ready;
  * keys are compared exactly; a key that is not a key (a space, another case, a
    non-string) is a wrong shape — a ticket whose own key is unusable stops the
    whole scan, and a ticket whose links are unusable is blocked `unreadable`.

`scan()` is the read and nothing else: it runs outside every transaction (the
governor calls it, or a command carries the finished read), reads until two
reads in a row agree in keys, states and links (at most three), then reads the
off-board blockers. `judge()` is pure. The scan's digest is the hash of what was
read, so a command cannot carry a board other than the one it names.

`ReadinessHandlers` records one result: the command carries the finished read,
the handler re-derives its digest and refuses a mismatch, and writes one
`decision` event on the connection it is given — inside P01's unit, with no
network work of its own.

Stdlib only, Python 3.10.

CLI:
  python core/readiness.py --graph <path>   (a read document; exit 0 READY or an
                                             honest empty board, 3 BLOCKED, 2 a
                                             refused input)
"""
import argparse
import hashlib
import json
import os
import re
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

# The verbs this module answers through StateCommands; a closed set.
HANDLER_VERBS = ("readiness_scan",)

READY = "READY"
BLOCKED = "BLOCKED"
EMPTY = "EMPTY"

# Why a board, or one ticket on it, is not ready.
NO_READY_WORK = "no_ready_work"
EMPTY_BOARD = "empty_board"
READ_FAULT = "read_fault"
PAGINATION_UNVERIFIED = "pagination_unverified"
ANSWER_NOT_A_PAGE = "answer_not_a_page"
BOARD_MOVING = "board_moving"
CYCLE = "cycle"
STATE_NOT_WORKABLE = "state_not_workable"
BLOCKER_NOT_COMPLETE = "blocker_not_complete"
NOT_LANDED = "not_landed"
BLOCKER_UNKNOWN = "blocker_unknown"
UNREADABLE = "unreadable"
UNUSABLE_KEY = "unusable_key"

# A key is compared exactly and looks like one: no space, one case.
KEY_PATTERN = re.compile(r"^[A-Z][A-Z0-9]{0,9}-[0-9]{1,6}$")

# A24: the two link names whose direction is known. The project's config names
# which one means "this linked key must be complete first".
BLOCKS_LINKS = ("is blocked by", "blocks")

# The shipped state vocabulary, until CFG-2's settings read supplies the
# project's own (S-PLN-D). A ticket on the board whose state is done is not
# workable; one in a holding state cannot begin.
DEFAULT_DONE = ("DONE", "done", "CLOSED", "Closed")
DEFAULT_NOT_WORKABLE = ("BLOCKED", "blocked", "ON HOLD", "On hold", "on hold")

PAGE_SIZE = 50
MAX_PAGES = 200
BOARD_READS = 3


class Read(object):
    """What one scan saw: the board, the off-board blockers, and its hash."""

    __slots__ = ("query", "blocks_link", "tickets", "offboard", "faults",
                 "pages", "board_reads", "digest")

    def __init__(self, tickets=(), offboard=None, faults=(), pages=0,
                 board_reads=0, query=None, blocks_link=BLOCKS_LINKS[0]):
        self.query = dict(query or {})
        self.blocks_link = blocks_link
        self.tickets = tuple(tickets)
        self.offboard = dict(offboard or {})
        self.faults = tuple(faults)
        self.pages = pages
        self.board_reads = board_reads
        self.digest = digest_of(self)

    def as_dict(self):
        return {"schema": SCHEMA, "query": dict(self.query),
                "blocks_link": self.blocks_link,
                "tickets": [dict(one) for one in self.tickets],
                "offboard": dict(self.offboard),
                "faults": [dict(one) for one in self.faults],
                "pages": self.pages, "board_reads": self.board_reads,
                "digest": self.digest}

    def __repr__(self):
        return ("Read(tickets=%d, offboard=%d, faults=%d, pages=%d, digest=%r)"
                % (len(self.tickets), len(self.offboard), len(self.faults),
                   self.pages, self.digest[:12]))


class Readiness(object):
    """One judgement: what may start, what waits, and why."""

    __slots__ = ("status", "ready", "blocked", "pages", "reason", "digest",
                 "board_reads")

    def __init__(self, status, ready=(), blocked=(), pages=0, reason=None,
                 digest=None, board_reads=0):
        self.status = status
        self.ready = tuple(ready)
        self.blocked = tuple(blocked)
        self.pages = pages
        self.reason = reason
        self.digest = digest
        self.board_reads = board_reads

    @property
    def ok(self):
        return self.status in (READY, EMPTY)

    def keys(self):
        return [one["key"] for one in self.ready]

    def as_dict(self):
        return {"schema": SCHEMA, "status": self.status, "reason": self.reason,
                "ready": [dict(one) for one in self.ready],
                "blocked": [dict(one) for one in self.blocked],
                "pages": self.pages, "board_reads": self.board_reads,
                "digest": self.digest}

    def __repr__(self):
        return ("Readiness(status=%r, reason=%r, ready=%r, blocked=%d)"
                % (self.status, self.reason, self.keys(), len(self.blocked)))


def digest_of(read):
    """The hash of what was read: the board, its blockers, its faults."""
    body = {"blocks_link": read.blocks_link,
            "tickets": sorted((dict(one) for one in read.tickets),
                              key=lambda one: str(one.get("key"))),
            "offboard": {key: read.offboard[key] for key in sorted(read.offboard)},
            "faults": [dict(one) for one in read.faults],
            "board_reads": read.board_reads}
    text = json.dumps(body, sort_keys=True, separators=(",", ":"),
                      ensure_ascii=False)
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


# -- the read ---------------------------------------------------------------
ADAPTER_CODE = {ifc.ADAPTER_UNKNOWN: "adapter_unknown",
                ifc.ADAPTER_REFUSED: "adapter_refused"}


def _ticket_shape(one):
    """(row, reason): a ticket row, or why this item is not one (ruling 6).

    An item with no key at all is not a ticket (the page is wrong); an item whose
    key is not a key stops the scan, because nothing on the board can be named
    reliably; an item whose links are unusable is that ticket's own fault.
    """
    if not hasattr(one, "key"):
        return None, ANSWER_NOT_A_PAGE
    key = getattr(one, "key", None)
    if not isinstance(key, str) or not KEY_PATTERN.match(key):
        return None, UNUSABLE_KEY
    state = getattr(one, "state", None)
    deps = getattr(one, "dependencies", None)
    row = {"key": key, "state": state if isinstance(state, str) else None,
           "dependencies": []}
    if not isinstance(deps, (list, tuple)):
        # "A-2" read as a string is a link list nobody can read, never five
        # single-letter edges
        return row, UNREADABLE
    for dep in deps:
        if not isinstance(dep, str) or not KEY_PATTERN.match(dep):
            return row, UNREADABLE
    row["dependencies"] = sorted(set(deps))
    return row, None


def _page(adapter, query, page, page_size):
    """One page: (tickets, reason, detail) — any fault is a reason, never a raise."""
    request = dict(query)
    request["page"] = page
    request["page_size"] = page_size
    try:
        answer = adapter.list_ready(request)
    except ifc.InterfaceRefused as exc:
        return None, ADAPTER_CODE.get(exc.code, READ_FAULT), str(exc)
    except Exception as exc:                     # a fault of the read is BLOCKED
        return None, READ_FAULT, "%s: %s" % (type(exc).__name__, exc)
    if not isinstance(answer, (list, tuple)):
        return None, ANSWER_NOT_A_PAGE, "the adapter answered with %s" % (
            type(answer).__name__,)
    return list(answer), None, None


def _board_once(adapter, query, page_size, max_pages):
    """One read of the board. Returns (tickets, pages, reason, detail, page)."""
    tickets, seen, pages = [], set(), 0
    page = 1
    while True:
        answer, reason, detail = _page(adapter, query, page, page_size)
        if reason is not None:
            return tickets, pages, reason, detail, page
        if not answer:
            return tickets, pages, None, None, None
        fresh = []
        for one in answer:
            row, shape = _ticket_shape(one)
            if row is None:
                # the page is not a page, or a key nobody can name: either way
                # nothing here is judged from a guess
                return tickets, pages, shape, None, page
            if shape == UNREADABLE:
                row["reason"] = UNREADABLE
            elif row["key"] in seen:
                continue
            else:
                seen.add(row["key"])
            fresh.append(row)
        tickets.extend(fresh)
        pages = page
        if not fresh:
            # the same page again with nothing new: a part is not the board
            return tickets, pages, PAGINATION_UNVERIFIED, "no_new_tickets", page
        if page >= max_pages:
            return tickets, pages, PAGINATION_UNVERIFIED, "page_cap", page
        page += 1


def _signature(tickets):
    return sorted((one.get("key"), one.get("state"),
                   tuple(one.get("dependencies") or ()),
                   one.get("reason")) for one in tickets)


def _bounded(value, default, name):
    if value is None:
        return default
    if isinstance(value, bool) or not isinstance(value, int):
        raise ifc.InterfaceRefused(INTERFACE, "scan", ifc.ARGUMENT_MISSING,
                                   "%s is a whole number" % name)
    return value


def scan(adapter, query=None, *, blocks_link=BLOCKS_LINKS[0],
         page_size=PAGE_SIZE, max_pages=MAX_PAGES, reads=BOARD_READS):
    """Read the board and the off-board blockers. No transaction, no store.

    The board is read until two reads in a row agree in keys, states and links
    (at most `reads`); a board that will not settle is `board_moving`.
    """
    query = dict(query or {})
    if blocks_link not in BLOCKS_LINKS:
        raise ifc.InterfaceRefused(INTERFACE, "scan", ifc.ARGUMENT_MISSING,
                                   "blocks_link is one of %s, not %r"
                                   % (list(BLOCKS_LINKS), blocks_link))
    page_size = _bounded(page_size, PAGE_SIZE, "page_size")
    max_pages = _bounded(max_pages, MAX_PAGES, "max_pages")
    reads = _bounded(reads, BOARD_READS, "reads")
    previous, agreeing, board, pages = None, 0, [], 0
    for _attempt in range(reads):
        tickets, pages, reason, detail, page = _board_once(
            adapter, query, page_size, max_pages)
        if reason is not None:
            fault = {"reason": reason, "detail": detail, "page": page}
            return Read(tickets=tickets, faults=[fault], pages=pages,
                        board_reads=agreeing, query=query,
                        blocks_link=blocks_link)
        signature = _signature(tickets)
        agreeing = agreeing + 1 if previous is not None and signature == previous \
            else 1
        previous, board = signature, tickets
        if agreeing >= 2:
            break
    if agreeing < 2:
        return Read(tickets=board,
                    faults=[{"reason": BOARD_MOVING,
                             "detail": "%d reads did not agree" % reads,
                             "page": pages}],
                    pages=pages, board_reads=agreeing, query=query,
                    blocks_link=blocks_link)
    on_board = {one["key"] for one in board if "reason" not in one}
    wanted = sorted({dep for one in board
                     for dep in (one.get("dependencies") or ())
                     if dep not in on_board})
    offboard = {}
    for key in wanted:
        offboard[key] = _read_ticket(adapter, key)
    return Read(tickets=board, offboard=offboard, pages=pages,
                board_reads=agreeing, query=query, blocks_link=blocks_link)


def _read_ticket(adapter, key):
    """One blocker that is on no page: its state, or why it cannot be read."""
    try:
        one = adapter.read_ticket(key)
    except ifc.InterfaceRefused as exc:
        return {"read": False, "reason": BLOCKER_UNKNOWN, "code": exc.code,
                "detail": str(exc)}
    except Exception as exc:
        return {"read": False, "reason": BLOCKER_UNKNOWN,
                "detail": "%s: %s" % (type(exc).__name__, exc)}
    if one is None:
        return {"read": False, "reason": BLOCKER_UNKNOWN, "detail": "no ticket"}
    state = getattr(one, "state", None)
    if not isinstance(state, str):
        return {"read": False, "reason": BLOCKER_UNKNOWN,
                "detail": "the ticket carries no state"}
    return {"read": True, "state": state}


# -- the judgement ----------------------------------------------------------
def _blockers(tickets, blocks_link):
    """{key: set(blockers)} for one direction of the link (A24)."""
    deps = {one["key"]: set(one.get("dependencies") or ()) for one in tickets
            if one.get("reason") is None}
    if blocks_link == "is blocked by":
        return deps
    blockers = {key: set() for key in deps}
    for key, linked in deps.items():
        for other in linked:
            if other in blockers:
                blockers[other].add(key)
    return blockers


def _cycles(blockers):
    """Every cycle as a list of keys, deterministic, each named once."""
    found, seen = [], set()
    state = {}
    for start in sorted(blockers):
        if state.get(start):
            continue
        stack = [start]
        state[start] = "open"
        walk = [(start, iter(sorted(blockers[start])))]
        while walk:
            node, children = walk[-1]
            stepped = False
            for child in children:
                if child not in blockers:
                    continue
                if state.get(child) == "open":
                    cycle = stack[stack.index(child):]
                    marker = frozenset(cycle)
                    if marker not in seen:
                        seen.add(marker)
                        found.append(cycle + [child])
                    stepped = True
                    break
                if not state.get(child):
                    state[child] = "open"
                    stack.append(child)
                    walk.append((child, iter(sorted(blockers[child]))))
                    stepped = True
                    break
            if not stepped:
                state[node] = "done"
                walk.pop()
                stack.pop()
    return found


def _dependents(blockers):
    """key -> the keys whose blocker it is."""
    out = {}
    for key, deps in blockers.items():
        for dep in deps:
            out.setdefault(dep, set()).add(key)
    return out


def _downstream(dependents, roots):
    """Every key reachable from `roots` by the blocker edges."""
    out = set()
    stack = list(roots)
    while stack:
        key = stack.pop()
        for child in dependents.get(key, ()):
            if child not in out:
                out.add(child)
                stack.append(child)
    return out


def _completion(key, on_board, offboard, done, ledger_states):
    """None when the blocker is complete, else the reason it is not."""
    if key in on_board:
        state = on_board[key]
    else:
        read = offboard.get(key)
        if read is None or not read.get("read"):
            return BLOCKER_UNKNOWN
        state = read.get("state")
    if state not in done:
        return BLOCKER_NOT_COMPLETE
    known = ledger_states.get(key)
    if known is not None and known != "DONE":
        # the tracker says done; our ledger has not landed it
        return NOT_LANDED
    return None


def judge(read, *, done_states=None, not_workable=None, work_states=None,
          ledger_states=None, blocks_link=None):
    """Judge one finished read. Pure: no store, no network, no clock."""
    done = tuple(DEFAULT_DONE if done_states is None else done_states)
    held = tuple(DEFAULT_NOT_WORKABLE if not_workable is None else not_workable)
    work = None if work_states is None else tuple(work_states)
    ledger_states = dict(ledger_states or {})
    link = blocks_link or read.blocks_link
    if link not in BLOCKS_LINKS:
        raise ifc.InterfaceRefused(INTERFACE, "judge", ifc.ARGUMENT_MISSING,
                                   "blocks_link is one of %s" % list(BLOCKS_LINKS))
    base = {"digest": read.digest, "board_reads": read.board_reads}
    if read.faults:
        fault = dict(read.faults[0])
        return Readiness(BLOCKED, blocked=(dict(fault, key=None),),
                         pages=read.pages, reason=fault["reason"], **base)
    broken = [one for one in read.tickets if one.get("reason") == UNUSABLE_KEY]
    if broken:
        return Readiness(BLOCKED, pages=read.pages, reason=UNUSABLE_KEY,
                         blocked=tuple(dict(one, blocker=None) for one in broken),
                         **base)
    if not read.tickets:
        # an honest empty board: nothing in the selection, nothing to judge
        return Readiness(EMPTY, pages=read.pages, reason=EMPTY_BOARD, **base)
    tickets = [one for one in read.tickets if one.get("reason") is None]
    if not tickets:
        # every ticket on it is unreadable: that is a blocked board, not an
        # empty one
        return Readiness(BLOCKED, pages=read.pages, reason=NO_READY_WORK,
                         blocked=tuple(dict(one, blocker=None)
                                       for one in read.tickets), **base)
    state = {one["key"]: one.get("state") for one in tickets}
    blockers = _blockers(tickets, link)
    dependents = _dependents(blockers)
    members, downstream = {}, set()
    for cycle in _cycles(blockers):
        named = " -> ".join(cycle)
        for key in cycle[:-1]:
            members.setdefault(key, named)
    for key in members:
        downstream |= _downstream(dependents, [key])
    downstream -= set(members)
    # a ticket whose own row could not be read is blocked, and named, even
    # though it cannot take part in the graph
    blocked = [{"key": one["key"], "reason": UNREADABLE, "blocker": None,
                "state": one.get("state")}
               for one in read.tickets if one.get("reason") == UNREADABLE]
    ready = []
    for one in sorted(tickets, key=lambda row: row["key"]):
        key = one["key"]
        if key in members:
            blocked.append({"key": key, "reason": CYCLE, "blocker": None,
                            "detail": members[key], "state": state.get(key),
                            "cycle": members[key]})
            continue
        if key in downstream:
            culprit = sorted(blockers[key] & (set(members) | downstream))
            blocked.append({"key": key, "reason": CYCLE,
                            "blocker": culprit[0] if culprit else None,
                            "detail": "hangs on a cycle",
                            "cycle": culprit[0] if culprit else None,
                            "state": state.get(key)})
            continue
        if work is not None and state.get(key) not in work:
            blocked.append({"key": key, "reason": STATE_NOT_WORKABLE,
                            "blocker": None, "state": state.get(key)})
            continue
        if work is None and (state.get(key) in done or state.get(key) in held):
            blocked.append({"key": key, "reason": STATE_NOT_WORKABLE,
                            "blocker": None, "state": state.get(key)})
            continue
        reason = culprit = None
        for dep in sorted(blockers.get(key, ())):
            reason = _completion(dep, state, read.offboard, done, ledger_states)
            if reason is not None:
                culprit = dep
                break
        if reason is not None:
            blocked.append({"key": key, "reason": reason, "blocker": culprit,
                            "state": state.get(key)})
            continue
        ready.append({"key": key, "state": state.get(key),
                      "dependencies": list(one.get("dependencies") or ())})
    if not ready:
        return Readiness(BLOCKED, blocked=blocked, pages=read.pages,
                         reason=NO_READY_WORK, **base)
    order = sorted(ready, key=lambda one: (-len(dependents.get(one["key"], ())),
                                           one["key"]))
    return Readiness(READY, ready=order, blocked=blocked, pages=read.pages,
                     **base)


# -- the record -------------------------------------------------------------
class ReadinessHandlers(object):
    """The one verb readiness adds to `StateCommands`, and its record.

    The command carries the finished read (`Read.as_dict()`); the handler
    re-derives its digest, refuses a read that is not the one the digest names,
    reads our ledger's ticket states inside its own unit, and writes one
    `decision` event. It does no network work: the read happened outside.
    """

    def __init__(self, *, clock=None):
        self._clock = clock

    def mapping(self):
        return {verb: getattr(self, verb) for verb in HANDLER_VERBS}

    def readiness_scan(self, conn, ledger, request):
        payload = getattr(request, "payload", None) or {}
        project = payload.get("project_id")
        if not isinstance(project, str) or not project.strip():
            raise ifc.InterfaceRefused(
                INTERFACE, "readiness_scan", ifc.REQUEST_INVALID,
                "the payload names the project_id the answer belongs to")
        read = read_from(payload.get("read"))
        named = payload.get("digest")
        if named is not None and named != read.digest:
            # never believe a command about what it read
            raise ifc.InterfaceRefused(
                INTERFACE, "readiness_scan", ifc.REQUEST_INVALID,
                "the read's digest %r is not the digest of its content %r"
                % (named, read.digest))
        keys = sorted({dep for one in read.tickets
                       for dep in (one.get("dependencies") or ())})
        answer = judge(read, done_states=payload.get("done_states"),
                       not_workable=payload.get("not_workable"),
                       work_states=payload.get("work_states"),
                       ledger_states=self._ledger_states(conn, keys))
        event = ifc.Event(
            event_id=readiness_event_id(request, project, read),
            kind="decision", entity_type="readiness", entity_id=project,
            at=_utc(self._clock), actor="governor", actor_role="governor",
            register_revision=request.register_revision,
            payload=answer.as_dict())
        ledger.append(conn, event,
                      ledger.current_revision(conn, "readiness", project))
        body = answer.as_dict()
        body["event_id"] = event.event_id
        return body

    @staticmethod
    def _ledger_states(conn, keys):
        """Our ledger's state for the blockers it knows; absent means unknown."""
        if not keys:
            return {}
        marks = ",".join("?" for _ in keys)
        try:
            rows = conn.execute("SELECT key, state FROM tickets WHERE key IN (%s)"
                                % marks, tuple(keys)).fetchall()
        except Exception:
            return {}
        return {row[0]: row[1] for row in rows}


def readiness_event_id(request, project, read):
    """One id per (request, project, read hash): a replay cannot mint a second."""
    seed = "%s:%s:%s:%s" % (request.sid, request.request_id, project,
                            read.digest)
    return "readiness-" + hashlib.sha256(seed.encode("utf-8")).hexdigest()[:24]


def _utc(clock):
    import datetime
    moment = clock() if callable(clock) else None
    if moment is None:
        moment = datetime.datetime.now(datetime.timezone.utc).timestamp()
    return datetime.datetime.fromtimestamp(
        float(moment), datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S")


# -- the documents ----------------------------------------------------------
READ_KEYS = ("schema", "query", "blocks_link", "tickets", "offboard", "faults",
             "pages", "board_reads", "digest")


def read_from(document):
    """A read document -> Read. A shape nobody defined is a refusal, not empty."""
    if not isinstance(document, dict):
        raise ifc.InterfaceRefused(INTERFACE, "read_from", ifc.SCHEMA_REFUSED,
                                   "the document is an object")
    unknown = sorted(set(document) - set(READ_KEYS))
    if unknown:
        raise ifc.InterfaceRefused(INTERFACE, "read_from", ifc.SCHEMA_REFUSED,
                                   "unknown key: %s" % unknown)
    if "schema" in document and document["schema"] != SCHEMA:
        raise ifc.InterfaceRefused(INTERFACE, "read_from", ifc.SCHEMA_REFUSED,
                                   "schema: the document says %r, this reader "
                                   "reads %r" % (document["schema"], SCHEMA))
    query = document.get("query") or {}
    if not isinstance(query, dict):
        raise ifc.InterfaceRefused(INTERFACE, "read_from", ifc.SCHEMA_REFUSED,
                                   "query is an object")
    link = document.get("blocks_link", BLOCKS_LINKS[0])
    if not isinstance(link, str) or link not in BLOCKS_LINKS:
        raise ifc.InterfaceRefused(INTERFACE, "read_from", ifc.SCHEMA_REFUSED,
                                   "blocks_link is one of %s, not %r"
                                   % (list(BLOCKS_LINKS), link))
    rows = document.get("tickets")
    if not isinstance(rows, list):
        raise ifc.InterfaceRefused(INTERFACE, "read_from", ifc.SCHEMA_REFUSED,
                                   "tickets is a list")
    tickets, seen = [], set()
    for row in rows:
        if not isinstance(row, dict):
            raise ifc.InterfaceRefused(INTERFACE, "read_from", ifc.SCHEMA_REFUSED,
                                       "every ticket is an object")
        extra = sorted(set(row) - {"key", "state", "dependencies", "reason"})
        if extra:
            raise ifc.InterfaceRefused(INTERFACE, "read_from", ifc.SCHEMA_REFUSED,
                                       "unknown ticket key: %s" % extra)
        key = row.get("key")
        if not isinstance(key, str) or not KEY_PATTERN.match(key):
            tickets.append({"key": key if isinstance(key, str) else None,
                            "reason": UNUSABLE_KEY})
            continue
        if key in seen:
            raise ifc.InterfaceRefused(INTERFACE, "read_from", ifc.SCHEMA_REFUSED,
                                       "%s is on the board twice" % key)
        seen.add(key)
        deps = row.get("dependencies", [])
        if not isinstance(deps, list) or any(
                not isinstance(dep, str) or not KEY_PATTERN.match(dep)
                for dep in deps):
            tickets.append({"key": key, "state": row.get("state"),
                            "dependencies": [], "reason": UNREADABLE})
            continue
        if "state" in row and not isinstance(row["state"], (str, type(None))):
            raise ifc.InterfaceRefused(INTERFACE, "read_from", ifc.SCHEMA_REFUSED,
                                       "%s: state is text" % key)
        reason = row.get("reason")
        if reason is not None and reason != UNREADABLE:
            raise ifc.InterfaceRefused(INTERFACE, "read_from", ifc.SCHEMA_REFUSED,
                                       "%s: %r is not a reason" % (key, reason))
        one = {"key": key, "state": row.get("state"),
               "dependencies": sorted(set(deps))}
        if reason is not None:
            one["reason"] = UNREADABLE
        tickets.append(one)
    offboard = document.get("offboard") or {}
    if not isinstance(offboard, dict):
        raise ifc.InterfaceRefused(INTERFACE, "read_from", ifc.SCHEMA_REFUSED,
                                   "offboard is an object of blockers")
    for key, one in offboard.items():
        if not isinstance(key, str) or not KEY_PATTERN.match(key) \
                or not isinstance(one, dict):
            raise ifc.InterfaceRefused(INTERFACE, "read_from", ifc.SCHEMA_REFUSED,
                                       "offboard names a key and its reading")
        if not isinstance(one.get("read"), bool):
            raise ifc.InterfaceRefused(INTERFACE, "read_from", ifc.SCHEMA_REFUSED,
                                       "%s: read is true or false" % key)
    faults = document.get("faults") or []
    if not isinstance(faults, list) or any(
            not isinstance(one, dict) or not isinstance(one.get("reason"), str)
            for one in faults):
        raise ifc.InterfaceRefused(INTERFACE, "read_from", ifc.SCHEMA_REFUSED,
                                   "faults name a reason")
    for name in ("pages", "board_reads"):
        value = document.get(name, 0)
        if isinstance(value, bool) or not isinstance(value, int) or value < 0:
            raise ifc.InterfaceRefused(INTERFACE, "read_from", ifc.SCHEMA_REFUSED,
                                       "%s is a whole number" % name)
    return Read(tickets=tickets, offboard=offboard, faults=faults,
                pages=document.get("pages", 0),
                board_reads=document.get("board_reads", 0), query=query,
                blocks_link=link)


def main(argv=None):
    parser = argparse.ArgumentParser(
        description="Judge one readiness read document (TRK-1).")
    parser.add_argument("--graph", required=True, metavar="PATH")
    args = parser.parse_args(sys.argv[1:] if argv is None else list(argv))
    try:
        document = gate_base.read_json_file(args.graph, name="graph")
        answer = judge(read_from(document))
    except (gate_base.InputRefused, ifc.InterfaceRefused) as exc:
        report = {"ok": False, "code": getattr(exc, "code", None),
                  "detail": str(exc)}
        if getattr(exc, "counts", None):
            report["counts"] = exc.counts
        print(json.dumps(report, indent=2))
        return 2
    except RecursionError:
        print(json.dumps({"ok": False, "code": "schema_refused",
                          "detail": "the document nests too deeply"}))
        return 2
    report = answer.as_dict()
    report["ok"] = answer.ok
    if not answer.ok:
        # the reason is the code a seed names; BLOCKED is exit 3 (ruling 7)
        report["code"] = answer.reason
    print(json.dumps(report, indent=2, sort_keys=True))
    return 0 if answer.ok else 3


if __name__ == "__main__":
    sys.exit(main())
