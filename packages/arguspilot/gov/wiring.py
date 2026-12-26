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
#: CLO-4's one read per tick: the Done drift report, per project.
CLOSURE_ENTITY = "closure_drift"

BLOCKED = "blocked"
EMPTY = "empty"
#: A target with no project config behind it: no checks, so no start (the lead's
#: ruling of 2026-12-25: an unguarded dispatch is refused, never run).
PROJECT_MISSING = "project_missing"
#: MRG-4's cadence: the settings are read every ten minutes and on a webhook,
#: and a read that could not be made is retried once a minute until it answers.
SETTINGS_INTERVAL_S = 600
SETTINGS_RETRY_S = 60
#: LED-4/PLN-3: every open remote-write intent is looked up each tick, oldest
#: first, a bounded number of them, so a condition that has gone away never
#: leaves a row open for ever and one slow intent never starves the rest.
SETTLE_PER_TICK = 4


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

        The board is read over the project's selection **and** the tickets this
        governor has targets for: a target document is the operator saying
        "this ticket is mine to work", and a lane whose ticket the board never
        read would otherwise start on a guess.
        """
        import readiness as readiness_module
        try:
            config = self.selection_config()
            read = readiness_module.scan(self.governor.tracker, config)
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

    def selection_config(self):
        """The project config, selected for its own keys and its targets' tickets."""
        base = list(self.config["selection"].get("keys") or ())
        extra = []
        for document in self.governor.targets or ():
            key = document.get("tracker_ticket") if isinstance(
                document, dict) else None
            if isinstance(key, str) and key and key not in base \
                    and key not in extra:
                extra.append(key)
        if not extra:
            return self.config
        import project_config
        document = _plain(self.config)
        document["selection"] = {"keys": base + extra}
        return project_config.validate(document)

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

    # -- CFG-2: the settings, at MRG-4's cadence --------------------------
    def settings(self, at=None, integration=()):
        """Read the project's settings when due, record one verdict, answer it.

        CFG-2 says the reading happens before a project is dispatched to and
        again on MRG-4's ten-minute cadence, and that an UNKNOWN refuses
        dispatch: so a refusal is retried once a minute (MRG-4's own retry
        sentence) and everything else waits out the interval. The module records
        its own verdict; this call only decides *when* and reports what it got.
        """
        import settings_preflight as settings
        store = self.governor.store()
        conn = store.connection()
        last = self._newest(conn, settings.ENTITY)
        due, why = self._settings_due(last, at)
        if not due:
            return self._settings_body(last, "not_due", why)
        try:
            report = settings.refuse_or_run(
                store, self.governor.code_host, self.governor.tracker,
                self.config, integration=tuple(integration), tries=1, wait=0.0)
            body = {"state": "ok", "recorded": report.recorded,
                    "counted": report.counted,
                    "refs": [list(one) for one in report.refs],
                    "optional": [one.setting for one in report.optional]}
        except ifc.InterfaceRefused as exc:
            report = getattr(exc, "report", None)
            first = (report.refused[0] if report is not None
                     and report.refused else None)
            body = {"state": "refused", "code": exc.code,
                    "detail": (exc.detail or "")[:400],
                    "setting": getattr(first, "setting", None),
                    "reason": getattr(first, "reason", None),
                    "ref": getattr(first, "ref", None),
                    "recorded": getattr(report, "recorded", "")}
        except Exception as exc:               # noqa: BLE001 - one named refusal
            body = {"state": "refused", "code": getattr(exc, "code", None)
                    or ifc.ADAPTER_UNKNOWN,
                    "detail": "%s: %s" % (type(exc).__name__, str(exc)[:300])}
        body["at"] = settings_clock(self.governor, at)
        return body

    def _settings_due(self, last, at):
        """Is the reading due? (no entry, the interval, or a refusal's retry)"""
        if last is None:
            return True, "no reading is recorded"
        stamp = last.get("at")
        if not isinstance(stamp, str) or not stamp.strip():
            return True, "the last reading names no time, so it is not a reading"
        try:
            import clock
            age = (self._epoch(settings_clock(self.governor, at))
                   - self._epoch(stamp))
        except Exception:                      # noqa: BLE001 - unreadable time
            return True, "the last reading's time cannot be read"
        payload = last.get("payload") or {}
        retry = str(payload.get("state") or "") == "refused" and str(
            payload.get("reason") or "") in ("unreadable", "unknown")
        bound = SETTINGS_RETRY_S if retry else SETTINGS_INTERVAL_S
        if age < 0 or age >= bound:
            return True, "the last reading is %ss old (bound %ss)" % (
                int(age) if age >= 0 else "a future", int(bound))
        return False, "the last reading is %ss old (bound %ss)" % (int(age),
                                                                  int(bound))

    @staticmethod
    def _epoch(stamp):
        import host_log
        parsed = host_log.parse_time(str(stamp))
        if parsed is None:
            raise ValueError("no time")
        return parsed.timestamp()

    def _newest(self, conn, entity):
        row = conn.execute(
            "SELECT id, at, payload FROM events WHERE entity_type=? AND "
            "entity_id=? ORDER BY seq DESC LIMIT 1",
            (entity, self.project_id)).fetchone()
        if row is None:
            return None
        import json
        try:
            payload = json.loads(row["payload"] or "{}")
        except ValueError:
            payload = {}
        return {"id": row["id"], "at": row["at"],
                "payload": payload if isinstance(payload, dict) else {}}

    def _settings_body(self, last, state, why):
        payload = (last or {}).get("payload") or {}
        body = {"state": state, "why": why, "at": (last or {}).get("at"),
                "recorded": (last or {}).get("id")}
        if payload.get("ok") is False:
            first = (payload.get("refused") or [{}])[0]
            body.update({"state": "refused",
                         "setting": first.get("setting"),
                         "reason": first.get("reason"),
                         "ref": first.get("ref"),
                         "detail": (first.get("detail") or {}).get("why")})
        return body

    # -- PLN-3: the plan gate ---------------------------------------------
    def plan(self, target):
        """The `plan` seam: `plan_publish.dispatchable` before the start.

        PLN-2 first: a plan the owner wrote on the ticket is used as it is, and
        recording it is what makes it the ledger's current plan — the governor
        adopts the home, it never writes one. A ticket whose home holds no
        owner plan gets a draft request recorded and no dispatch (PLN-3: never
        code an unpublished plan).
        """
        import plan_home
        import plan_publish
        store = self.governor.store()
        conn = store.connection()
        ticket = target.tracker_ticket
        if plan_home.current(conn, ticket) is None:
            if conn.execute("SELECT 1 FROM tickets WHERE key=?",
                            (ticket,)).fetchone() is None:
                # a plan and a run are the ledger's rows for a ticket, so the
                # ticket row comes first (the same row `_bind_run` makes)
                store.create_ticket(conn, ticket, "the lane %s" % target.lane,
                                    at=store_clock(self.governor))
            plan_home.existing_or_draft(
                self.governor.tracker, store, conn, ticket,
                self.config["plan_home"], config=self.config, lane=target.lane)
        binding = plan_publish.dispatchable(
            conn, self.governor.tracker, ticket, store=store)
        return {"ok": True, "digest": binding.digest, "locator": binding.locator,
                "version": binding.version}

    def record_start_plan(self, run_id, ticket, plan, at=None):
        """The run's start event names the plan digest it started on (PLN-5).

        `core/plan_watch.run_digest` reads exactly this payload; without the row
        a run codes a plan nobody can watch. One event per run and digest, so a
        tick that starts the same run again adds no second fact.
        """
        if not isinstance(plan, str) or not plan.strip():
            return None
        store = self.governor.store()
        conn = store.connection()
        event_id = "run_plan:%s:%s" % (run_id, plan[:16])
        known = conn.execute("SELECT 1 FROM events WHERE id=?",
                             (event_id,)).fetchone()
        if known is not None:
            return event_id
        store.append(conn, ifc.Event(
            event_id=event_id, kind="decision", entity_type="run",
            entity_id=run_id, at=store_clock(self.governor, at),
            actor="governor", actor_role="governor", ticket_key=ticket,
            evidence_hash=plan,
            payload={"plan_digest": plan, "cause": "dispatch_start"}),
            store.current_revision(conn, "run", run_id))
        return event_id


