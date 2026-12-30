#!/usr/bin/env python3
"""closure_drift — P09: Done-category drift, reported in one tick (CLO-4, LED-1).

The board is rendered from `control.db` (LED-1), and the tracker is the other
side of the same fact. This module reads both, once, and reports three shapes in
the same tick that read them (5 #30, CLO-4):

  * **`done_not_recorded`** — the ticket sits in a status of the project's done
    category and the ledger holds no DONE for it: a Done the harness did not
    record. A ticket the ledger never heard of is this shape too, never "fine".
  * **`done_outside_harness`** — the ledger holds DONE at the harness's own word
    (`state_schema.TICKET_STATES`'s terminal, the word the transition wrapper
    writes), and the tracker shows another word of the done category: the move
    from one done word to another was made outside the harness.
  * **`closed_not_on_tracker`** — the ledger holds DONE and the tracker is out of
    the done category: the ticket was reopened (or the ledger advanced without
    the tracker) and the tick must not call that fine.
  * **`closed_route`** — a route asked for a ticket that is closed on either
    side fails and is reported: work does not start on a closed ticket (CLO-3).
    A ticket the ledger already holds at DONE is closed on the ledger's own word,
    so a requested route is flagged even when the tracker cannot be read (r31).
  * **`route_unjudged`** — a route asked for a ticket whose tracker word is in
    none of the project's lists cannot be judged: it is named (`unclassified`)
    and flagged, so the tick is not ok (r33).
  * **`route_refused`** — a route is runnable only in the closed set (r35): the
    tracker category `workable` **and** a ledger state with an action. A held
    ticket, a ledger with no row, and a state with no action are flagged, so a
    route asked for them is never read as ok. A **plan-stage** state is the one
    exception, below: its missing action is the plan gate's own condition.
  * **`route_pending`** — a route asked for a ticket the ledger holds at a
    **plan-stage** state (`PLAN_DRAFT`, `PLAN_PUBLISHED`), or holds no row for at
    all, is named and **not** flagged. Such a state has no action by design: the
    plan gate's own refusals (`plan_publish_refused`, the council gate, the
    planner's pages) say what is missing and what to do, per ticket, and a ticket
    the ledger never saw is the `no_ledger` row's own fact in the same report.
    Flagging here paged the owner every time a lane's target could not start
    while its plan was being drafted or while the ledger had no row — a second
    page for a condition this module had already named, the same sentence every
    tick (S3-O44). The route itself is still refused: `route()` raises
    (`route_pending`, or `ticket_unknown` for a ticket with no row).

**The done category is the project's, never this module's.** The words come from
CFG-1's `tracker.statuses` through `core/project_config.py` (S-PLN-B): `load` is
the one reader and `statuses` the one accessor. A config that is not given, that
cannot be read, or whose module is not in this tree is refused — there is no
built-in list to fall back on, because a built-in list is a second project.

**What one tick means.** Each ticket is read from the tracker once, in this
call, and judged against the ledger as it stands in the same call: a drift
reported on a later tick (or never) is the failure this module exists against. A
ticket that cannot be read is named (`unreadable`), is neither fine nor drift,
and the report is **not ok** for it (r31): a board this read could not see is not
a board without drift. A status in none of the project's three lists is named
(`unclassified`) for the same reason; neither stops the other tickets. Reads
count found, read and failed (CTL-2).

Stdlib only, Python 3.10.

CLI:
  python packages/arguspilot/closure_drift.py --db control.db --config project.json \
      [--ticket KEY ...] [--route KEY ...]
  python packages/arguspilot/closure_drift.py --scene scene.json   # the check
"""
import argparse
import json
import os
import sys
from typing import NamedTuple, Optional

_HERE = os.path.dirname(os.path.abspath(__file__))
_REPO = os.path.dirname(os.path.dirname(_HERE))
_CORE = os.path.join(_REPO, "core")
for _path in (_CORE, _HERE):
    if _path not in sys.path:
        sys.path.insert(0, _path)

import interfaces as ifc  # noqa: E402
import ledger as ledger_module  # noqa: E402
import state_commands  # noqa: E402
import state_schema as schema  # noqa: E402

