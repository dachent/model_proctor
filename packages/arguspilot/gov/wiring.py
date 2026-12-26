#!/usr/bin/env python3
"""wiring — the checks the plan says the governor enforces, called by the governor.

Each row of part 2 whose third column is **Gov** is a refusal the governor process
makes. A module that implements such a row and that nothing in the governor calls
is a tested check, not a check; this module is where the governor calls them, and
each call is one function so the tick's own files stay small.

The input is the project's CFG-1 config: the governor's configuration names it
(`project`: a path or the document itself), `Project` validates it once at start,
and a config that does not validate refuses the start — a project that runs from a
config nobody could read is not a project this governor can enforce anything for.
A governor whose configuration names no project wires none of these checks, and
says so in its report instead of pretending a check ran.

What is wired here (the brief's packages):

  * `readiness` (TRK-1, plan 186): one board read per tick through
    `core/readiness.py`, judged against our own ledger; a ticket the board calls
    blocked, unreadable or in a cycle starts nothing and the reason is the one
    the board gave, and a board with no ready work is BLOCKED and paged once.
  * `plan` (PLN-3, plan 190): the `plan` seam of `gov/__init__.py`, filled with
    `core/plan_publish.dispatchable` — no coding start without a published plan
    whose digest is the ledger's current and approved one (PLN-2's owner plan is
    used as it is, which is the same call).

An input that cannot be read is never "fine" and never stops the whole tick: the
target that needs it does not start, and the refusal names the reason.

Stdlib only, Python 3.10.
"""
import os
import sys

_HERE = os.path.dirname(os.path.abspath(__file__))
_REPO = os.path.dirname(os.path.dirname(os.path.dirname(_HERE)))
for _path in (os.path.join(_REPO, "core"), _HERE):
    if _path not in sys.path:
        sys.path.insert(0, _path)

import interfaces as ifc  # noqa: E402

INTERFACE = "Wiring"
#: One readiness answer per project, per distinct board (the entity a view reads).
READINESS_ENTITY = "readiness"

BLOCKED = "blocked"
EMPTY = "empty"


class WiringRefused(RuntimeError):
    """A wiring this module will not install, or a reading it will not judge."""

    def __init__(self, call, code, detail=None):
        self.call = call
        self.code = code
        self.detail = detail
        super().__init__("%s refused (%s): %s" % (call, code, detail or ""))


class Project(object):
    """One validated CFG-1 project config, and the checks read from it."""

    __slots__ = ("config", "project_id", "governor")

    def __init__(self, config, governor):
        self.config = config
        self.project_id = config["project_id"]
        self.governor = governor

    # -- TRK-1: the board -------------------------------------------------
    def readiness(self, at=None):
        """One board read and its judgement; the answer is recorded only once.

        A read that refuses is a board that could not be read: BLOCKED with
        `read_fault`, which starts nothing — a board nobody read is not a board
        with work to start.
        """
        import readiness as readiness_module
        try:
            read = readiness_module.scan(self.governor.tracker, self.config)
        except ifc.InterfaceRefused as exc:
            answer = {"schema": readiness_module.SCHEMA, "status": "BLOCKED",
                      "reason": readiness_module.READ_FAULT,
                      "detail": "%s: %s" % (exc.code, (exc.detail or "")[:200]),
                      "ready": [], "blocked": [], "digest": None}
            self._record(answer, {"code": exc.code}, at)
            return answer
        answer = readiness_module.judge(
            read, ledger_states=self._ledger_states(read)).as_dict()
        self._record(answer, None, at)
        return answer

    def _ledger_states(self, read):
        """Our ledger's state for the blockers the board names; a failed read refuses."""
        keys = sorted({dep for row in read.tickets
                       for dep in (row.get("dependencies") or ())
                       if isinstance(dep, str)})
        if not keys:
            return {}
        marks = ",".join("?" for _ in keys)
        try:
            rows = self.governor.store().connection().execute(
                "SELECT key, state FROM tickets WHERE key IN (%s)" % marks,
                tuple(keys)).fetchall()
        except Exception as exc:               # noqa: BLE001 - one typed refusal
            raise ifc.InterfaceRefused(
                INTERFACE, "readiness", ifc.SCHEMA_REFUSED,
                "our ledger's ticket states cannot be read (%s); a blocker's "
                "landing cannot be judged" % (type(exc).__name__,)) from None
        return {row[0]: row[1] for row in rows}

    def _record(self, answer, detail, at=None):
        """One event per distinct board: a repeat is not a new fact."""
        store = self.governor.store()
        conn = store.connection()
        last = conn.execute(
            "SELECT payload FROM events WHERE entity_type=? AND entity_id=? "
            "ORDER BY seq DESC LIMIT 1", (READINESS_ENTITY,
                                          self.project_id)).fetchone()
        if last is not None:
            import json
            try:
                known = json.loads(last[0] or "{}")
            except ValueError:
                known = {}
            if (isinstance(known, dict) and known.get("digest") == answer.get("digest")
                    and known.get("status") == answer.get("status")
                    and known.get("reason") == answer.get("reason")):
                answer["recorded"] = known.get("event_id")
                return answer
        event_id = "readiness:%s:%s" % (
            self.project_id,
            (answer.get("digest") or "noread")[:16])
        stamp = store_clock(self.governor, at)
        payload = dict(answer, event_id=event_id, at=stamp)
        if detail:
            payload["detail"] = dict(detail, why=answer.get("detail"))
        try:
            store.append(conn, ifc.Event(
                event_id=event_id, kind="decision",
                entity_type=READINESS_ENTITY, entity_id=self.project_id,
                at=stamp, actor="governor",
                actor_role="governor", payload=payload),
                store.current_revision(conn, READINESS_ENTITY, self.project_id))
        except Exception as exc:               # noqa: BLE001 - a record is named
            payload["record_error"] = "%s: %s" % (type(exc).__name__,
                                                  str(exc)[:200])
        answer["recorded"] = event_id
        return answer

    # -- PLN-3: the plan gate ---------------------------------------------
    def plan(self, target):
        """The `plan` seam: `plan_publish.dispatchable` before the start."""
        import plan_publish
        store = self.governor.store()
        binding = plan_publish.dispatchable(
            store.connection(), self.governor.tracker, target.tracker_ticket,
            store=store)
        return {"ok": True, "digest": binding.digest, "locator": binding.locator,
                "version": binding.version}