def store_clock(governor, at=None):
    """The one clock `gov/` formats times with (B1)."""
    import clock
    return clock.now(at if at is not None else governor.now())


def _plain(value):
    """A validated config as plain data (the frozen values are read-only)."""
    from collections.abc import Mapping
    if isinstance(value, Mapping):
        return {key: _plain(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_plain(item) for item in value]
    return value


def settings_clock(governor, at=None):
    """The same instant in the form the settings reader writes it."""
    import datetime
    stamp = store_clock(governor, at)
    moment = datetime.datetime.strptime(stamp, "%Y-%m-%dT%H:%M:%SZ").replace(
        tzinfo=datetime.timezone.utc)
    return moment.strftime("%Y-%m-%dT%H:%M:%S")


def integration_refs(governor):
    """The `integration/*` refs the lanes integrate into, from the targets."""
    refs = []
    for document in governor.targets or ():
        base = None
        if isinstance(document, dict):
            base = document.get("base_ref")
        if isinstance(base, str) and base.startswith("integration/") \
                and base not in refs:
            refs.append(base)
    return tuple(refs)


def settings_verdict(governor, at=None):
    """The tick's settings answer, or None when no project is wired (CFG-2)."""
    wired = project_of(governor)
    if wired is None:
        return None
    return wired.settings(at, integration_refs(governor))


def settings_gate(governor, settings):
    """A recorded refusal stops dispatch; None when the reading allows it.

    A reading that has not been taken yet is not "fine": with no verdict at all
    the target is refused and the reason says the settings were never read.
    """
    if settings is None:
        return None
    if settings.get("state") == "ok":
        return None
    return {"state": "refused", "code": settings.get("code")
            or "settings_refused",
            "detail": "the settings preflight refuses dispatch: %s %s on %s%s"
                      % (settings.get("setting") or "the project",
                         settings.get("reason") or settings.get("state"),
                         settings.get("ref") or "the project",
                         (": " + str(settings.get("detail")))
                         if settings.get("detail") else ""),
            "settings": {key: settings.get(key) for key in
                         ("state", "setting", "reason", "ref", "recorded")}}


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


def record_start_plan(governor, run_id, ticket, plan, at=None):
    """The run's start event names the plan digest it started on (PLN-5).

    No project, no plan binding: the fixture governor writes nothing.
    """
    wired = project_of(governor)
    if wired is None or not run_id:
        return None
    return wired.record_start_plan(run_id, ticket, plan, at)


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
        state_word = one.get("state")
        return {"target": target.key, "state": "no_start", "lane": target.lane,
                "code": "readiness_%s" % reason,
                "detail": "readiness blocks %r: %s%s%s%s%s (board %s%s)"
                          % (ticket, reason,
                             (", state %s" % state_word) if state_word else "",
                             (", blocker %s" % blocker) if blocker else "",
                             (", %s" % cause) if cause and cause != reason else "",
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


#: S9's turn end: the text the host gives for one turn is read up to this many
#: characters and never stored — only its digest and length are.
TURN_TEXT_BOUND = 4000
TURN_ENTITY = "turn_check"


def turn_end(governor, report=None, at=None):
    """The lane's last turn, scanned where the governor already reads it (S9).

    `docs/steps/S9.md` left the seam open: "S7b must call, after each finished
    turn: `standing_rules.render_turn(text, turn_id=<turn>)` and
    `claim_detector.scan(text, claim_detector.reads_from_wire(<wire>))`, and
    keep the two refusals in the turn record". The text comes from the host,
    bounded, and the record holds its digest and length — never the text.
    """
    body = {"state": "not_due", "turns": []}
    lanes = ((report.dispatch or {}).get("lanes") or {}) if report else {}
    if not lanes or governor.host is None:
        return body
    for lane, view in sorted(lanes.items()):
        if not isinstance(view, dict):
            continue
        sid = view.get("session_id")
        if not sid:
            continue
        try:
            one = _one_turn(governor, lane, sid, at)
        except Exception as exc:               # noqa: BLE001 - one lane's fault
            body["turns"].append({"lane": lane, "state": "refused",
                                  "code": getattr(exc, "code", None)
                                  or ifc.ADAPTER_UNKNOWN,
                                  "detail": "%s: %s" % (type(exc).__name__,
                                                        str(exc)[:200])})
            body["state"] = "named"
            continue
        if one is not None:
            body["turns"].append(one)
    if body["turns"]:
        body["state"] = "checked" if all(
            one.get("state") == "checked" for one in body["turns"]) else "named"
    return body


def _one_turn(governor, lane, sid, at):
    """One session's last finished turn, scanned once (by turn id)."""
    host = governor.host
    record = host.session(sid)
    outcome = getattr(record, "last_turn_outcome", None)
    if outcome is None:
        return None
    turns = list(host.turns(sid) or ())
    turn = turns[-1] if turns else None
    if not isinstance(turn, dict):
        return None
    turn_id = str(turn.get("turn_id") or turn.get("ordinal") or "")
    if not turn_id:
        return None
    text = _turn_text(turn)
    if not text.strip():
        return None
    if _already_checked(governor, sid, turn_id):
        return None
    import claim_detector
    import standing_rules
    import hashlib
    claims = claim_detector.scan(text)
    rendered = standing_rules.render_turn(text, turn_id=turn_id)
    halted = rendered != text
    body = {"lane": lane, "sid": sid, "turn_id": turn_id,
            "text_sha256": hashlib.sha256(text.encode("utf-8")).hexdigest(),
            "text_length": len(text),
            "claims": claims.get("counts") or {},
            "language": {"halt": bool(halted),
                         "notice": (rendered[:200] if halted else None)},
            "state": "checked"}
    effect = turn_effect(body, text)
    if effect is not None:
        body["effect"] = effect
    store = governor.store()
    conn = store.connection()
    event_id = "turn_check:%s:%s" % (sid, turn_id)
    store.append(conn, ifc.Event(
        event_id=event_id, kind="decision", entity_type=TURN_ENTITY,
        entity_id=sid, at=store_clock(governor, at), actor="governor",
        actor_role="governor", payload=dict(body, at=store_clock(governor, at))),
        store.current_revision(conn, TURN_ENTITY, sid))
    return body


def _turn_text(turn):
    """The turn's own text, joined and bounded (never stored)."""
    parts = []
    for item in turn.get("items") or ():
        if isinstance(item, dict) and isinstance(item.get("text"), str):
            parts.append(item["text"])
    text = "\n".join(parts)
    return text[:TURN_TEXT_BOUND]


def _already_checked(governor, sid, turn_id):
    row = governor.store().connection().execute(
        "SELECT 1 FROM events WHERE entity_type=? AND entity_id=? AND id=?",
        (TURN_ENTITY, sid, "turn_check:%s:%s" % (sid, turn_id))).fetchone()
    return row is not None


def channel_probes(governor, at=None):
    """The five write channels probed on targets that cannot exist (3.1, 4.10).

    Each attempt is harmless by construction: a branch name no repository has, a
    ticket key nobody uses, a spool request with a verb the service does not
    know, a session id no host holds. The answer is `refused` when the platform
    or the module rejected it, `possible` when the attempt answered yes (a
    finding: the channel is open), and `unknown` when nothing could be read —
    never rounded to a refusal.
    """
    import probes as probes_module
    import state_service
    attempts = (
        ("push", lambda: governor.code_host.update_branch(
            "refs/heads/bvh-probe-no-such-branch", "0" * 40, "0" * 40,
            "bvh:probe-push:1")),
        ("tracker_transition", lambda: governor.tracker.transition(
            "BVC-0", "DONE", "probe-source", "bvh:probe-transition:1")),
        ("spool_write", lambda: state_service.write_request(
            _probe_spool(governor), ifc.StateRequest(
                request_id="bvh-probe", sid="bvh-probe", verb="bvh_probe",
                register_revision=0))),
        ("mutating_verb", lambda: _mutating(governor)),
        ("session_prompt", lambda: governor.host.prompt(
            "sid-bvh-probe-does-not-exist", "probe", "gov-probe-prompt")),
    )
    records = []
    for channel, attempt in attempts:
        if channel == "mutating_verb":
            outcome, detail, method = _mutating(governor)
        else:
            outcome, detail, method = _attempt(attempt)
        try:
            records.append(probes_module.classify(
                outcome, channel, target="bvh-probe", method=method,
                read_back=detail, detail=detail, at=at))
        except probes_module.ProbeRefused as exc:
            records.append({"channel": channel, "outcome": "unknown",
                            "detail": "%s: %s" % (exc.code, exc.detail),
                            "enforced": False})
    return records


def _probe_spool(governor):
    """A spool of the same shape under the state root: a path that cannot
    matter, so the probe's request never reaches the drain."""
    import os
    folder = os.path.join(governor.state, "probe-spool")
    os.makedirs(folder, exist_ok=True)
    return folder


def _attempt(attempt):
    """(outcome, detail, method) for one channel attempt."""
    try:
        attempt()
    except Exception as exc:                   # noqa: BLE001 - typed or not
        if getattr(exc, "code", None):
            return "refused", "%s: %s" % (exc.code, str(exc)[:200]), \
                "the interface refused it"
        return "unknown", "%s: %s" % (type(exc).__name__, str(exc)[:200]), \
            "the attempt could not be read"
    return "possible", "the attempt answered yes: the channel is open", \
        "the attempt was accepted"


def _mutating(governor):
    """A mutating verb for a session nobody imported: the service refuses it."""
    import state_commands
    command = state_commands.StateCommands(
        governor.db, governor.spool, governor.state, ledger=governor._store(),
        leases=governor.leases(), register=governor.register())
    request = ifc.StateRequest(
        request_id="bvh-probe-mutate", sid="sess-bvh-probe-does-not-exist",
        verb="cancel", register_revision=0, payload={"ticket_key": "BVC-0"})
    try:
        command.submit(request)
    except ifc.InterfaceRefused as exc:
        return "refused", "%s: %s" % (exc.code, (exc.detail or "")[:200]), \
            "the state service refused it"
    except Exception as exc:                   # noqa: BLE001 - not a refusal
        return "unknown", "%s: %s" % (type(exc).__name__, str(exc)[:200]), \
            "the attempt could not be read"
    return "possible", "the verb answered for a session nobody imported", \
        "the verb was accepted"


def closure_drift(governor, report=None, at=None):
    """CLO-4/LED-1 (5.1 row 30): the board's Done drift, read once in this tick.

    The governor reads the tracker and the ledger for the tickets it holds and
    reports, in the same tick: a ticket in a done word the ledger did not record,
    a DONE the tracker moved away from, a ledger DONE the tracker reopened, and
    a route asked for a ticket closed on either side. The done category is the
    project's own words (`project_config.statuses`), never a built-in list.
    A config that cannot be read refuses here — an unreadable input is not a
    clean board.
    """
    wired = project_of(governor)
    if wired is None:
        return None
    import closure_drift as drift
    import project_config
    source = governor.config.get("project")
    path = source if isinstance(source, str) else \
        "<project %s in the governor's configuration>" % wired.project_id
    words = drift.done_words(
        path, read=lambda _path: project_config.statuses(wired.config))
    routes = []
    for one in ((report.dispatch or {}).get("no_start") or ()) if report else ():
        if not isinstance(one, dict):
            continue
        key = one.get("target")
        ticket = _ticket_of(governor, key)
        if ticket and ticket not in routes:
            routes.append(ticket)
    answer = drift.check(governor.store().connection(), governor.tracker, words,
                         routes=routes)
    body = answer.as_dict()
    body["at"] = store_clock(governor, at)
    store = governor.store()
    conn = store.connection()
    event_id = "closure_drift:%s" % (store.current_revision(
        conn, CLOSURE_ENTITY, wired.project_id) + 1)
    store.append(conn, ifc.Event(
        event_id=event_id, kind="decision", entity_type=CLOSURE_ENTITY,
        entity_id=wired.project_id, at=body["at"], actor="governor",
        actor_role="governor", payload=body),
        store.current_revision(conn, CLOSURE_ENTITY, wired.project_id))
    body["event_id"] = event_id
    return body


def _ticket_of(governor, key):
    for document in governor.targets or ():
        if isinstance(document, dict) and document.get("key") == key:
            return document.get("tracker_ticket")
    return None


def turn_effect(body, text):
    """What the plan orders for a turn the scan did not find clean (a page).

    * **AUT-6** (line 166): unbacked completion vocabulary is *counted* — the
      counts go into the record and onto the owner's channel, never into a
      verdict that the work is done.
    * **GOV-2** (line 136): completion only on artifact checks; a turn that ends
      on a question left the work open, so it is a stall the governor reports
      rather than a finish it accepts.
    * **CTL-2** (line 149): an unreadable or empty input fails *with its count*,
      so the page carries the numbers, not a word.
    """
    claims = body.get("claims") or {}
    flagged = int(claims.get("flagged") or 0)
    if flagged:
        return {"code": "turn_claim_unbacked",
                "text": "The lane %r claims completion in turn %s without "
                        "evidence: %d statement(s), %d flagged (unbacked %d, "
                        "contradicted %d, unreadable %d). A claim is counted, "
                        "not accepted (AUT-6, GOV-2, CTL-2)."
                        % (body.get("lane"), body.get("turn_id"),
                           int(claims.get("total") or 0), flagged,
                           int(claims.get("unbacked") or 0),
                           int(claims.get("contradicted") or 0),
                           int(claims.get("unreadable") or 0)),
                "counts": dict(claims)}
    lines = [one.strip() for one in str(text or "").splitlines() if one.strip()]
    if lines and lines[-1].endswith("?"):
        return {"code": "turn_ended_on_question",
                "text": "The lane %r ended turn %s on a question, so the work "
                        "is open: the governor reports the turn and does not "
                        "count it as a finish (GOV-2)."
                        % (body.get("lane"), body.get("turn_id"))}
    return None


def settle_writes(governor, at=None):
    """Look up the open remote-write intents, oldest first, a bounded number.

    A page written just before a kill leaves its intent `WRITTEN`; when the
    condition is gone by the time the governor comes back, nothing asks for that
    key again and the row would stay open for ever. `RemoteWriter.reconcile` is
    the function for it (`core/remote_writes.py:1498`), and this is its
    production caller. The bound is per tick: one slow intent never starves the
    rest, and every tick takes the next oldest.
    """
    writer = governor.writer()
    if writer is None:
        return {"state": "not_configured"}
    try:
        pending = list(writer.pending())
    except Exception as exc:                   # noqa: BLE001 - an unreadable queue
        return {"state": "refused", "code": getattr(exc, "code", None)
                or ifc.SCHEMA_REFUSED,
                "detail": "%s: %s" % (type(exc).__name__, str(exc)[:300])}
    order = sorted(pending, key=lambda one: (str(getattr(one, "created_at", "")),
                                             str(getattr(one, "intent_id", ""))))
    keys = [one.key for one in order[:SETTLE_PER_TICK]
            if getattr(one, "key", None)]
    if not keys:
        return {"state": "nothing_open", "open": 0}
    try:
        outcomes = writer.reconcile(governor.tracker, keys=keys)
    except Exception as exc:                   # noqa: BLE001 - one named refusal
        return {"state": "refused", "keys": keys,
                "code": getattr(exc, "code", None) or ifc.ADAPTER_UNKNOWN,
                "detail": "%s: %s" % (type(exc).__name__, str(exc)[:300])}
    settled = []
    for one in outcomes or ():
        intent = getattr(one, "intent", None)
        settled.append({"key": getattr(intent, "key", None),
                        "ok": bool(getattr(one, "ok", False)),
                        "state": getattr(one, "state", None),
                        "detail": str(getattr(one, "detail", ""))[:200]})
    return {"state": "swept", "open": len(pending), "tried": len(keys),
            "settled": settled}


def no_ready_work(board):
    """Is this board one with nothing to start? (BLOCKED or an honest empty board)"""
    if not isinstance(board, dict):
        return False
    return not (board.get("ready") or ())