INTERFACE = "ClosureDrift"
#: The controls this module ships (CTL-1); core/control_registry.py scans it.
CONTROLS = ("ctl-s6-done-not-recorded", "ctl-s6-done-outside",
            "ctl-s6-closed-route")

CONFIG_NOT_GIVEN = "config_not_given"
CONFIG_UNREADABLE = "config_unreadable"
LEDGER_UNREADABLE = "ledger_unreadable"
TICKETS_INVALID = "tickets_invalid"
TICKET_UNKNOWN = "ticket_unknown"
STATUS_UNCLASSIFIED = "status_unclassified"
TRACKER_UNREADABLE = "tracker_unreadable"
TRACKER_NOT_CONFIGURED = "tracker_not_configured"
CLOSED_TICKET = "closed_ticket"
ROUTE_REFUSED = "route_refused"
ROUTE_PENDING = "route_pending"

CODES = (CONFIG_NOT_GIVEN, CONFIG_UNREADABLE, LEDGER_UNREADABLE, TICKETS_INVALID,
         TICKET_UNKNOWN, STATUS_UNCLASSIFIED, TRACKER_UNREADABLE,
         TRACKER_NOT_CONFIGURED, CLOSED_TICKET, ROUTE_REFUSED, ROUTE_PENDING)
#: The frozen codes travel unchanged beside this module's own.
REFUSALS = set(ifc.CODES) | set(CODES)

#: The shapes that are drift, the directions of a closed ticket, and the two
#: ways an asked route is not runnable (r33, r35).
FLAGS = ("done_not_recorded", "done_outside_harness", "closed_not_on_tracker",
         "closed_route", "route_unjudged", "route_refused")
#: Rows that are neither fine nor drift: the ticket is named and left alone.
NAMED = ("unreadable", "unclassified", "no_ledger", ROUTE_PENDING)
#: The ledger's plan-stage states: no action is taken from them because the plan
#: gate owns the next step, so a route asked there is `route_pending`, never a
#: flag (S3-O44). `PLAN_VERIFIED` is not one: its action is `code`.
PLAN_STAGE = ("PLAN_DRAFT", "PLAN_PUBLISHED")

#: The word the harness writes: the ledger's own terminal ticket state (LED-1).
#: A tracker at another done word than this one moved without the harness.
HARNESS_WORD = schema.TICKET_STATES[-1]
CATEGORIES = ("workable", "done", "held")


class DriftRefused(RuntimeError):
    """A named refusal: a code a caller switches on, the call, the detail."""

    def __init__(self, call, code, detail=None):
        if code not in REFUSALS:
            raise ValueError("%r is not a documented refusal code of %s"
                             % (code, INTERFACE))
        self.call = str(call)
        self.code = code
        self.detail = detail
        super().__init__("%s.%s refused: %s%s"
                         % (INTERFACE, self.call, code,
                            (": " + detail) if detail else ""))


class Words(NamedTuple):
    """The project's three status lists, as CFG-1 states them (R1)."""

    workable: tuple
    done: tuple
    held: tuple
    path: Optional[str] = None

    def category(self, word):
        """The category a tracker word belongs to, or None (a closed list)."""
        if not isinstance(word, str):
            return None
        for name in CATEGORIES:
            if word in getattr(self, name):
                return name
        return None


class Report(NamedTuple):
    """One tick's read: what it found, what it named, and what it left alone."""

    rows: tuple
    flags: tuple
    named: tuple
    fine: tuple
    counts: dict
    words: Words

    @property
    def ok(self):
        """No drift and nothing unread: a ticket this read could not see is not
        an ok board (r31)."""
        return not self.flags and not self.unreadable

    @property
    def unreadable(self):
        """A ticket the tracker did not answer for: named, and never ok."""
        return any(one["kind"] == "unreadable" for one in self.rows)

    def as_dict(self):
        return {"ok": self.ok, "flags": list(self.flags),
                "rows": [dict(one) for one in self.rows],
                "counts": dict(self.counts),
                "done": list(self.words.done),
                "config": self.words.path}