def store_clock(governor, at=None):
    """The one clock `gov/` formats times with (B1)."""
    import clock
    return clock.now(at if at is not None else governor.now())


# -- install and uninstall --------------------------------------------------
def install(governor):
    """Wire this governor's checks; no project named, no wiring (and no claim)."""
    source = governor.config.get("project")
    if source is None:
        return None
    import gov
    import project_config
    try:
        project = (source if isinstance(source, project_config.Validated)
                   else project_config.load(source) if isinstance(source, str)
                   else project_config.validate(source))
    except Exception as exc:                   # noqa: BLE001 - typed at the caller
        raise WiringRefused(
            "project", getattr(exc, "code", None) or ifc.SCHEMA_REFUSED,
            "the project config named by `project` cannot be read: %s: %s"
            % (type(exc).__name__, str(exc)[:400])) from None
    wired = Project(project, governor)
    governor.project_check = wired
    gov.register("plan", wired.plan)
    return wired


def uninstall(governor):
    """Take back only the seam this governor registered (a test's stays)."""
    import gov
    wired = getattr(governor, "project_check", None)
    if wired is None:
        return None
    current = gov.hook("plan")
    if getattr(current, "__self__", None) is wired:
        gov.register("plan", None)
    governor.project_check = None
    return None


def project_of(governor):
    return getattr(governor, "project_check", None)


def readiness_verdict(governor, at=None):
    """The tick's one board answer, or None when no project names one."""
    wired = project_of(governor)
    if wired is None:
        return None
    return wired.readiness(at)


def target_verdict(governor, target, board):
    """None when this target's ticket may start; else its no-start body.

    `board` is `readiness_verdict`'s answer. A ticket the board does not offer
    (not selected, not on the board) starts nothing: an unknown ticket is not a
    ready one.
    """
    if board is None:
        return None
    ready = {one.get("key") for one in board.get("ready") or ()}
    ticket = target.tracker_ticket
    if ticket in ready:
        return None
    for one in board.get("blocked") or ():
        if one.get("key") != ticket:
            continue
        reason = one.get("reason")
        cause = one.get("cause")
        blocker = one.get("blocker")
        return {"target": target.key, "state": "no_start", "lane": target.lane,
                "code": "readiness_%s" % reason,
                "detail": "readiness blocks %r: %s%s%s%s (board %s%s)"
                          % (ticket, reason,
                             (", blocker %s" % blocker) if blocker else "",
                             (", %s" % cause) if cause else "",
                             (", cycle " + str(one.get("cycle")))
                             if one.get("cycle") else "",
                             board.get("status"),
                             (", " + str(board.get("reason")))
                             if board.get("reason") else ""),
                "readiness": {"status": board.get("status"), "reason": reason,
                              "cause": cause, "blocker": blocker,
                              "digest": board.get("digest")}}
    return {"target": target.key, "state": "no_start", "lane": target.lane,
            "code": "readiness_not_offered",
            "detail": "the board does not offer %r (%s), so nothing starts"
                      % (ticket, board.get("status") or "no answer"),
            "readiness": {"status": board.get("status"),
                          "digest": board.get("digest")}}


def no_ready_work(board):
    """Is this board one with nothing to start? (BLOCKED or an honest empty board)"""
    if not isinstance(board, dict):
        return False
    return not (board.get("ready") or ())
