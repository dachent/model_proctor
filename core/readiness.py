#!/usr/bin/env python3
"""readiness — TRK-1: the board, judged by the project's own config.

**One door.** `normalise(raw, kind, asked=None)` is the only ticket form there
is, and every ticket comes through it: a ticket on the board, a selected key read
singly, a blocker read off the board. It carries the key, the whole state (up to
`MAX_STATE`), the dependencies, and — when it cannot be used — a reason and a
cause. `judge` takes those rows and nothing else, so a ticket cannot enter by a
second way with fewer checks (third recheck, Q1).

**What the config decides.** `tracker.statuses` names workable, done and held, and
only a workable word starts work; a blocker is complete only in a done word **and**
landed in our ledger (Q1, R1). A selected key is expected on the board, read
singly, or named — a ticket nobody selected is `not_selected`, an unreadable one
is blocked and named, and a failed read keeps its own cause (a timeout is not
"missing").

**The read.** `scan(adapter, config)` reads outside every transaction until two
reads agree, then reads off-board blockers and selected keys that were not
offered. The read carries the statuses, kind, selection, its two board reads and
its digest. `read_from` judges a read document by the same rules scan's end
applies: key shapes, duplicates, known reasons, board reads, and a digest that is
**required** and recomputed (Q1, R7).

**The record.** The handler re-derives the digest from the document, requires two
agreeing board reads or a named fault, reads our ledger inside its unit and
refuses the record when that read fails. What `judge` returns is what it records.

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
CONTROLS = ("ctl-trk-1-readiness",)
HANDLER_VERBS = ("readiness_scan",)

READY = "READY"
BLOCKED = "BLOCKED"
EMPTY = "EMPTY"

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
NOT_SELECTED = "not_selected"
UNREADABLE = "unreadable"
UNUSABLE_KEY = "unusable_key"
#: A row of another project: a query selection can carry other projects' work,
#: and the board this scan judges is one project's (TRK-1).
FOREIGN_KEY = "foreign_key"

KNOWN_REASONS = (UNREADABLE, UNUSABLE_KEY, BLOCKER_UNKNOWN, BLOCKER_NOT_READ,
                 SELECTED_KEY_MISSING, READ_FAULT)
# G1: a row says where it came from, and only a board row or a keys selection
# can ever be ready
SOURCES = ("board", "selected", "offboard")
CONTROL = re.compile(r"[\x00-\x1f\x7f]")
ZERO_WIDTH = re.compile("[\u200b\u200c\u200d\u2060\ufeff]")
# A state is kept whole for comparing; only a text this long is not a state.
MAX_STATE = 255

PAGE_SIZE = 50
MAX_PAGES = 200
MAX_PAGE_SIZE = 100
BOARD_READS = 3


def printable(text, limit=32):
    """A text fit to print. Never the value of a secret; never a control char."""
    if not isinstance(text, str):
        return None
    if CONTROL.search(text) or ZERO_WIDTH.search(text):
        return None
    if any(0xD800 <= ord(char) <= 0xDFFF for char in text):
        return None
    return text if len(text) <= limit else text[:limit] + "..."


def safe(text, limit=32):
    """Every fault detail goes through here: a detail is printed, not stored."""
    if text is None:
        return None
    clean = printable(text, limit)
    if clean is not None:
        return clean
    if not isinstance(text, str):
        return type(text).__name__
    return re.sub(r"[^\x20-\x7e]", "?", text)[:limit]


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
        self.tickets = tuple(dict(row) for row in tickets)
        self.offboard = {key: dict(row) for key, row in (offboard or {}).items()}
        self.selected = {key: dict(row) for key, row in (selected or {}).items()}
        self.faults = tuple(dict(one, detail=safe(one.get("detail")))
                            if "detail" in one else dict(one)
                            for one in faults)
        self.pages = pages
        self.board_reads = board_reads
        self.digest = digest_of(self)

    def as_dict(self):
        return {"schema": SCHEMA, "kind": self.kind,
                "statuses": None if self.statuses is None else
                {name: list(values) for name, values in self.statuses.items()},
                "selection": dict(self.selection),
                "tickets": [dict(row) for row in self.tickets],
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
            "statuses": None if read.statuses is None else
            {name: list(values) for name, values in sorted(read.statuses.items())},
            "selection": read.selection,
            "tickets": sorted((dict(row) for row in read.tickets),
                              key=lambda row: (str(row.get("key")),
                                               str(row.get("reason")))),
            "offboard": {key: read.offboard[key] for key in sorted(read.offboard)},
            "selected": {key: read.selected[key] for key in sorted(read.selected)},
            "faults": [dict(one) for one in read.faults],
            "board_reads": read.board_reads}
    text = json.dumps(body, sort_keys=True, separators=(",", ":"),
                      ensure_ascii=False)
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


# -- the one door -----------------------------------------------------------
def normalise(raw, kind, asked=None, source="board"):
    """The only ticket form. Returns (row, reason) — `reason` is a scan fault.

    A row always carries `key`, `state` and `dependencies`; one that cannot be
    used carries `reason` (UNREADABLE) and `cause` instead. `asked` is the key a
    single read was for: an answer for another key is unreadable (R6).
    """
    if not hasattr(raw, "key"):
        return None, ANSWER_NOT_A_PAGE
    key = getattr(raw, "key", None)
    if asked is not None and key != asked:
        return {"key": asked, "state": None, "dependencies": [],
                "source": source, "reason": UNREADABLE,
                "cause": "the tracker answered with another ticket"}, None
    if not project_config.key_ok(kind, key):
        # a key nobody can name stops a board read; for a single read the asked
        # key is the subject and only the answer is at fault
        if asked is not None:
            return {"key": asked, "state": None, "dependencies": [],
                    "source": source, "reason": UNREADABLE,
                    "cause": "the tracker answered with a key of the wrong "
                             "shape"}, None
        return {"key": printable(key), "state": None, "dependencies": [],
                "source": source, "reason": UNUSABLE_KEY,
                "cause": "the key is not a key of a %r tracker" % (kind,)}, \
            UNUSABLE_KEY
    row = {"key": key, "state": None, "dependencies": [], "source": source}
    state = getattr(raw, "state", None)
    if isinstance(state, str) and (CONTROL.search(state) or
                                   ZERO_WIDTH.search(state) or
                                   any(0xD800 <= ord(char) <= 0xDFFF
                                       for char in state)):
        return dict(row, reason=UNREADABLE,
                    cause="its state carries a character a tracker cannot "
                          "write"), None
    if not isinstance(state, str) or len(state) > MAX_STATE:
        # the state is kept whole for comparing (Q3); one that is not a text, or
        # is longer than a state, makes the ticket unreadable
        return dict(row, reason=UNREADABLE,
                    cause="its state is not a text a tracker writes"), None
    row["state"] = state
    deps = getattr(raw, "dependencies", None)
    if not isinstance(deps, (list, tuple)):
        return dict(row, reason=UNREADABLE,
                    cause="its dependencies are not a list"), None
    for dep in deps:
        if not project_config.key_ok(kind, dep):
            return dict(row, reason=UNREADABLE,
                        cause="a dependency is not a key"), None
    row["dependencies"] = sorted(set(deps))
    return row, None


# -- the read ---------------------------------------------------------------
def _page(adapter, query, page, page_size):
    request = dict(query)
    request["page"] = page
    request["page_size"] = page_size
    try:
        answer = adapter.list_ready(request)
    except ifc.InterfaceRefused as exc:
        code = {ifc.ADAPTER_UNKNOWN: "adapter_unknown",
                ifc.ADAPTER_REFUSED: "adapter_refused"}.get(exc.code, READ_FAULT)
        return None, code, safe(str(exc))
    except Exception as exc:                     # a fault of the read is BLOCKED
        return None, READ_FAULT, safe("%s: %s" % (type(exc).__name__, exc))
    if not isinstance(answer, (list, tuple)):
        return None, ANSWER_NOT_A_PAGE, "the adapter answered with %s" % (
            type(answer).__name__,)
    return list(answer), None, None


def _board_once(adapter, query, page_size, max_pages, kind):
    rows, seen, pages, page = [], {}, 0, 1
    while True:
        answer, reason, detail = _page(adapter, query, page, page_size)
        if reason is not None:
            return rows, pages, reason, detail, page
        if not answer:
            return rows, pages, None, None, None
        fresh = 0
        for raw in answer:
            row, shape = normalise(raw, kind)
            if row is None:
                return rows, pages, shape, None, page
            if row.get("reason") == UNUSABLE_KEY:
                return rows, pages, UNUSABLE_KEY, row.get("cause"), page
            key = row["key"]
            if key in seen:
                if _same(seen[key], row):
                    continue
                return rows, pages, READ_UNSTABLE, \
                    "one ticket came back twice with different content", page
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
            == tuple(right.get("dependencies") or ())
            and left.get("reason") == right.get("reason"))


def _signature(rows):
    return sorted((row.get("key"), row.get("state"),
                   tuple(row.get("dependencies") or ()), row.get("reason"))
                  for row in rows)


def _bounded(value, default, name, low, high):
    if value is None:
        return default
    if isinstance(value, bool) or not isinstance(value, int) or \
            not low <= value <= high:
        raise ifc.InterfaceRefused(INTERFACE, "scan", ifc.ARGUMENT_MISSING,
                                   "%s is a whole number from %d to %d"
                                   % (name, low, high))
    return value


def scan(adapter, config, *, page_size=PAGE_SIZE, max_pages=MAX_PAGES,
         reads=BOARD_READS):
    """Read the board for one validated config. No transaction, no store."""
    if not isinstance(config, project_config.Validated):
        raise ifc.InterfaceRefused(
            INTERFACE, "scan", ifc.ARGUMENT_MISSING,
            "scan reads a config project_config.validate returned")
    kind = project_config.kind_of(config)
    statuses = dict(zip(("workable", "done", "held"),
                        project_config.statuses(config)))
    name, value = project_config.selection_of(config)
    selection = {name: list(value) if name == "keys" else value} if name else {}
    query = {}
    if name == "keys":
        query["keys"] = list(value)
    elif name:
        query[name] = value
    page_size = _bounded(page_size, PAGE_SIZE, "page_size", 1, MAX_PAGE_SIZE)
    max_pages = _bounded(max_pages, MAX_PAGES, "max_pages", 1, 10 ** 6)
    reads = _bounded(reads, BOARD_READS, "reads", 2, 5)
    previous, agreeing, board, pages = None, 0, [], 0
    for _attempt in range(reads):
        rows, pages, reason, detail, page = _board_once(
            adapter, query, page_size, max_pages, kind)
        rows = _one_project(rows, kind, config)
        if reason is not None:
            return Read(kind=kind, statuses=statuses, selection=selection,
                        tickets=rows, pages=pages, board_reads=agreeing,
                        faults=[{"reason": reason, "detail": safe(detail),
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
                             "detail": "the board did not settle", "page": None}])
    on_board = {row["key"] for row in board if row.get("reason") is None}
    wanted = sorted({dep for row in board if row.get("reason") is None
                     for dep in (row.get("dependencies") or ())
                     if dep not in on_board})
    offboard = {}
    wait = project_config.blocker_wait(config)
    for position, key in enumerate(wanted):
        if position >= wait:
            offboard[key] = {"key": key, "state": None, "dependencies": [],
                             "source": "offboard", "reason": BLOCKER_NOT_READ,
                             "cause": "the scan's bound was reached"}
            continue
        offboard[key] = _read_one(adapter, key, kind, missing=BLOCKER_UNKNOWN,
                                  source="offboard")
    selected = {}
    if name == "keys":
        for key in value:
            if key in on_board:
                continue
            selected[key] = _read_one(adapter, key, kind,
                                      missing=SELECTED_KEY_MISSING,
                                      source="selected")
    return Read(kind=kind, statuses=statuses, selection=selection,
                tickets=board, offboard=offboard, selected=selected,
                pages=pages, board_reads=agreeing)


def _one_project(rows, kind, config):
    """A board row whose key is not this project's is named, never judged.

    A `keys` selection is checked at the config (`project_config._selection`);
    a query selection is not, so the board it answers is filtered here: another
    project's ticket is a fault of the read, not work of this project.
    """
    project = (config.get("tracker") or {}).get("project")
    if kind not in project_config.PREFIXED_KINDS or not isinstance(project, str)             or not project.strip():
        return rows
    head = project.strip() + "-"
    out = []
    for row in rows:
        key = row.get("key")
        if isinstance(key, str) and key and not key.startswith(head):
            out.append({"key": key, "state": row.get("state"),
                        "dependencies": [], "source": row.get("source"),
                        "reason": FOREIGN_KEY,
                        "cause": "%s is not %s's key"
                                 % (key, project.strip())})
            continue
        out.append(row)
    return out


def _read_one(adapter, key, kind, missing, source="offboard"):
    """One ticket read singly, through the same door, with its own cause."""
    try:
        raw = adapter.read_ticket(key)
    except ifc.InterfaceRefused as exc:
        return {"key": key, "state": None, "dependencies": [],
                "source": source, "reason": READ_FAULT, "cause": safe(str(exc))}
    except Exception as exc:
        # a timeout is a timeout, not a missing ticket
        return {"key": key, "state": None, "dependencies": [],
                "source": source, "reason": READ_FAULT,
                "cause": safe("%s: %s" % (type(exc).__name__, exc))}
    if raw is None:
        return {"key": key, "state": None, "dependencies": [],
                "source": source, "reason": missing,
                "cause": "the tracker has no such ticket"}
    row, shape = normalise(raw, kind, asked=key, source=source)
    if row is None or row.get("reason") is not None:
        return dict(row or {"key": key, "state": None, "dependencies": [],
                            "source": source},
                    reason=UNREADABLE,
                    cause=(row or {}).get("cause") or "the answer is not a "
                                                      "ticket")
    return row


# -- the judgement ----------------------------------------------------------
def _rows_by_key(read):
    """Every ticket the read names: board, singly read, off-board."""
    out = {}
    for row in read.tickets:
        out.setdefault(row["key"], row)
    for source in (read.selected, read.offboard):
        for key, row in source.items():
            out.setdefault(key, row)
    return out


def _blockers(rows, done):
    """{key: {blocker}}: a finished ticket's own links are no edges (G2)."""
    return {key: set(row.get("dependencies") or ()) for key, row in rows.items()
            if row.get("reason") is None and row.get("state") not in done}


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