# ---------------------------------------------------------------------------
# The done category: S-PLN-B's project config, and nothing else.
# ---------------------------------------------------------------------------
def _project_config():
    """CFG-1's one validator, imported where it lives.

    S-PLN-B owns `core/project_config.py`. Until it is in the base the import
    fails, and that is a refusal: a done list invented here would be a second
    project (the merge turn brings the module; the report names this).
    """
    try:
        import project_config
    except ImportError as exc:
        raise DriftRefused(
            "done_words", CONFIG_UNREADABLE,
            "core/project_config.py is not in this tree (%s): the done list is "
            "read from CFG-1 and never from a built-in"
            % type(exc).__name__) from None
    return project_config


def done_words(path=None, read=None):
    """(workable, done, held) from the project config, or a refusal.

    `read(path)` answers the same triple; the default reader is S-PLN-B's
    `project_config.load` and `project_config.statuses`. Missing, empty and
    wrongly shaped lists are refused by the module that owns the config; this
    reader refuses only what the config leaves unreadable, and it never
    substitutes a list of its own.
    """
    if path is None or (isinstance(path, str) and not path.strip()):
        raise DriftRefused("done_words", CONFIG_NOT_GIVEN,
                           "the project config is where the done category comes "
                           "from (CFG-1); no path was given")
    if not isinstance(path, str):
        raise DriftRefused("done_words", CONFIG_NOT_GIVEN,
                           "the config path is a string, not %s"
                           % type(path).__name__)
    if read is None:
        module = _project_config()

        def read(config_path):
            return module.statuses(module.load(config_path))

    try:
        answer = read(path)
    except DriftRefused:
        raise
    except ifc.InterfaceRefused as exc:
        raise DriftRefused(
            "done_words", CONFIG_UNREADABLE,
            "the config refused at %s: %s" % (exc.call, exc.code)) from None
    except Exception as exc:                                    # noqa: BLE001
        raise DriftRefused(
            "done_words", CONFIG_UNREADABLE,
            "the config cannot be read: %s: %s" % (type(exc).__name__, exc)
        ) from None
    return _words_of(answer, path)


def _words_of(answer, path):
    """One validated `Words` from whatever the config answered with."""
    try:
        lists = tuple(answer)
    except TypeError:
        lists = ()
    if len(lists) != len(CATEGORIES):
        raise DriftRefused(
            "done_words", CONFIG_UNREADABLE,
            "the config answers workable, done and held; it answered %r"
            % (type(answer).__name__,))
    frozen = []
    for name, values in zip(CATEGORIES, lists):
        if isinstance(values, (str, bytes)) or not isinstance(values, (tuple, list)):
            raise DriftRefused("done_words", CONFIG_UNREADABLE,
                               "the config's %s list is not a list" % name)
        words = tuple(values)
        if any(not isinstance(one, str) or not one for one in words):
            raise DriftRefused("done_words", CONFIG_UNREADABLE,
                               "the config's %s list carries an empty or "
                               "non-text status" % name)
        frozen.append(words)
    if not frozen[1]:
        raise DriftRefused(
            "done_words", CONFIG_UNREADABLE,
            "the config names no done status: an empty done list makes every "
            "Done invisible and this check blind (CFG-1 R1)")
    return Words(frozen[0], frozen[1], frozen[2], path)


def _words(value):
    if isinstance(value, Words):
        return value
    raise DriftRefused("check", CONFIG_NOT_GIVEN,
                       "the done category is a `Words` made by `done_words`")


# ---------------------------------------------------------------------------
# One tick: the tracker and the ledger, read together.
# ---------------------------------------------------------------------------
def _text(call, name, value, required=False):
    if value is None:
        if required:
            raise DriftRefused(call, ifc.ARGUMENT_MISSING, "%s is required"
                               % name)
        return None
    if not isinstance(value, str):
        raise DriftRefused(call, TICKETS_INVALID,
                           "%s is a string, not %s" % (name, type(value).__name__))
    if required and not value.strip():
        raise DriftRefused(call, ifc.ARGUMENT_MISSING, "no %s given" % name)
    return value


