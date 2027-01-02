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
import remote_writes  # noqa: E402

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
#: How far a reading's stamp may sit "after" the tick that asks, in seconds,
#: and still be the same instant: the tick's stamp is taken when its work starts
#: and the reading is written a moment later. Anything further ahead is a clock
#: that is not this tick's, and is not a reading to go on.
SETTINGS_JITTER_S = 5.0
#: MRG-4 R24: a setting that cannot be read is tried **three times inside the
#: tick** (`SETTINGS_TRIES`, `SETTINGS_WAIT_S` apart), and after a refusal the
#: cadence's own bound makes the next reading **one try a minute**
#: (`SETTINGS_RETRY_S`), exactly as the row says. The waits are not the cost of
#: a dead host, though: every exchange has the shipped transport's own budget
#: (`gov/http_transport.py`, 30 s), so three tries on a host that never answers
#: cost 3 x 30 s = 90 s **per governed read** -- a project with an integration
#: branch and a release ref reads 4 of them (main, integration, release,
#: tracker), 6 minutes in one tick against a 30 s cadence. So one reading is
#: bounded by `settings_preflight.READING_DEADLINE_S` (60 s, tries and waits
#: together), what was not read is UNKNOWN, and after the code host has spent
#: the deadline once its other refs are not tried in that tick: a dead code host
#: and a dead tracker cost the tick at most 60 s + 60 s = 120 s **plus the
#: exchange in flight** (the deadline bounds the tries started, never a call
#: already sent: 90 s + 90 s at worst with the shipped 30 s transport), measured
#: over the real tick at 122 s with the waits (`test_gov_settings_gate.Hung`),
#: and the stale-tick alarm (900 s) stays far away. Without the deadline the
#: same tick costs 4 readings x 3 tries x 30 s = 360 s, and twice that when the
#: cadence's own stamp could not be read (see `settings_clock` below).
#: Only a reading that **could not be made** is retried once a minute; one that
#: answered (drifted, absent, not_wanted) keeps the ten-minute interval.
SETTINGS_TRIES = 3
SETTINGS_WAIT_S = 1.0
#: The wall clock a settings reading measures its deadline by (`gov/wiring.py`'s
#: one seam): None is `time.monotonic`, and a test that must not wait 30 s per
#: hung exchange hands in its own.
SETTINGS_NOW = None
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
        dispatch. MRG-4 R24 says how a failed read is tried: **three times inside
        the minute** before the setting counts as UNKNOWN -- so a first reading
        gets `SETTINGS_TRIES` tries, `SETTINGS_WAIT_S` apart, and **then once a
        minute**, which is the cadence's own retry bound (`SETTINGS_RETRY_S`)
        with a single try. The reads themselves are bounded by
        `settings_preflight.READING_DEADLINE_S` per governed read (a host that
        never answers spends its own transport's budget, not the wait), and the
        wall clock is this module's one seam (`SETTINGS_NOW`). The module records
        its own verdict; this call only decides *when*, with how many tries, and
        reports what it got (the per-read counts travel in `tries`).
        """
        import settings_preflight as settings
        store = self.governor.store()
        conn = store.connection()
        last = self._newest(conn, settings.ENTITY)
        due, why = self._settings_due(last, at)
        if not due:
            return self._settings_body(last, "not_due", why)
        payload = (last or {}).get("payload") or {}
        again = _unread_refusal(payload)
        tries = 1 if again else SETTINGS_TRIES
        wait = 0.0 if again else SETTINGS_WAIT_S
        try:
            # CFG-2 / S3-O67: the project's own "not wanted" list, from its
            # config, handed to the reading the same way the CLI's document is.
            declared = tuple(((self.config.get("settings") or {})
                              .get("not_wanted") or ()))
            report = settings.refuse_or_run(
                store, self.governor.code_host, self.governor.tracker,
                self.config, integration=tuple(integration),
                not_wanted=declared, tries=tries,
                wait=wait, now=SETTINGS_NOW)
            body = {"state": "ok", "recorded": report.recorded,
                    "counted": report.counted,
                    "refs": [list(one) for one in report.refs],
                    "tries": dict(report.tries),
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
                    "tries": dict(getattr(report, "tries", {}) or {}),
                    "recorded": getattr(report, "recorded", "")}
        except Exception as exc:               # noqa: BLE001 - one named refusal
            body = {"state": "refused", "code": getattr(exc, "code", None)
                    or ifc.ADAPTER_UNKNOWN,
                    "tries": {},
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
            age = (self._epoch(settings_clock(self.governor, at))
                   - self._epoch(stamp))
        except Exception:                      # noqa: BLE001 - unreadable time
            return True, "the last reading's time cannot be read"
        # a tick's stamp is taken at the start of its work and the reading is
        # written a moment later, so the last reading can be a second "after"
        # the tick that asks -- the same instant, not a future one. A stamp
        # genuinely ahead of the clock is still no reading to go on.
        if -SETTINGS_JITTER_S <= age < 0:
            age = 0.0
        payload = last.get("payload") or {}
        # MRG-4 R24: a setting that **could not be read** is retried once a
        # minute; a reading that answered stands on the ten-minute interval.
        # `drifted`, `absent` and `not_wanted` are answers -- re-reading them
        # each minute is a healthy host read every minute, and it re-judges a
        # drift's grants against a cadence the plan does not set. The record is
        # `settings_preflight`'s report: the reasons live in `refused`, and any
        # entry of it that is unreadable/unknown makes the whole reading one
        # that did not happen.
        retry = _unread_refusal(payload)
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
        if state == "not_due" and payload.get("ok") is True:
            # a reading not yet due answers what the last good reading said: the
            # dispatch goes on from the last GOOD reading until the reading that
            # refuses it is made. A "not_due" state here would stop every start
            # for the ten minutes after a reading that found nothing wrong.
            return {"state": "ok", "why": why, "at": (last or {}).get("at"),
                    "recorded": (last or {}).get("id"),
                    "counted": payload.get("counted") or {},
                    "refs": payload.get("refs") or [],
                    "tries": payload.get("tries") or {},
                    "optional": payload.get("optional") or []}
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
                "version": binding.version,
                # the text this answer was read from: the scope gate's declared
                # paths are judged on it, never on a second read (AUT-4#2)
                "body": getattr(binding, "body", None)}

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


def _unread_refusal(payload):
    """Is this recorded reading one that **could not be read**? (MRG-4 R24)

    The record is `settings_preflight`'s report: its refusals are under
    `refused`, each with a `reason`. `unreadable` and `unknown` mean the read did
    not happen, and only those are retried once a minute; `drifted`, `absent` and
    `not_wanted` are readings that answered, on the ten-minute interval. Any
    entry makes the reading one that did not happen, not only the first: a run
    can refuse `drifted` on one setting and `unreadable` on another.
    """
    for one in (payload.get("refused") or ()):
        if isinstance(one, dict) and str(one.get("reason") or "") in (
                "unreadable", "unknown"):
            return True
    return False


def settings_clock(governor, at=None):
    """The same instant in the form the settings reader writes it.

    **With its offset**: `settings_preflight`'s own stamp is an ISO time with
    `+00:00`, and `gov/wiring.py` reads both back with `host_log.parse_time`,
    which answers None for a naive stamp. The naive form this function used to
    return made every age unreadable, so every reading was due -- the
    once-a-minute retry and the ten-minute interval never engaged, and a tick
    read the settings twice.
    """
    import datetime
    stamp = store_clock(governor, at)
    moment = datetime.datetime.strptime(stamp, "%Y-%m-%dT%H:%M:%SZ").replace(
        tzinfo=datetime.timezone.utc)
    return moment.isoformat(timespec="seconds")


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
    shared = shared_login(governor)
    if shared is not None:
        # r31 (audit-jc9 3): one login for the owner and the harness is refused
        # at the start, before any dispatch -- the reading is not taken at all
        return shared
    return wired.settings(at, integration_refs(governor))


def shared_login(governor):
    """The refusal for an owner account that is the harness's own, or None.

    With one login two people are one account: no condition can name the owner
    alone, a person's move cannot be told from ours (`moved_by_us`), and every
    attribution the governor makes would be a guess (LED-4#0). The platform's own
    answer is the harness's account; the project block's `tracker.owner` is the
    owner's. Equality, both known, is a refusal -- never a silent acceptance.
    """
    import owner_channel
    tracker_owner, _code, _kind, _host = owner_channel.accounts(governor)
    if not tracker_owner:
        return None
    ask = getattr(governor.tracker, "principal_account", None)
    if not callable(ask):
        return None
    try:
        ours = str(ask() or "").strip()
    except Exception:                          # noqa: BLE001 - unknown, no refusal
        return None
    if not ours or ours != tracker_owner:
        return None
    return {"state": "refused", "code": ifc.ADAPTER_REFUSED,
            "detail": "the owner's account %r is this harness's own: a person's "
                      "act cannot be told from ours (LED-4#0); configure "
                      "tracker.owner with the owner's own accountId and give the "
                      "harness a login of its own" % (ours,)}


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
    """Wire this governor's checks; no project named, no wiring (and no claim).

    The project is read through `adapters.read_project`, the governor's one door:
    one read of the bytes, validated, and its SHA-256 compared with the one that
    was accepted (the installer's or `ops init`'s). A config a lane changed after
    onboarding therefore refuses the start here, before any adapter is built.
    """
    source = governor.config.get("project")
    if source is None:
        return None
    import gov
    import project_config
    try:
        if isinstance(source, project_config.Validated):
            project = source
        else:
            import adapters
            project, _accepted = adapters.read_project(governor.config)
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


def land_facts(governor, ticket, *, pr=None, at=None):
    """What the machine holds for a land condition, and nothing else.

    `core/grant_register.evaluate_hold` reads five names: `ticket_status`,
    `pr_merged`, `at_green`, `ruling_present` and `now`. Each is filled from the
    ledger, the register or the read the ask path already made; a fact that is
    not held stays absent, so its predicate is unmet — never guessed, and the
    owner's typed ruling in the register is the one other way in.
    """
    conn = governor.store().connection()
    body = {"now": settings_clock(governor, at), "ticket_status": {},
            "pr_merged": {}, "at_green": {}, "ruling_present": {}}
    try:
        for row in conn.execute("SELECT key, state FROM tickets"):
            body["ticket_status"][row[0]] = row[1]
    except Exception:                          # noqa: BLE001 - no fact, unmet
        pass
    if isinstance(pr, dict) and pr.get("repo") and pr.get("number") is not None:
        body["pr_merged"].setdefault(pr["repo"], {})[int(pr["number"])] =             bool(pr.get("merged"))
    try:
        for row in conn.execute("SELECT id FROM rulings"):
            body["ruling_present"][row[0]] = True
    except Exception:                          # noqa: BLE001 - no fact, unmet
        pass
    return body


def closure_complete(governor, ticket, *, pr=None, at=None):
    """CLO-1/2's land condition, judged where completeness is decided.

    The facts are the machine's (`gov/land_facts.py` reads only what the held
    predicates ask for); the owner's land condition is the register's hold,
    evaluated by `AuthorityRegister.evaluate_hold`. An unmet condition raises, so
    the Done ask is not sent and the reason names it — and a fact that could not
    be read is unmet with its own reason beside the predicate's name.
    """
    import closure_scope
    import land_facts as facts_module
    register = governor.register()
    facts, unreadable = facts_module.read(governor, ticket, at=at)
    try:
        return closure_scope.land_verdict(register, ticket, facts=facts)
    except closure_scope.ScopeRefused as exc:
        if not unreadable:
            raise
        why = "; ".join(
            "%s: %s%s" % (one["fact"],
                          "not readable: " if one.get("unreadable") else "",
                          one.get("why") or one.get("code"))
            for one in unreadable)
        raise closure_scope.ScopeRefused(
            "land", getattr(exc, "code", None) or "land_condition_unmet",
            "%s; %s" % (getattr(exc, "detail", "") or str(exc), why)) from exc


def closure_drift(governor, report=None, at=None):
    """CLO-4/LED-1 (5.1 row 30): the board's Done drift, read once in this tick.

    One read of tracker and ledger over the tickets the governor holds, with the
    project's own done words (`done_words(path, read=...)` over the config the
    governor already validated). The answer is appended **only when it differs
    from the last one** — the drift of one board is one fact, not one a tick —
    and a flag that is new comes back in `new_flags` for the tick to page once.
    """
    wired = project_of(governor)
    if wired is None:
        return None
    import closure_drift as drift
    import project_config
    source = governor.config.get("project")
    path = source if isinstance(source, str) else         "<project %s in the governor's configuration>" % wired.project_id
    words = drift.done_words(
        path, read=lambda _path: project_config.statuses(wired.config))
    routes = []
    for one in ((report.dispatch or {}).get("no_start") or ()) if report else ():
        if not isinstance(one, dict):
            continue
        ticket = _ticket_of(governor, one.get("target"))
        if ticket and ticket not in routes:
            routes.append(ticket)
    answer = drift.check(governor.store().connection(), governor.tracker, words,
                         tickets=drift.held_keys(governor.store().connection(),
                                                 governor.targets),
                         routes=routes)
    body = answer.as_dict()
    body["at"] = store_clock(governor, at)
    last = _newest_payload(governor, CLOSURE_ENTITY, wired.project_id)
    if last is not None and _same_drift(last, body):
        body["state"] = "unchanged"
        body["new_flags"] = []
        body["event_id"] = last.get("event_id")
        return body
    body["new_flags"] = sorted(set(body.get("flags") or ())
                               - set((last or {}).get("flags") or ()))
    body["state"] = "changed"
    store = governor.store()
    conn = store.connection()
    event_id = "closure_drift:%s:%d" % (wired.project_id,
                                       store.current_revision(
                                           conn, CLOSURE_ENTITY,
                                           wired.project_id) + 1)
    body["event_id"] = event_id
    store.append(conn, ifc.Event(
        event_id=event_id, kind="decision", entity_type=CLOSURE_ENTITY,
        entity_id=wired.project_id, at=body["at"], actor="governor",
        actor_role="governor", payload=body),
        store.current_revision(conn, CLOSURE_ENTITY, wired.project_id))
    return body


def _same_drift(last, body):
    """The same board: the flags and the tickets behind them, not the clock."""
    if list(last.get("flags") or ()) != list(body.get("flags") or ()):
        return False
    was = [(one.get("ticket"), one.get("kind")) for one in last.get("rows") or ()]
    now = [(one.get("ticket"), one.get("kind")) for one in body.get("rows") or ()]
    return was == now


def _newest_payload(governor, entity, entity_id):
    import json
    row = governor.store().connection().execute(
        "SELECT payload FROM events WHERE entity_type=? AND entity_id=? "
        "ORDER BY seq DESC LIMIT 1", (entity, entity_id)).fetchone()
    if row is None:
        return None
    try:
        body = json.loads(row[0] or "{}")
    except ValueError:
        return None
    return body if isinstance(body, dict) else None


def _ticket_of(governor, key):
    for document in governor.targets or ():
        if isinstance(document, dict) and document.get("key") == key:
            return document.get("tracker_ticket")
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
        # One order for the sweep, and it is the writer's own (r20 (12)): the
        # rows that ended NOT_FOUND go last, so they cannot take every slot of
        # every tick and starve the newer intents behind them.
        pending = writer.sweep_order()
    except Exception as exc:                   # noqa: BLE001 - an unreadable queue
        return {"state": "refused", "code": getattr(exc, "code", None)
                or ifc.SCHEMA_REFUSED,
                "detail": "%s: %s" % (type(exc).__name__, str(exc)[:300])}
    chosen = pending[:SETTLE_PER_TICK]
    keys = [one.key for one in chosen if getattr(one, "key", None)]
    if not keys:
        return {"state": "nothing_open", "open": 0}
    # Each intent's object stands where it was written: the bar's own keys (an
    # approval, its withdrawal, the findings check) on the code host, the rest on
    # the tracker. Asking the other adapter is a look-up that can never see the
    # object, and the row would stay open for ever (r16, r17). `adapter_of` is
    # the one place that decides, from the intent's own key before its kind.
    groups = {}
    for one in chosen:
        if not getattr(one, "key", None):
            continue
        groups.setdefault(remote_writes.adapter_of(one), []).append(one.key)
    outcomes = []
    unanswered = []
    for side, adapter in (("code_host", governor.code_host),
                          ("tracker", governor.tracker)):
        subset = groups.get(side) or []
        if not subset:
            continue
        if adapter is None:
            unanswered.extend(subset)
            continue
        try:
            outcomes.extend(writer.reconcile(adapter, keys=subset) or ())
        except Exception as exc:               # noqa: BLE001 - one named refusal
            return {"state": "refused", "keys": subset,
                    "code": getattr(exc, "code", None) or ifc.ADAPTER_UNKNOWN,
                    "detail": "%s: %s" % (type(exc).__name__, str(exc)[:300])}
    settled = []
    for one in outcomes or ():
        intent = getattr(one, "intent", None)
        # the writer's own outcome: `intent` (whose `state` is the row's now),
        # `sent` (did this sweep write anything), `why` (the lookup's answer) and
        # the result row. Reading names the writer does not have (`ok`, `state`,
        # `detail` on the outcome) left every entry blank, and with it the reason
        # a row stayed open — the dead holder's lease, most of the time.
        result = getattr(one, "result", None)
        settled.append({"key": getattr(intent, "key", None),
                        "state": getattr(intent, "state", None),
                        "sent": bool(getattr(one, "sent", False)),
                        "outcome": getattr(result, "outcome", None),
                        # r30: a refusal's own words (the store's code and its
                        # pid list) are what a stuck row is read by; 200 cut
                        # them off, so the room is one line of detail.
                        "reason": str(getattr(one, "why", "") or "")[:800]})
    body = {"state": "swept", "open": len(pending), "tried": len(keys),
            "settled": settled}
    # r25 (6b): a ticket the platform answers under another key has moved. It is
    # paged once -- the condition's own subject is the pair of keys, so a second
    # tick says nothing more -- and nothing is written under the old key (the
    # send itself refuses, the GET having answered the new one).
    import re as _re
    for one in settled:
        moved = _re.search(r"issue (\S+) is now (\S+?)[:,]", one.get("reason") or "")
        if moved is not None:
            import dispatch as _dispatch
            _dispatch.page_condition(
                governor, None, "ticket_moved",
                [("from", moved.group(1)), ("to", moved.group(2))],
                "The ticket %s is now %s: it moved, and nothing is written under "
                "the old key. The intents written on it stay in doubt until the "
                "ledger names the new key." % (moved.group(1), moved.group(2)),
                at)
            continue
        # r31: a settled end that is not ours -- another account moved the ticket
        # to the state our lost write meant's -- is the owner's to hear once; the
        # condition's subject is the pair (ticket, state), so a second tick says
        # nothing more.
        if "nothing of ours was written" in (one.get("reason") or ""):
            import dispatch as _dispatch
            _dispatch.page_condition(
                governor, None, "moved_by_another",
                [("ticket", one.get("key") or "")],
                "Another account moved the ticket to the state this harness's "
                "lost write meant, and nothing of ours was written: the act was "
                "not made, and it is not sent again.", at)
            continue
        # r30: the platform's per-issue limit is final -- nothing is retried, and
        # the owner hears it once (the condition's subject is the ticket)
        if "413:" in (one.get("reason") or "") \
                and "per-issue limit" in (one.get("reason") or ""):
            import dispatch as _dispatch
            _dispatch.page_condition(
                governor, None, "comment_limit", [("ticket", one.get("key") or "")],
                "The platform will take no more on this ticket: its per-issue "
                "limit is reached, so the comment this act needs cannot be "
                "written. Nothing is retried; the owner clears comments on the "
                "ticket and the act is made again.", at)
    if unanswered:
        # an intent whose kind writes elsewhere and no such adapter is
        # configured: named, never quietly left open
        body["unanswered"] = unanswered
    return body


def no_ready_work(board):
    """Is this board one with nothing to start? (BLOCKED or an honest empty board)"""
    if not isinstance(board, dict):
        return False
    return not (board.get("ready") or ())
#: GOV-3's retry limit, as the governor reads it (one classified retry), now
#: lives with the turn end in gov/turns.py: two wakes, then the lane is held
#: and paged once.