def _completion(key, rows, done, ledger_states):
    """None when the blocker is complete, else the reason it is not."""
    row = rows.get(key)
    if row is None or row.get("reason") is not None:
        if row is not None and row.get("reason") == BLOCKER_NOT_READ:
            return BLOCKER_NOT_READ
        return BLOCKER_UNKNOWN
    state = row.get("state")
    if state not in done:
        return BLOCKER_NOT_COMPLETE
    if ledger_states.get(key) not in (None, "DONE"):
        return NOT_LANDED
    return None


def judge(read, *, ledger_states=None):
    """Judge one read. Pure: no store, no network, no clock."""
    ledger_states = dict(ledger_states or {})
    workable, done, held = (tuple(read.statuses["workable"]),
                            tuple(read.statuses["done"]),
                            tuple(read.statuses["held"])) if read.statuses \
        else ((), (), ())
    base = {"digest": read.digest, "board_reads": read.board_reads,
            "selection": dict(read.selection)}
    if read.faults:
        fault = dict(read.faults[0])
        fault["detail"] = safe(fault.get("detail"))
        return Readiness(BLOCKED, blocked=(dict(fault, key=None),),
                         pages=read.pages, reason=fault["reason"], **base)
    if not read.tickets and not read.selected:
        # Q2: EMPTY is the tracker answering nothing at all, twice — and a scan
        # records two agreeing reads. An unreadable ticket is never "nothing".
        if "keys" in read.selection:
            return Readiness(BLOCKED, pages=read.pages, reason=NO_READY_WORK,
                             blocked=tuple({"key": key,
                                            "reason": SELECTED_KEY_MISSING,
                                            "blocker": None, "state": None}
                                           for key in read.selection["keys"]),
                             **base)
        return Readiness(EMPTY, pages=read.pages, reason=EMPTY_BOARD, **base)
    rows = _rows_by_key(read)
    keys_selection = read.selection.get("keys")
    selected = set(keys_selection) if keys_selection is not None else None
    blockers = _blockers(rows, done)
    dependents = _dependents(blockers)
    members, downstream = {}, {}
    for cycle in _cycles(blockers):
        named = " -> ".join(cycle)
        for key in cycle[:-1]:
            members.setdefault(key, named)
    for key, named in members.items():
        stack = [key]
        seen = set()
        while stack:
            current = stack.pop()
            for child in dependents.get(current, ()):
                if child in seen or child in members:
                    continue
                seen.add(child)
                downstream[child] = named
                stack.append(child)
    blocked, ready = [], []
    for key in sorted(rows):
        row = rows[key]
        if row.get("reason"):
            # a ticket that could not be read is blocked with its own cause: an
            # unreadable row, an unusable key, a bound, a timeout, a missing key
            reason = row["reason"] if row["reason"] in (
                BLOCKER_NOT_READ, SELECTED_KEY_MISSING, READ_FAULT,
                FOREIGN_KEY) else UNREADABLE
            blocked.append({"key": key, "reason": reason,
                            "cause": safe(row.get("cause")), "blocker": None,
                            "state": row.get("state")})
            continue
        if key in members:
            blocked.append({"key": key, "reason": CYCLE, "blocker": None,
                            "cycle": members[key], "state": row.get("state")})
            continue
        if key in downstream:
            blocked.append({"key": key, "reason": CYCLE, "blocker": None,
                            "cycle": downstream[key], "state": row.get("state")})
            continue
        source = row.get("source")
        if source == "offboard" or (selected is not None and
                                    key not in selected):
            # a ticket read only because it blocks somebody is never offered
            blocked.append({"key": key, "reason": NOT_SELECTED, "blocker": None,
                            "state": row.get("state")})
            continue
        state = row.get("state")
        if state not in workable:
            cause = STATE_NOT_WORKABLE if state in done or state in held \
                else STATE_UNKNOWN
            blocked.append({"key": key, "reason": STATE_NOT_WORKABLE,
                            "cause": cause, "blocker": None, "state": state})
            continue
        reason = culprit = None
        for dep in sorted(blockers.get(key, ())):
            reason = _completion(dep, rows, done, ledger_states)
            if reason is not None:
                culprit = dep
                break
        if reason is not None:
            blocked.append({"key": key, "reason": reason, "blocker": culprit,
                            "state": state})
            continue
        ready.append({"key": key, "state": state,
                      "dependencies": list(row.get("dependencies") or ())})
    if selected is not None:
        seen = {one["key"] for one in ready} | {one["key"] for one in blocked}
        for key in keys_selection:
            if key in seen:
                continue
            row = rows.get(key) or {}
            blocked.append({"key": key,
                            "reason": row.get("reason") or SELECTED_KEY_MISSING,
                            "cause": row.get("cause"), "blocker": None,
                            "state": row.get("state")})
    if not ready:
        return Readiness(BLOCKED, blocked=blocked, pages=read.pages,
                         reason=NO_READY_WORK, **base)
    order = sorted(ready, key=lambda one: (-len(dependents.get(one["key"], ())),
                                           one["key"]))
    return Readiness(READY, ready=order, blocked=blocked, pages=read.pages,
                     **base)