def _keys(value, call="check"):
    """The tickets of one tick: one key, a list of them, or the ledger's own.

    A key is normalised by stripping its ends (r33): `"PROJ-7 "` names the
    ticket `PROJ-7`. A key that is blank once stripped is refused -- it names
    nothing, so a tick cannot be read for it.
    """
    if value is None:
        return None
    if isinstance(value, str):
        return [_key(call, value)]
    if isinstance(value, (list, tuple)):
        return [_key(call, one) for one in value]
    raise DriftRefused(call, TICKETS_INVALID,
                       "tickets is a key or a list of keys, not %s"
                       % type(value).__name__)


def _key(call, value):
    """One normalised ticket key, or `tickets_invalid`."""
    if not isinstance(value, str):
        raise DriftRefused(call, TICKETS_INVALID,
                           "a ticket key is a string, not %s"
                           % type(value).__name__)
    key = value.strip()
    if not key:
        raise DriftRefused(call, TICKETS_INVALID,
                           "%r names no ticket" % (value,))
    return key


def _ledger_keys(conn):
    try:
        rows = conn.execute("SELECT key FROM tickets ORDER BY key").fetchall()
    except Exception as exc:                                    # noqa: BLE001
        raise DriftRefused("check", LEDGER_UNREADABLE,
                           "%s: %s" % (type(exc).__name__, exc)) from None
    return [row[0] for row in rows]


def held_keys(conn, targets=()):
    """The tickets the governor holds: its targets' keys **and** the ledger's.

    A ticket the governor's own config names is one it holds, whether or not the
    ledger has written a row for it yet; and the ledger's rows are read too, so a
    ticket the tracker dropped is still named (`unreadable`, CTL-2) rather than
    falling out of the report with the row that mentioned it.
    """
    keys = []
    for document in targets or ():
        ticket = (document.get("tracker_ticket")
                  if isinstance(document, dict) else None)
        if isinstance(ticket, str) and ticket.strip() and ticket not in keys:
            keys.append(ticket)
    for key in _ledger_keys(conn):
        if key not in keys:
            keys.append(key)
    return keys


def _state(conn, ticket):
    """The ledger's state for one ticket, or None; an unreadable store refuses."""
    try:
        return ledger_module.Ledger(conn=conn).current_state(
            conn, "ticket", ticket)
    except ifc.InterfaceRefused:
        raise
    except Exception as exc:                                    # noqa: BLE001
        raise DriftRefused("check", LEDGER_UNREADABLE,
                           "%s: %s" % (type(exc).__name__, exc)) from None


def _read(adapter, ticket):
    """(word, None) or (None, why): one tracker read, never a traceback."""
    if adapter is None or not hasattr(adapter, "read_ticket"):
        return None, "no tracker adapter: the other side of the tick is missing"
    try:
        view = adapter.read_ticket(ticket)
    except ifc.InterfaceRefused as exc:
        return None, "%s: %s" % (exc.code, exc.detail or "")
    except Exception as exc:                                    # noqa: BLE001
        return None, "%s: %s" % (type(exc).__name__, exc)
    word = getattr(view, "state", None)
    if not isinstance(word, str) or not word.strip():
        return None, "the ticket came back with no readable status"
    return word, None


def _judge(ticket, word, state, words, done_word=None):
    """One row for one ticket, or None when the two sides agree."""
    base = {"ticket": ticket, "tracker": word, "ledger": state,
            "word": word}
    category = words.category(word)
    if category is None:
        return dict(base, kind="unclassified",
                    detail="the tracker's status %r is in none of the "
                           "project's three lists (CFG-1 R1)" % word)
    if category == "done":
        harness_done = done_word or HARNESS_WORD
        if state == HARNESS_WORD and word == harness_done:
            return None
        if state == HARNESS_WORD:
            return dict(
                base, kind="done_outside_harness",
                detail="the ledger holds %s; the tracker is at %r, another "
                       "word of the done category: the move between done words "
                       "was made outside the harness" % (HARNESS_WORD, word))
        return dict(
            base, kind="done_not_recorded",
            detail="the tracker is in the done category at %r; the ledger is "
                   "%r: a Done the harness did not record" % (word, state))
    if state == HARNESS_WORD:
        return dict(
            base, kind="closed_not_on_tracker",
            detail="the ledger holds %s; the tracker is at %r (%s): the Done "
                   "the harness recorded is not what the tracker shows"
                   % (HARNESS_WORD, word, category))
    if state is None:
        return dict(base, kind="no_ledger",
                    detail="the tracker knows the ticket; the ledger holds no "
                           "state for it")
    return None


