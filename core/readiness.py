#!/usr/bin/env python3
"""readiness — TRK-1: the board, what may start, and what waits for what.

The adapter offers the **board**; this module judges it, and everything it judges
by comes from the project's validated config (second review, R1-R4):

  * **States are the project's own words.** The ticket's state must be one of the
    config's `workable` words to be ready; anything else — a done or held word, a
    word nobody listed, no state at all — is blocked with its cause and its state
    named (`state_unknown` when the project never named it). A blocker is
    complete only when its state is one of the `done` words **and** our ledger
    has landed it (`not_landed` otherwise).
  * **One link meaning.** `TicketView.dependencies` is always "must be complete
    first"; the adapter normalises and readiness never reverses an edge. Both
    directions of one pair are a cycle.
  * **The selection is part of the read.** Every selected key must come back on
    the board or be read singly; one that cannot be found is blocked
    `selected_key_missing`. The selection is in the read, its digest and the
    event. An empty board is EMPTY only for an epic or milestone selection that
    answered nothing twice.
  * **Nothing is guessed.** One normaliser turns each raw ticket into a
    well-shaped row or an `unreadable` one with a cause; the duplicate check
    comes first, unreadable rows included; a key seen twice with different
    content makes the read unstable; `read_ticket` must answer the key it was
    asked for.

`scan(adapter, config)` is the read and nothing else: it runs outside every
transaction, reads until two reads in a row agree, then reads the off-board
blockers and the selected keys nobody offered. `judge(read)` is pure. The read
carries everything that makes it meaningful — statuses, kind, selection, its two
board reads — and its digest covers them, so a command cannot carry a board other
than the one it names. The handler re-derives that digest from the document
itself, requires a valid read (two agreeing board reads, or a named fault), and
refuses a ledger read that fails rather than calling the ticket unknown.

Stdlib only, Python 3.10.

CLI:
  python core/readiness.py --graph <path>      (a read document; exit 0 READY or
                                                an honest empty board, 3 BLOCKED,
                                                2 a refused input)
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
import project_config  # noqa: E402

INTERFACE = "Readiness"
SCHEMA = "bvh.readiness/v1"

# The controls this module ships; core/control_registry.py scans it.
CONTROLS = ("ctl-trk-1-readiness",)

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
READ_UNSTABLE = "read_unstable"
CYCLE = "cycle"
STATE_NOT_WORKABLE = "state_not_workable"
STATE_UNKNOWN = "state_unknown"
BLOCKER_NOT_COMPLETE = "blocker_not_complete"
NOT_LANDED = "not_landed"
BLOCKER_UNKNOWN = "blocker_unknown"
BLOCKER_NOT_READ = "blocker_not_read"
SELECTED_KEY_MISSING = "selected_key_missing"
UNREADABLE = "unreadable"
UNUSABLE_KEY = "unusable_key"

# R5: a text a refusal or a record may quote.
CONTROL = re.compile(r"[\x00-\x1f\x7f]")

PAGE_SIZE = 50
MAX_PAGES = 200
MAX_PAGE_SIZE = 100
BOARD_READS = 3


def printable(text, limit=32):
    """The text, or None when printing it would be a lie or a hazard."""
    if not isinstance(text, str):
        return None
    if CONTROL.search(text) or any(0xD800 <= ord(char) <= 0xDFFF
                                   for char in text):
        return None
    return text if len(text) <= limit else text[:limit] + "..."


class Read(object):
    """What one scan saw, and everything that makes it mean something."""

    __slots__ = ("kind", "statuses", "selection", "tickets", "offboard",
                 "selected", "faults", "pages", "board_reads", "digest")

    def __init__(self, kind=None, statuses=None, selection=None, tickets=(),
                 offboard=None, selected=None, faults=(), pages=0,
                 board_reads=0):
        self.kind = kind
        self.statuses = None if statuses is None else {
            name: list(values) for name, values in statuses.items()}
        self.selection = dict(selection or {})
        self.tickets = tuple(tickets)
        self.offboard = dict(offboard or {})
        self.selected = dict(selected or {})
        self.faults = tuple(faults)
        self.pages = pages
        self.board_reads = board_reads
        self.digest = digest_of(self)

    def as_dict(self):
        return {"schema": SCHEMA, "kind": self.kind,
                "statuses": (None if self.statuses is None else
                             {name: list(values)
                              for name, values in self.statuses.items()}),
                "selection": dict(self.selection),
                "tickets": [dict(one) for one in self.tickets],
                "offboard": dict(self.offboard),
                "selected": dict(self.selected),
                "faults": [dict(one) for one in self.faults],
                "pages": self.pages, "board_reads": self.board_reads,
                "digest": self.digest}

    def __repr__(self):
        return ("Read(tickets=%d, faults=%d, pages=%d, digest=%r)"
                % (len(self.tickets), len(self.faults), self.pages,
                   self.digest[:12]))


class Readiness(object):
    """One judgement: what may start, what waits, and why."""

    __slots__ = ("status", "ready", "blocked", "pages", "reason", "digest",
                 "board_reads", "selection")

    def __init__(self, status, ready=(), blocked=(), pages=0, reason=None,
                 digest=None, board_reads=0, selection=None):
        self.status = status
        self.ready = tuple(ready)
        self.blocked = tuple(blocked)
        self.pages = pages
        self.reason = reason
        self.digest = digest
        self.board_reads = board_reads
        self.selection = dict(selection or {})

    @property
    def ok(self):
        return self.status in (READY, EMPTY)

    def keys(self):
        return [one["key"] for one in self.ready]

    def as_dict(self):
        return {"schema": SCHEMA, "status": self.status, "reason": self.reason,
                "selection": dict(self.selection),
                "ready": [dict(one) for one in self.ready],
                "blocked": [dict(one) for one in self.blocked],
                "pages": self.pages, "board_reads": self.board_reads,
                "digest": self.digest}

    def __repr__(self):
        return ("Readiness(status=%r, reason=%r, ready=%r, blocked=%d)"
                % (self.status, self.reason, self.keys(), len(self.blocked)))


def digest_of(read):
    """The hash of what was read, and of everything that makes it meaningful."""
    body = {"kind": read.kind,
            "statuses": (None if read.statuses is None else
                         {name: list(values)
                          for name, values in sorted(read.statuses.items())}),
            "selection": read.selection,
            "tickets": sorted((dict(one) for one in read.tickets),
                              key=lambda one: (str(one.get("key")),
                                               str(one.get("reason")))),
            "offboard": {key: read.offboard[key] for key in sorted(read.offboard)},
            "selected": {key: read.selected[key] for key in sorted(read.selected)},
            "faults": [dict(one) for one in read.faults],
            "board_reads": read.board_reads}
    text = json.dumps(body, sort_keys=True, separators=(",", ":"),
                      ensure_ascii=False)
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


# -- one normaliser for every raw ticket (R11) ------------------------------
def normalise(one, kind):
    """A raw ticket -> a well-shaped row, or an `unreadable` row with a cause."""
    if not hasattr(one, "key"):
        return None, ANSWER_NOT_A_PAGE, None
    raw_key = getattr(one, "key", None)
    key = printable(raw_key)
    if not project_config.key_ok(kind, raw_key):
        return {"key": key, "reason": UNUSABLE_KEY,
                "cause": "%s is not a key of a %r tracker"
                         % ("the key" if key is None else repr(key), kind)}, \
            UNUSABLE_KEY, key
    row = {"key": key, "state": None, "dependencies": []}
    state = getattr(one, "state", None)
    row["state"] = printable(state)
    deps = getattr(one, "dependencies", None)
    if not isinstance(deps, (list, tuple)):
        return dict(row, reason=UNREADABLE,
                    cause="its dependencies are not a list"), UNREADABLE, key
    for dep in deps:
        if not project_config.key_ok(kind, dep):
            return dict(row, reason=UNREADABLE,
                        cause="a dependency is not a key"), UNREADABLE, key
    row["dependencies"] = sorted(set(deps))
    return row, None, key


def _page(adapter, query, page, page_size):
    request = dict(query)
    request["page"] = page
    request["page_size"] = page_size
    try:
        answer = adapter.list_ready(request)
    except ifc.InterfaceRefused as exc:
        code = {ifc.ADAPTER_UNKNOWN: "adapter_unknown",
                ifc.ADAPTER_REFUSED: "adapter_refused"}.get(exc.code, READ_FAULT)
        return None, code, str(exc)
    except Exception as exc:                     # a fault of the read is BLOCKED
        return None, READ_FAULT, "%s: %s" % (type(exc).__name__, exc)
    if not isinstance(answer, (list, tuple)):
        return None, ANSWER_NOT_A_PAGE, "the adapter answered with %s" % (
            type(answer).__name__,)
    return list(answer), None, None


def _board_once(adapter, query, page_size, max_pages, kind):
    """One read of the board: rows, pages, or a fault with its page."""
    rows, seen, pages, page = [], {}, 0, 1
    while True:
        answer, reason, detail = _page(adapter, query, page, page_size)
        if reason is not None:
            return rows, pages, reason, detail, page
        if not answer:
            return rows, pages, None, None, None
        fresh = 0
        for one in answer:
            row, shape, key = normalise(one, kind)
            if row is None or row.get("reason") == UNUSABLE_KEY:
                # a key nobody can name stops the scan (review 2, R11)
                return rows, pages, shape or UNUSABLE_KEY, None, page
            # the duplicate check comes first, unreadable rows included (R11)
            if key is not None and key in seen:
                if _same(seen[key], row):
                    continue
                fault = {"reason": READ_UNSTABLE, "page": page,
                         "detail": "%r came back twice with different content"
                                   % (key,)}
                return rows, pages, fault["reason"], fault["detail"], page
            if key is not None:
                seen[key] = row
            rows.append(row)
            fresh += 1
        pages = page
        if not fresh:
            return rows, pages, PAGINATION_UNVERIFIED, "no_new_tickets", page
        if page >= max_pages:
            return rows, pages, PAGINATION_UNVERIFIED, "page_cap", page
        page += 1


def _same(left, right):
    return (left.get("state") == right.get("state")
            and tuple(left.get("dependencies") or ())
            == tuple(right.get("dependencies") or ()))


def _signature(rows):
    return sorted((row.get("key"), row.get("state"),
                   tuple(row.get("dependencies") or ()), row.get("reason"))
                  for row in rows)


def scan(adapter, config, *, page_size=PAGE_SIZE, max_pages=MAX_PAGES,
         reads=BOARD_READS):
    """Read the board for one validated config. No transaction, no store."""
    if not isinstance(config, project_config.Validated):
        raise ifc.InterfaceRefused(
            INTERFACE, "scan", ifc.ARGUMENT_MISSING,
            "scan reads a config project_config.validate returned, not a dict "
            "shaped by hand")
    kind = project_config.kind_of(config)
    statuses = dict(zip(("workable", "done", "held"),
                        project_config.statuses(config)))
    name, value = project_config.selection_of(config)
    selection = {name: value} if name else {}
    query = {"keys": list(value) if name == "keys" else None,
             "epic": value if name == "epic" else None,
             "milestone": value if name == "milestone" else None}
    query = {key: item for key, item in query.items() if item is not None}
    page_size = _bounded(page_size, PAGE_SIZE, "page_size", 1, MAX_PAGE_SIZE)
    max_pages = _bounded(max_pages, MAX_PAGES, "max_pages", 1, 10 ** 6)
    reads = _bounded(reads, BOARD_READS, "reads", 2, 5)
    previous, agreeing, board, pages = None, 0, [], 0
    for _attempt in range(reads):
        rows, pages, reason, detail, page = _board_once(
            adapter, query, page_size, max_pages, kind)
        if reason is not None:
            return Read(kind=kind, statuses=statuses, selection=selection,
                        tickets=rows, pages=pages, board_reads=agreeing,
                        faults=[{"reason": reason, "detail": detail,
                                 "page": page}])
        signature = _signature(rows)
        agreeing = agreeing + 1 if previous is not None and signature == previous \
            else 1
        previous, board = signature, rows
        if agreeing >= 2:
            break
    if agreeing < 2:
        return Read(kind=kind, statuses=statuses, selection=selection,
                    tickets=board, pages=pages, board_reads=agreeing,
                    faults=[{"reason": BOARD_MOVING,
                             "detail": "%d reads did not agree" % reads,
                             "page": pages}])
    on_board = {row["key"] for row in board if row.get("reason") is None}
    wanted = sorted({dep for row in board
                     for dep in (row.get("dependencies") or ())
                     if dep not in on_board})
    offboard = {}
    # R3: how far one scan reads off-board blockers is the project's own number
    wait = project_config.blocker_wait(config)
    for position, key in enumerate(wanted):
        if position >= wait:
            offboard[key] = {"read": False, "reason": BLOCKER_NOT_READ}
            continue
        offboard[key] = _read_ticket(adapter, key, kind)
    selected = {}
    if name == "keys":
        # R4: a selected key the tracker never offered is read, and named when it
        # is not found
        for key in value:
            if key in on_board:
                continue
            selected[key] = _read_ticket(adapter, key, kind)
    return Read(kind=kind, statuses=statuses, selection=selection,
                tickets=board, offboard=offboard, selected=selected,
                pages=pages, board_reads=agreeing)


def _read_ticket(adapter, key, kind):
    """One ticket read singly: its state, or why it cannot be used (R6)."""
    try:
        one = adapter.read_ticket(key)
    except ifc.InterfaceRefused as exc:
        return {"read": False, "reason": BLOCKER_UNKNOWN, "code": exc.code}
    except Exception as exc:
        return {"read": False, "reason": BLOCKER_UNKNOWN,
                "detail": "%s: %s" % (type(exc).__name__, exc)}
    if one is None:
        return {"read": False, "reason": "not_found"}
    if getattr(one, "key", None) != key:
        # an answer that is not the ticket asked for is no answer (R6)
        return {"read": False, "reason": UNREADABLE,
                "detail": "the tracker answered with another key"}
    state = getattr(one, "state", None)
    if not isinstance(state, str):
        return {"read": False, "reason": UNREADABLE,
                "detail": "the ticket carries no state"}
    return {"read": True, "state": printable(state)}


def _bounded(value, default, name, low, high):
    if value is None:
        return default
    if isinstance(value, bool) or not isinstance(value, int) or \
            not low <= value <= high:
        raise ifc.InterfaceRefused(INTERFACE, "scan", ifc.ARGUMENT_MISSING,
                                   "%s is a whole number from %d to %d"
                                   % (name, low, high))
    return value


# -- the judgement ----------------------------------------------------------
def _blockers(rows):
    """{key: set(blocker)}: dependencies are always "must be complete first"."""
    return {row["key"]: set(row.get("dependencies") or ()) for row in rows
            if row.get("reason") is None}


def _cycles(blockers):
    found, seen, state = [], set(), {}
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
    out = {}
    for key, deps in blockers.items():
        for dep in deps:
            out.setdefault(dep, set()).add(key)
    return out


def _downstream(dependents, roots):
    out, stack = set(), list(roots)
    while stack:
        key = stack.pop()
        for child in dependents.get(key, ()):
            if child not in out:
                out.add(child)
                stack.append(child)
    return out


def _completion(key, states, offboard, done, ledger_states):
    """None when the blocker is complete, else the reason it is not."""
    if key in states:
        state = states[key]
    else:
        read = offboard.get(key) or {}
        if not read.get("read"):
            if read.get("reason") == BLOCKER_NOT_READ:
                # the scan's own bound said it would not read this one
                return BLOCKER_NOT_READ
            # a blocker nobody could read leaves its dependent unknown, whatever
            # the cause of that failure was
            return BLOCKER_UNKNOWN
        state = read.get("state")
    if state not in done:
        return BLOCKER_NOT_COMPLETE if state is not None else STATE_UNKNOWN
    if ledger_states.get(key) not in (None, "DONE"):
        return NOT_LANDED
    return None


def judge(read, *, ledger_states=None):
    """Judge one finished read. Pure: no store, no network, no clock.

    `ledger_states` is what our ledger says about the blockers the caller looked
    up; the handler reads it inside its own unit, and a test passes a dict.
    """
    ledger_states = dict(ledger_states or {})
    workable, done, held = (read.statuses["workable"], read.statuses["done"],
                            read.statuses["held"]) if read.statuses else ((), (), ())
    base = {"digest": read.digest, "board_reads": read.board_reads,
            "selection": dict(read.selection)}
    if read.faults:
        fault = dict(read.faults[0])
        return Readiness(BLOCKED, blocked=(dict(fault, key=None),),
                         pages=read.pages, reason=fault["reason"], **base)
    broken = [row for row in read.tickets if row.get("reason") == UNUSABLE_KEY]
    if broken:
        return Readiness(BLOCKED, pages=read.pages, reason=UNUSABLE_KEY,
                         blocked=tuple(dict(row, blocker=None) for row in broken),
                         **base)
    rows = [row for row in read.tickets if row.get("reason") is None]
    states = {row["key"]: row.get("state") for row in rows}
    keys_selection = read.selection.get("keys")
    if not rows and keys_selection is None and read.selection:
        # R4: only an epic or milestone selection can answer an honest empty
        # board, and the read already showed it twice
        return Readiness(EMPTY, pages=read.pages, reason=EMPTY_BOARD, **base)
    blockers = _blockers(rows)
    dependents = _dependents(blockers)
    members, downstream = {}, set()
    for cycle in _cycles(blockers):
        named = " -> ".join(cycle)
        for key in cycle[:-1]:
            members.setdefault(key, named)
    for key in members:
        downstream |= _downstream(dependents, [key])
    downstream -= set(members)
    blocked = [{"key": row["key"], "reason": UNREADABLE, "blocker": None,
                "cause": row.get("cause"), "state": row.get("state")}
               for row in read.tickets if row.get("reason") == UNREADABLE]
    ready = []
    for row in sorted(rows, key=lambda item: item["key"]):
        key = row["key"]
        state = row.get("state")
        if key in members:
            blocked.append({"key": key, "reason": CYCLE, "blocker": None,
                            "cycle": members[key], "state": state})
            continue
        if key in downstream:
            culprit = sorted(blockers[key] & (set(members) | downstream))
            blocked.append({"key": key, "reason": CYCLE,
                            "blocker": culprit[0] if culprit else None,
                            "cycle": members.get(culprit[0]) if culprit else None,
                            "state": state})
            continue
        if state not in workable:
            # R1: only a workable word starts work; another word, or none, is a
            # block whose cause says which
            cause = STATE_NOT_WORKABLE if state in done or state in held                 else STATE_UNKNOWN
            blocked.append({"key": key, "reason": STATE_NOT_WORKABLE,
                            "cause": cause, "blocker": None, "state": state})
            continue
        reason = culprit = None
        for dep in sorted(blockers.get(key, ())):
            reason = _completion(dep, states, read.offboard, done, ledger_states)
            if reason is not None:
                culprit = dep
                break
        if reason is not None:
            blocked.append({"key": key, "reason": reason, "blocker": culprit,
                            "state": state})
            continue
        ready.append({"key": key, "state": state,
                      "dependencies": list(row.get("dependencies") or ())})
    if keys_selection is not None:
        # R4: every selected key is accounted for exactly once — on the board,
        # blocked for a reason, or named as not found
        seen = {one["key"] for one in ready} | {one["key"] for one in blocked}
        for key in keys_selection:
            if key in seen:
                continue
            single = read.selected.get(key) or {}
            if single.get("read"):
                if single.get("state") in workable:
                    ready.append({"key": key, "state": single["state"],
                                  "dependencies": []})
                else:
                    blocked.append({"key": key, "reason": STATE_NOT_WORKABLE,
                                    "cause": STATE_NOT_WORKABLE if single.get(
                                        "state") in done + held else STATE_UNKNOWN,
                                    "blocker": None, "state": single.get("state")})
            else:
                blocked.append({"key": key, "reason": SELECTED_KEY_MISSING,
                                "blocker": None, "state": None})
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

    The command carries the finished read; the handler re-derives the digest from
    the document itself, requires a read that could have been produced (two
    agreeing board reads, or a named fault), reads our ledger's ticket states
    inside its unit — refusing the record when that read fails — and writes one
    `decision` event.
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
        if not read.faults and read.board_reads < 2:
            raise ifc.InterfaceRefused(
                INTERFACE, "readiness_scan", ifc.REQUEST_INVALID,
                "a read carries two agreeing board reads or a named fault")
        keys = sorted({dep for row in read.tickets
                       for dep in (row.get("dependencies") or ())})
        states = self._ledger_states(conn, keys)
        answer = judge(read, ledger_states=states)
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
        """Our ledger's state for the blockers it knows; a failed read refuses."""
        if not keys:
            return {}
        marks = ",".join("?" for _ in keys)
        try:
            rows = conn.execute("SELECT key, state FROM tickets WHERE key IN (%s)"
                                % marks, tuple(keys)).fetchall()
        except Exception as exc:
            raise ifc.InterfaceRefused(
                INTERFACE, "readiness_scan", ifc.SCHEMA_REFUSED,
                "the ledger's tickets cannot be read (%s)"
                % (type(exc).__name__,)) from None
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