# -- the record -------------------------------------------------------------
class ReadinessHandlers(object):
    """The one verb readiness adds to `StateCommands`, and its record."""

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


# -- the read document: the same checks as scan's end ----------------------
READ_KEYS = ("schema", "kind", "statuses", "selection", "tickets", "offboard",
             "selected", "faults", "pages", "board_reads", "digest")


def _refuse_read(detail):
    raise ifc.InterfaceRefused(INTERFACE, "read_from", ifc.SCHEMA_REFUSED, detail)


def _read_row(row, kind, where):
    """A document's ticket row, by the same rules `normalise` applies."""
    if not isinstance(row, dict):
        _refuse_read("%s: every ticket is an object" % where)
    extra = sorted(set(row) - {"key", "state", "dependencies", "reason",
                               "cause", "source"})
    if extra:
        _refuse_read("%s: unknown key at tickets" % where)
    if row.get("source") not in SOURCES:
        # G1: a row says where it came from; the digest covers it
        _refuse_read("%s: the row does not say where it came from" % where)
    key = row.get("key")
    if not project_config.key_ok(kind, key):
        if row.get("reason") == UNUSABLE_KEY:
            return {"key": printable(key), "state": None, "dependencies": [],
                    "source": row.get("source"), "reason": UNUSABLE_KEY,
                    "cause": "the key is not a key of a %r tracker" % (kind,)}
        _refuse_read("%s: a key of the wrong shape" % where)
    deps = row.get("dependencies", [])
    if not isinstance(deps, list) or any(not project_config.key_ok(kind, dep)
                                         for dep in deps):
        return {"key": key, "state": row.get("state") if isinstance(
            row.get("state"), str) else None, "dependencies": [],
            "source": row.get("source"), "reason": UNREADABLE,
            "cause": "a link list nobody can read"}
    state = row.get("state")
    if state is not None and (not isinstance(state, str) or
                              len(state) > MAX_STATE or CONTROL.search(state)
                              or ZERO_WIDTH.search(state) or
                              any(0xD800 <= ord(char) <= 0xDFFF
                                  for char in state)):
        return {"key": key, "state": None, "dependencies": sorted(set(deps)),
                "source": row.get("source"), "reason": UNREADABLE,
                "cause": "its state is not a text"}
    reason = row.get("reason")
    if reason is not None and reason not in KNOWN_REASONS:
        _refuse_read("%s: a reason nobody defined" % where)
    out = {"key": key, "state": state, "dependencies": sorted(set(deps)),
           "source": row.get("source")}
    if reason is not None:
        out["reason"] = reason
        out["cause"] = row.get("cause")
    return out