def _route_from(ticket, word, state, words):
    """One legal action from the ledger, or a refusal naming what stops it.

    A route is runnable only in the **closed set** (r35): the tracker category is
    `workable` *and* the ledger state has an action. `done` is closed; `held`, a
    ledger with no row and a state with no action are refused, so a route asked
    for them is flagged, never ok.
    """
    category = words.category(word)
    if category is None:
        raise DriftRefused(
            "route", STATUS_UNCLASSIFIED,
            "the ticket's status %r is in none of the project's three lists: "
            "whether it is closed is not known" % word)
    if category == "done" or state == HARNESS_WORD:
        raise DriftRefused(
            "route", CLOSED_TICKET,
            "%s is closed (%s in the tracker, %r in the ledger): no work starts "
            "on a closed ticket (CLO-3)" % (ticket, word, state))
    if category != "workable":
        raise DriftRefused(
            "route", ROUTE_REFUSED,
            "%s is %r in the tracker (%s): a route runs only from a workable "
            "ticket (CLO-3)" % (ticket, word, category))
    if state is None:
        raise DriftRefused("route", TICKET_UNKNOWN,
                           "%s has no ledger state: no action is taken from "
                           "nothing" % ticket)
    if state in PLAN_STAGE:
        # the plan gate's turn, not a refused route (S3-O44): its own refusals
        # name what is missing, and this row is named, never flagged
        raise DriftRefused("route", ROUTE_PENDING,
                           "%s is %r in the ledger: the plan gate's turn, and "
                           "its own refusal names what the plan is missing"
                           % (ticket, state))
    action = state_commands.ACTION_OF.get(state)
    if action is None:
        raise DriftRefused("route", ROUTE_REFUSED,
                           "%s is %r in the ledger and no action is taken from "
                           "that state" % (ticket, state))
    return {"ticket": ticket, "action": action, "state": state, "tracker": word}


def check(conn, adapter, words, tickets=None, routes=()):
    """Read every ticket of the sprint once and report one tick's drift.

    `conn` is the ledger's connection, `adapter` a `TrackerAdapter`, `words` the
    project's lists from `done_words`, `tickets` the keys to read (the ledger's
    own when omitted) and `routes` the keys a route was asked for — a closed one
    among them is a `closed_route` flag, from the same read.
    """
    words = _words(words)
    keys = _keys(tickets)
    if keys is None:
        keys = _ledger_keys(conn)
    asked = _keys(routes, "route") or []
    reader = getattr(adapter, "platform_word", None)
    done_word = str(reader(HARNESS_WORD)) if callable(reader) else HARNESS_WORD
    rows, fine, read = [], [], 0
    for ticket in keys + [one for one in asked if one not in keys]:
        state = _state(conn, ticket)
        word, why = _read(adapter, ticket)
        if word is None:
            rows.append({"ticket": ticket, "kind": "unreadable", "tracker": None,
                         "ledger": state, "word": None, "detail": why})
        else:
            read += 1
            row = _judge(ticket, word, state, words, done_word)
            if row is None:
                fine.append(ticket)
            else:
                rows.append(row)
        if ticket not in asked:
            continue
        if state == HARNESS_WORD:
            # the ledger alone closes the ticket (r31): a route asked for it is
            # flagged whatever the tracker says, or cannot say
            rows.append({"ticket": ticket, "kind": "closed_route",
                         "tracker": word, "ledger": state, "word": word,
                         "detail": "%s is %s in the ledger: no work starts on a "
                                   "closed ticket (CLO-3)"
                                   % (ticket, HARNESS_WORD)})
            continue
        if word is None:
            continue            # nothing but the unreadable row is known
        try:
            _route_from(ticket, word, state, words)
        except DriftRefused as exc:
            if exc.code == CLOSED_TICKET:
                rows.append({"ticket": ticket, "kind": "closed_route",
                             "tracker": word, "ledger": state, "word": word,
                             "detail": exc.detail})
            elif exc.code == STATUS_UNCLASSIFIED:
                # a route cannot be judged on a word in none of the lists (r33):
                # named once as `unclassified`, and flagged, so the tick is not ok
                rows.append({"ticket": ticket, "kind": "route_unjudged",
                             "tracker": word, "ledger": state, "word": word,
                             "detail": exc.detail})
            elif exc.code in (ROUTE_PENDING, TICKET_UNKNOWN):
                # S3-O44: a plan-stage state, and a ticket the ledger holds no
                # row for, are the harness's own not-yet — the plan gate and the
                # ledger's `no_ledger` row name them already. Named, not flagged:
                # the tick pages only flags, so the route does not page twice.
                rows.append({"ticket": ticket, "kind": ROUTE_PENDING,
                             "tracker": word, "ledger": state, "word": word,
                             "detail": exc.detail})
            else:
                # r35: a route is runnable only from a workable tracker word and
                # a ledger state that has an action; anything else is flagged
                rows.append({"ticket": ticket, "kind": "route_refused",
                             "tracker": word, "ledger": state, "word": word,
                             "detail": exc.detail})
    flags = [one["kind"] for one in rows if one["kind"] in FLAGS]
    named = [one["kind"] for one in rows if one["kind"] in NAMED]
    found = len(keys) + len([one for one in asked if one not in keys])
    report = Report(rows=tuple(rows), flags=tuple(flags), named=tuple(named),
                    fine=tuple(fine),
                    counts={"found": found, "read": read,
                            "failed": found - read},
                    words=words)
    return report