# -- the read document ------------------------------------------------------
READ_KEYS = ("schema", "kind", "statuses", "selection", "tickets", "offboard",
             "selected", "faults", "pages", "board_reads", "digest")


def read_from(document):
    """A read document -> Read, with the digest recomputed from its content."""
    if not isinstance(document, dict):
        raise ifc.InterfaceRefused(INTERFACE, "read_from", ifc.SCHEMA_REFUSED,
                                   "the document is an object")
    unknown = sorted(set(document) - set(READ_KEYS))
    if unknown:
        raise ifc.InterfaceRefused(INTERFACE, "read_from", ifc.SCHEMA_REFUSED,
                                   "unknown key: %s" % sorted(
                                       one for one in (printable(item) for item
                                                       in unknown) if one))
    if "schema" in document and document["schema"] != SCHEMA:
        raise ifc.InterfaceRefused(INTERFACE, "read_from", ifc.SCHEMA_REFUSED,
                                   "schema: the document says another version")
    kind = document.get("kind")
    if kind not in project_config.TRACKER_KINDS:
        raise ifc.InterfaceRefused(INTERFACE, "read_from", ifc.SCHEMA_REFUSED,
                                   "kind: is not a provider this reader knows")
    statuses = document.get("statuses")
    if not isinstance(statuses, dict) or sorted(statuses) != sorted(
            ("workable", "done", "held")):
        raise ifc.InterfaceRefused(INTERFACE, "read_from", ifc.SCHEMA_REFUSED,
                                   "statuses: names workable, done and held")
    for name in ("workable", "done", "held"):
        values = statuses[name]
        if not isinstance(values, list) or any(
                not isinstance(item, str) or not item for item in values):
            raise ifc.InterfaceRefused(INTERFACE, "read_from",
                                       ifc.SCHEMA_REFUSED,
                                       "statuses.%s: a list of texts" % name)
    selection = document.get("selection") or {}
    if not isinstance(selection, dict) or len(selection) > 1:
        raise ifc.InterfaceRefused(INTERFACE, "read_from", ifc.SCHEMA_REFUSED,
                                   "selection: one of keys, epic or milestone")
    if selection:
        name, value = next(iter(selection.items()))
        if name not in ("keys", "epic", "milestone"):
            raise ifc.InterfaceRefused(INTERFACE, "read_from",
                                       ifc.SCHEMA_REFUSED,
                                       "selection: one of keys, epic or milestone")
        if name == "keys":
            if not isinstance(value, list) or any(
                    not isinstance(item, str) for item in value):
                raise ifc.InterfaceRefused(INTERFACE, "read_from",
                                           ifc.SCHEMA_REFUSED,
                                           "selection.keys: a list of keys")
        elif not isinstance(value, str):
            raise ifc.InterfaceRefused(INTERFACE, "read_from",
                                       ifc.SCHEMA_REFUSED,
                                       "selection: a text")
    rows = document.get("tickets")
    if not isinstance(rows, list):
        raise ifc.InterfaceRefused(INTERFACE, "read_from", ifc.SCHEMA_REFUSED,
                                   "tickets is a list")
    tickets = []
    for row in rows:
        if not isinstance(row, dict):
            raise ifc.InterfaceRefused(INTERFACE, "read_from", ifc.SCHEMA_REFUSED,
                                       "every ticket is an object")
        extra = sorted(set(row) - {"key", "state", "dependencies", "reason",
                                   "cause"})
        if extra:
            raise ifc.InterfaceRefused(INTERFACE, "read_from", ifc.SCHEMA_REFUSED,
                                       "unknown ticket key")
        if "state" in row and not isinstance(row["state"], (str, type(None))):
            raise ifc.InterfaceRefused(INTERFACE, "read_from", ifc.SCHEMA_REFUSED,
                                       "a ticket's state is text or null")
        deps = row.get("dependencies", [])
        if not isinstance(deps, list) or any(
                not isinstance(dep, str) for dep in deps):
            row = dict(row, dependencies=[], reason=UNREADABLE,
                       cause="its dependencies are not a list")
        tickets.append(dict(row))
    offboard = document.get("offboard") or {}
    selected = document.get("selected") or {}
    for name, value in (("offboard", offboard), ("selected", selected)):
        if not isinstance(value, dict) or any(
                not isinstance(one, dict) or not isinstance(one.get("read"), bool)
                for one in value.values()):
            raise ifc.InterfaceRefused(INTERFACE, "read_from", ifc.SCHEMA_REFUSED,
                                       "%s names a key and its reading" % name)
    faults = document.get("faults") or []
    if not isinstance(faults, list) or any(
            not isinstance(one, dict) or not isinstance(one.get("reason"), str)
            for one in faults):
        raise ifc.InterfaceRefused(INTERFACE, "read_from", ifc.SCHEMA_REFUSED,
                                   "faults name a reason")
    found = document.get("board_reads", 0)
    if isinstance(found, bool) or not isinstance(found, int) or found < 0:
        raise ifc.InterfaceRefused(INTERFACE, "read_from", ifc.SCHEMA_REFUSED,
                                   "board_reads is a whole number")
    pages = document.get("pages", 0)
    if isinstance(pages, bool) or not isinstance(pages, int) or pages < 0:
        raise ifc.InterfaceRefused(INTERFACE, "read_from", ifc.SCHEMA_REFUSED,
                                   "pages is a whole number")
    read = Read(kind=kind, statuses=statuses, selection=selection,
                tickets=tickets, offboard=offboard, selected=selected,
                faults=faults, pages=pages, board_reads=found)
    named = document.get("digest")
    if named is not None and named != read.digest:
        raise ifc.InterfaceRefused(INTERFACE, "read_from", ifc.SCHEMA_REFUSED,
                                   "digest: is not the digest of this read")
    return read


def main(argv=None):
    parser = argparse.ArgumentParser(
        description="Judge one readiness read document (TRK-1).")
    parser.add_argument("--graph", required=True, metavar="PATH")
    args = parser.parse_args(sys.argv[1:] if isinstance(argv, type(None))
                             else list(argv))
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
        report["code"] = answer.reason
    print(json.dumps(report, indent=2, sort_keys=True))
    return 0 if answer.ok else 3


if __name__ == "__main__":
    sys.exit(main())