def read_from(document):
    """A read document -> Read, by the checks scan's end applies."""
    if not isinstance(document, dict):
        _refuse_read("the document is an object")
    unknown = sorted(set(document) - set(READ_KEYS))
    if unknown:
        _refuse_read("unknown key at the document")
    if document.get("schema") != SCHEMA:
        _refuse_read("schema: not this reader's")
    kind = document.get("kind")
    if kind not in project_config.TRACKER_KINDS:
        _refuse_read("kind: not a provider this reader knows")
    statuses = document.get("statuses")
    if not isinstance(statuses, dict) or sorted(statuses) != sorted(
            ("workable", "done", "held")):
        _refuse_read("statuses: names workable, done and held")
    for name in ("workable", "done", "held"):
        values = statuses[name]
        if not isinstance(values, list) or any(
                not isinstance(item, str) or not item for item in values):
            _refuse_read("statuses.%s: a list of texts" % name)
    selection = document.get("selection") or {}
    if not isinstance(selection, dict) or len(selection) > 1:
        _refuse_read("selection: one of keys, epic or milestone")
    if selection:
        name, value = next(iter(selection.items()))
        if name not in ("keys", "epic", "milestone"):
            _refuse_read("selection: one of keys, epic or milestone")
        if name == "keys":
            if not isinstance(value, list) or any(
                    not isinstance(item, str) for item in value):
                _refuse_read("selection.keys: a list of keys")
        elif not isinstance(value, str) or not value:
            _refuse_read("selection: a text")
    rows = document.get("tickets")
    if not isinstance(rows, list):
        _refuse_read("tickets is a list")
    tickets, seen = [], {}
    for position, row in enumerate(rows):
        out = _read_row(row, kind, "tickets[%d]" % position)
        if out.get("reason") == UNUSABLE_KEY:
            tickets.append(out)
            continue
        if out["key"] in seen:
            if _same(seen[out["key"]], out):
                continue
            _refuse_read("tickets[%d]: one ticket twice with different "
                         "content" % position)
        seen[out["key"]] = out
        tickets.append(out)
    offboard = document.get("offboard") or {}
    selected = document.get("selected") or {}
    for name, value in (("offboard", offboard), ("selected", selected)):
        if not isinstance(value, dict):
            _refuse_read("%s is an object of tickets" % name)
        for position, (key, row) in enumerate(sorted(value.items())):
            if not isinstance(row, dict):
                _refuse_read("%s[%d]: a ticket is an object" % (name, position))
            checked = _read_row(dict(row, key=key), kind,
                                "%s[%d]" % (name, position))
            if checked.get("source") != name:
                _refuse_read("%s[%d]: says it came from somewhere else"
                             % (name, position))
            value[key] = checked
    faults = document.get("faults") or []
    if not isinstance(faults, list) or any(
            not isinstance(one, dict) or not isinstance(one.get("reason"), str)
            for one in faults):
        _refuse_read("faults name a reason")
    found = document.get("board_reads")
    if isinstance(found, bool) or not isinstance(found, int) or found < 0:
        _refuse_read("board_reads is a whole number")
    pages = document.get("pages")
    if isinstance(pages, bool) or not isinstance(pages, int) or pages < 0:
        _refuse_read("pages is a whole number")
    if not faults and found < 2:
        _refuse_read("board_reads: a read carries two agreeing board reads or "
                     "a named fault")
    read = Read(kind=kind, statuses=statuses, selection=selection,
                tickets=tickets, offboard=offboard, selected=selected,
                faults=[dict(one) for one in faults], pages=pages,
                board_reads=found)
    named = document.get("digest")
    if not isinstance(named, str) or named != read.digest:
        # R7/Q1: the digest is required and recomputed, never taken on trust
        _refuse_read("digest: missing or not the digest of this read")
    return read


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
                  "detail": safe(str(exc))}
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