def route(conn, adapter, words, ticket):
    """One ticket's next action, from one read of the tracker and the ledger."""
    words = _words(words)
    ticket = _text("route", "ticket", ticket, required=True)
    state = _state(conn, ticket)
    word, why = _read(adapter, ticket)
    if word is None:
        raise DriftRefused("route", TRACKER_UNREADABLE,
                           "%s cannot be read (%s): a route is not planned on "
                           "an unknown state" % (ticket, why))
    return _route_from(ticket, word, state, words)


def main(argv=None):
    parser = argparse.ArgumentParser(
        description="Report Done-category drift in one tick (CLO-4, LED-1).")
    parser.add_argument("--db", help="the control.db to read")
    parser.add_argument("--config", help="the project config (CFG-1)")
    parser.add_argument("--ticket", action="append", default=[],
                        help="a ticket to read (repeatable; default: the ledger's)")
    parser.add_argument("--route", action="append", default=[],
                        help="a ticket a route was asked for (repeatable)")
    parser.add_argument("--scene", help="the shipped check's own scene")
    parser.add_argument("--live", action="store_true",
                        help="read the tickets through the shipped Jira adapter")
    args = parser.parse_args(sys.argv[1:] if argv is None else list(argv))
    if args.scene:
        return _scene_main(args.scene)
    if not args.db:
        print(json.dumps({"ok": False, "code": ifc.ARGUMENT_MISSING,
                          "detail": "--db is required"}))
        return 2
    conn = None
    try:
        if not args.live:
            # the ledger's own word is the other side of the comparison, never
            # the tracker's: a tick that read it once would always agree
            raise DriftRefused(
                "check", TRACKER_NOT_CONFIGURED,
                "the ticket's tracker status is read through the shipped "
                "adapter; pass --live to read it")
        import jira_adapter
        import outbound_gate
        # the adapter is built inside the gate: a read passes, a write is
        # refused before the transport (this path reads the ticket, nothing else)
        gate = outbound_gate.OutboundGate(conn=None, lane="closure-drift",
                                          policy=None)
        adapter = gate.gated_tracker(jira_adapter.JiraTrackerAdapter())
        import closure_store
        ledger = closure_store.open_ledger(args.db)
        conn = ledger.connection()
        words = done_words(args.config)
        report = check(conn, adapter, words,
                       tickets=args.ticket or None, routes=args.route)
    except DriftRefused as exc:
        print(json.dumps({"ok": False, "code": exc.code, "detail": exc.detail}))
        return 2
    finally:
        if conn is not None:
            conn.close()
    body = report.as_dict()
    if report.flags:
        body["code"] = report.flags[0]
    print(json.dumps(body, indent=2, sort_keys=True))
    return 0 if report.ok else 1


# ---------------------------------------------------------------------------
# The shipped check (CTL-1): one scene, its own store, no live call.
# ---------------------------------------------------------------------------
SCENE_NOW = "2026-12-24T12:00:00"


class SceneTracker:
    """The scene's tracker: one status word per key, and nothing else."""

    def __init__(self, tickets=None):
        self.tickets = dict(tickets or {})

    def read_ticket(self, key):
        word = self.tickets.get(key)
        if word is None:
            raise ifc.InterfaceRefused(INTERFACE, "read_ticket",
                                       ifc.ADAPTER_UNKNOWN, key)
        if word == "unreadable":
            raise ifc.InterfaceRefused(INTERFACE, "read_ticket",
                                       ifc.ADAPTER_UNKNOWN,
                                       "%s: the tracker did not answer" % key)
        return ifc.TicketView(key=key, state=word, revision=0)


def run_scene(scene):
    """Build one control.db from a scene and run the check over it."""
    import tempfile

    if not isinstance(scene, dict):
        raise DriftRefused("scene", ifc.REQUEST_INVALID,
                           "a scene is an object, not %r" % type(scene).__name__)
    words = scene.get("words") or {}
    if not isinstance(words, dict):
        raise DriftRefused("scene", ifc.REQUEST_INVALID,
                           "the scene's words are an object")
    lists = []
    for name in CATEGORIES:
        values = words.get(name)
        if values is None:
            values = []
        if not isinstance(values, list):
            raise DriftRefused("scene", ifc.REQUEST_INVALID,
                               "the scene's words.%s is a list" % name)
        lists.append(tuple(values))
    if not lists[1]:
        raise DriftRefused("scene", ifc.REQUEST_INVALID,
                           "the scene names no done word")
    ledger_rows = scene.get("ledger") or {}
    if not isinstance(ledger_rows, dict):
        raise DriftRefused("scene", ifc.REQUEST_INVALID,
                           "the scene's ledger is an object")
    tickets = scene.get("tickets") or {}
    if not isinstance(tickets, dict):
        raise DriftRefused("scene", ifc.REQUEST_INVALID,
                           "the scene's tickets are an object")
    directory = tempfile.mkdtemp(prefix="bvh-s6-p09-scene-")
    config_path = os.path.join(directory, "project.json")
    with open(config_path, "w", encoding="utf-8") as stream:
        json.dump({"tracker": {"statuses": dict(zip(CATEGORIES, lists))}},
                  stream, sort_keys=True)
    path = os.path.join(directory, "control.db")
    conn = schema.open_control(path, create=True)
    schema.set_incidents_source(conn, "control.db")
    try:
        for key, state in ledger_rows.items():
            conn.execute(
                "INSERT INTO tickets(key, title, state, opened_at, updated_at) "
                "VALUES(?, ?, ?, ?, ?)", (key, key, state, SCENE_NOW, SCENE_NOW))
        conn.commit()
        project = done_words(config_path, read=lambda _path: tuple(lists))
        tracker = SceneTracker(tickets)
        report = check(conn, tracker, project, routes=tuple(scene.get("routes")
                                                            or ()))
    finally:
        conn.close()
    body = report.as_dict()
    body["case"] = scene.get("case")
    if report.flags:
        body["code"] = report.flags[0]
    return body


def _scene_main(path):
    try:
        scene = json.loads(open(path, encoding="utf-8").read())
    except (OSError, ValueError) as exc:
        print(json.dumps({"ok": False, "code": "scene_unreadable",
                          "detail": "%s: %s" % (type(exc).__name__, exc)}))
        return 2
    try:
        body = run_scene(scene)
    except DriftRefused as exc:
        print(json.dumps({"ok": False, "code": exc.code, "detail": exc.detail}))
        return 1
    except Exception as exc:                                # noqa: BLE001
        print(json.dumps({"ok": False, "code": "scene_refused",
                          "detail": type(exc).__name__}))
        return 2
    print(json.dumps(body, indent=2, sort_keys=True))
    return 1 if not body.get("ok") else 0


if __name__ == "__main__":
    sys.exit(main())
