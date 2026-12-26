#!/usr/bin/env python3
"""planner — PLN-2's planner lane: a draft request becomes one generated plan.

PLN-2 (plan line 189): a missing or harness-authored plan is drafted by a
**planner lane** — a worker model from the config, a fresh context, read-only
tools — and challenged by the council, with a round record bound to the digest.
Until this module the governor left a draft request and nobody took it, so the
plan gate refused for ever.

One request, one child, one step per tick. Everything the tick does not wait for
is started the way the merge train starts its child (`gov/stop.start`: suspended,
joined to the kill-on-close job, then resumed), identified by pid **and** creation
time, with a marker in the state root, its stdout and stderr in files of their
own, and a deadline. A kill at any point is repaired by the next tick from the
marker: a child that is gone is collected if it wrote its output, and paged once
if it did not — never started twice.

Phases (each survives a kill, in this order):

  1. **draft** — one planner child writes `<work>/draft.md`. The text is bounded,
     read back, and scanned outbound before it is believed; a hit refuses and
     pages once. The draft becomes a generated plan in `core/plan_home` under its
     own digest (`plan_home.drafted`).
  2. **council** — the council runs as a child in the same way, over the digest,
     at the ticket's tier; its rows are written by the runner alone
     (`council.record_round` refuses any other authority).
  3. **outcome** — a PASS publishes through the existing plan path when the
     project's `data_policy.publish.surfaces` names `plan`, and pages the owner
     otherwise; objections make a second draft with them, up to the tier's round
     cap; NOT CONVERGED pages once with the open findings and the ticket stays
     held.

Through the governor's gates: a held lane, a named incident or a cap with no room
starts nothing this tick, and the planner names which.

Stdlib only, Python 3.10.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from pathlib import Path

import clock
import interfaces as ifc
import outbound_scan
import plan_home
import project_config

INTERFACE = "Planner"
DIR = "planner"
REQUEST_ENTITY = plan_home.DRAFT_REQUEST
FACT_ENTITY = "plan_planner"
DRAFT_NAME = "draft.md"
STDOUT_NAME = "stdout.txt"
STDERR_NAME = "stderr.txt"
CASE_NAME = "case.json"
DRAFT_LIMIT = 60_000
TIER_CAP = {"T0": 0, "T1": 1, "T2": 1, "T3": 2}
DEFAULT_TIER = "T1"
DEFAULT_TIMEOUT_S = 900
PASS = "PASS"


class PlannerRefused(RuntimeError):
    """A step the planner refuses; `code` names why."""

    def __init__(self, code, detail=None):
        self.code = code
        self.detail = detail
        super().__init__("%s: %s" % (code, detail or ""))


def folder(config, ticket):
    state = (config or {}).get("state")
    if not state:
        raise PlannerRefused("state_root_missing", "the config names no state")
    return Path(state) / DIR / ticket


def marker(config, ticket):
    return folder(config, ticket) / "child.json"


def _read(path):
    try:
        return json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def _write(path, body):
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    temporary = target.with_suffix(target.suffix + ".tmp")
    temporary.write_text(json.dumps(body, indent=2, sort_keys=True) + "\n",
                         encoding="utf-8")
    os.replace(str(temporary), str(target))


def _epoch(at=None):
    import datetime
    moment = clock.now(at)
    return datetime.datetime.strptime(moment, "%Y-%m-%dT%H:%M:%SZ").replace(
        tzinfo=datetime.timezone.utc).timestamp()


def _creation(pid):
    try:
        return float(ifc.process_creation_time(int(pid)))
    except Exception:                              # noqa: BLE001 - unknown is unknown
        return None


def alive(state):
    """A child is alive only when its pid **and** creation time both answer."""
    if not isinstance(state, dict) or not state.get("pid"):
        return False
    created = _creation(state["pid"])
    return created is not None and state.get("created") is not None and \
        abs(float(created) - float(state["created"])) < 2.0


def overdue(state, at=None):
    """The child is past the deadline its marker holds, by the store's clock."""
    deadline = state.get("deadline") if isinstance(state, dict) else None
    if not isinstance(deadline, (int, float)) or isinstance(deadline, bool):
        return False
    return _epoch(at) > float(deadline)


def _brief(ticket, request, config, objections, output):
    """One template: the ticket's text, the limits, the output, what not to run."""
    planner = (config or {}).get("planner") or {}
    return "\n".join([
        "# Plan draft for %s" % (ticket,),
        "",
        "Write one plan for the ticket below and nothing else. Your output file",
        "is `%s`; write the plan there, in one markdown document, at most %d"
        % (output, int(planner.get("max_chars") or DRAFT_LIMIT)),
        "characters.",
        "",
        "## The ticket",
        str(request.get("ticket_text") or request.get("ticket_label")
            or "the ticket's own text is in the tracker; you have no access"),
        "",
        "## Limits",
        "- no tests, no git writes, no remote writes, no tracker or code-host call",
        "- read-only tools only; nothing outside the output file",
        "- an objection from the council, if there was one, is below",
        "",
        "## Objections",
        ("\n".join("- %s" % (one,) for one in objections)
         if objections else "- none; this is the first round"),
        "",
        ])


def _start(command, folder_path, at, timeout_s):
    """Start one child the way the train does: suspended, in the job, resumed."""
    import stop
    folder_path = Path(folder_path)
    folder_path.mkdir(parents=True, exist_ok=True)
    out = folder_path / STDOUT_NAME
    err = folder_path / STDERR_NAME
    with open(out, "ab") as out_handle, open(err, "ab") as err_handle:
        process = stop.start(list(command), stdout=out_handle, stderr=err_handle,
                             cwd=str(folder_path.parent))
    return {"pid": process.pid, "created": _creation(process.pid),
            "deadline": _epoch(at) + float(timeout_s), "at": clock.now(at)}


def _command(command, **fields):
    """The argv with its placeholders filled: a literal brace stays a brace."""
    out = []
    for one in command:
        text = str(one)
        for name, value in fields.items():
            text = text.replace("{" + name + "}", str(value))
        out.append(text)
    return out


def _page(governor, ticket, digest, code, detail, at=None):
    import dispatch
    parts = [("ticket", ticket), ("digest", digest or ""), ("code", code)]
    text = ("the planner on %s: %s. The ticket waits for the owner's read; the "
            "request is not worked again until it changes." % (ticket, detail))
    return dispatch.page_condition(governor, None, code, parts, text, at)


def _fact(governor, ticket, state, at=None, **extra):
    store = governor.store()
    conn = store.connection()
    row = conn.execute(
        "SELECT id, payload FROM events WHERE entity_type=? AND entity_id=? "
        "ORDER BY seq DESC LIMIT 1", (REQUEST_ENTITY, ticket)).fetchone()
    request_id = row["id"] if row is not None else ""
    try:
        base = json.loads(row["payload"] or "{}").get("base_version", "")             if row is not None else ""
    except ValueError:
        base = ""
    body = dict({"ticket_key": ticket, "state": state,
                 "request_id": request_id, "base_version": base}, **extra)
    with store.unit(conn):
        revision = store.current_revision(conn, FACT_ENTITY, ticket)
        store.append(conn, ifc.Event(
            event_id="%s:%s:%d" % (FACT_ENTITY, ticket, revision + 1),
            kind="decision", entity_type=FACT_ENTITY, entity_id=ticket,
            at=clock.now(at), ticket_key=ticket, payload=body), revision)


def _finished(conn, ticket):
    row = conn.execute(
        "SELECT payload FROM events WHERE entity_type=? AND entity_id=? "
        "ORDER BY seq DESC LIMIT 1", (FACT_ENTITY, ticket)).fetchone()
    if row is None:
        return None
    try:
        return json.loads(row["payload"] or "{}")
    except ValueError:
        return None


def requests(conn):
    """The newest draft request per ticket, with the event that made it.

    The event id and the base version are the request's own identity: a finished
    request is not worked again unless one of them moved (a new request, or one
    over a home that changed since).
    """
    out = {}
    for row in conn.execute(
            "SELECT id, entity_id, payload, at FROM events WHERE entity_type=? "
            "ORDER BY seq", (REQUEST_ENTITY,)):
        try:
            body = json.loads(row["payload"] or "{}")
        except ValueError:
            body = {}
        out[row["entity_id"]] = {"id": row["id"], "at": row["at"],
                                  "payload": body}
    return out


def _gated(governor, target, report):
    """The governor's own gates, as the tick already read them: hold, incident, cap."""
    for one in (report.hold or {}).get("held") or ():
        if str(one.get("lane")) == str(target.lane):
            return "planner_held", "the lane is held (%s)" % (one.get("why"),)
    for one in (report.dispatch or {}).get("refused") or ():
        if one.get("target") == target.key and one.get("code") == "lane_blocked":
            return "planner_blocked", "the lane has an open incident"
    cap = report.cap or {}
    if cap.get("state") in ("refused", "over"):
        return "planner_no_room", "the cap has no room (%s)" % (cap.get("code"),)
    return None


def run(governor, report, at=None):
    """One step for every request that is not finished; never two children."""
    config = governor.config
    planner = config.get("planner") or {}
    command = planner.get("command")
    timeout_s = float(planner.get("timeout_s") or DEFAULT_TIMEOUT_S)
    conn = governor.store().connection()
    worked = []
    if not command:
        return {"state": "not_configured", "worked": worked}
    by_key = {one.key: one for one in governor.targets() or ()} \
        if callable(getattr(governor, "targets", None)) else {}
    for ticket, entry in sorted(requests(conn).items()):
        request = entry["payload"]
        done = _finished(conn, ticket)
        if done is not None and done.get("state") in ("published", "paged",
                                                      "refused", "held"):
            if (done.get("request_id") == entry["id"]
                    and done.get("base_version")
                    == (request.get("base_version") or "")):
                continue          # the same request: done is done
            # the request changed: worked once more, from the start
            os.unlink(marker(governor.config, ticket))                 if marker(governor.config, ticket).is_file() else None
        target = by_key.get(ticket) or _find(governor, ticket)
        if target is None:
            worked.append({"ticket": ticket, "state": "no_target"})
            continue
        gate = _gated(governor, target, report)
        if gate is not None:
            worked.append({"ticket": ticket, "state": gate[0], "why": gate[1]})
            continue
        try:
            worked.append(_advance(governor, target, request, command, timeout_s,
                                   planner, at))
        except PlannerRefused as exc:
            worked.append({"ticket": ticket, "state": "refused",
                           "code": exc.code, "detail": exc.detail})
        except Exception as exc:                   # noqa: BLE001 - one request, named
            worked.append({"ticket": ticket, "state": "refused",
                           "code": getattr(exc, "code", "planner_error"),
                           "detail": "%s: %s" % (type(exc).__name__,
                                                    str(exc)[:300])})
    return {"state": "worked", "worked": worked}


def _find(governor, ticket):
    import targets as targets_module
    for document in getattr(governor, "targets", ()) or ():
        try:
            one = targets_module.read(document)
        except targets_module.TargetRefused:
            continue
        if one.tracker_ticket == ticket:
            return one
    return None


def tier_of(governor, ticket, request, planner):
    """The ticket's tier at admission (COU-1), never a default.

    The planner drafts at the tier the *admission* gave the ticket: the project
    names the declaration (planner.declarations[ticket]: a declared tier and its
    declaration), or the draft request carries one. A ticket with neither is
    not drafted — one page says so, because a plan judged at the wrong tier is a
    council nobody can trust.
    """
    import tier as tier_module
    entry = (planner.get("declarations") or {}).get(ticket)
    if isinstance(entry, dict) and entry.get("declared"):
        declaration = entry.get("declaration") or {}
        try:
            answer = tier_module.admission(entry["declared"], declaration)
        except tier_module.TierRefused as exc:
            return None, getattr(exc, "code", "tier_invalid")
        got = answer.get("tier") if isinstance(answer, dict) else None
        return (got, None) if isinstance(got, str) and got else (
            None, "tier_invalid")
    carried = (request or {}).get("tier")
    if isinstance(carried, str) and carried in TIER_CAP:
        return carried, None
    return None, "planner_tier_unknown"


def _advance(governor, target, request, command, timeout_s, planner, at):
    ticket = target.tracker_ticket
    state = _read(marker(governor.config, ticket)) or {"phase": "draft",
                                                       "rounds": 0}
    if not state.get("tier"):
        got, why = tier_of(governor, ticket, request, planner)
        if got is None:
            _page(governor, ticket, "", why,
                  "the ticket has no admission tier, so no planner drafts it", at)
            _fact(governor, ticket, "paged", at, code=why)
            _write(marker(governor.config, ticket),
                   dict(state, phase="done", pid=None, created=None))
            return {"ticket": ticket, "state": "paged", "code": why}
        state["tier"] = got
    phase = state.get("phase") or "draft"
    if phase == "draft":
        return _draft(governor, target, request, command, timeout_s, planner,
                      state, at)
    if phase == "council":
        return _council(governor, target, state, planner, at)
    return _outcome(governor, target, state, planner, at)


def round_folder(config, ticket, round_no):
    """One folder per round: a second child cannot read the first one's draft."""
    return folder(config, ticket) / ("round-%d" % int(round_no))


def _draft(governor, target, request, command, timeout_s, planner, state, at):
    ticket = target.tracker_ticket
    path = marker(governor.config, ticket)
    work = round_folder(governor.config, ticket, state.get("rounds") or 0)
    if state.get("pid") is None:
        work.mkdir(parents=True, exist_ok=True)
        output = work / DRAFT_NAME
        brief = _brief(ticket, request, governor.config,
                       state.get("objections") or (), output)
        (work / "brief.md").write_text(brief, encoding="utf-8", newline="\n")
        bounds = [str(work / "brief.md"), str(output)]
        started = _start(_command(command, brief=str(work / "brief.md"),
                                  output=str(output), ticket=ticket),
                         work, at, timeout_s)
        state.update(started, output=str(output), rounds=int(state.get("rounds") or 0))
        _write(path, state)
        return {"ticket": ticket, "state": "draft_started", "pid": started["pid"]}
    if alive(state):
        if not overdue(state, at):
            return {"ticket": ticket, "state": "draft_running",
                    "pid": state["pid"]}
        _page(governor, ticket, "", "planner_child_overdue",
              "the planner child pid %s (created %s) passed its deadline"
              % (state["pid"], state.get("created")), at)
        _fact(governor, ticket, "paged", at, code="planner_child_overdue",
              pid=state["pid"], created=state.get("created"))
        _write(path, dict(state, phase="done", pid=None, created=None))
        return {"ticket": ticket, "state": "paged",
                "code": "planner_child_overdue"}
    if state.get("created") is None:
        # an unreadable identity is not a live child and not a finished one
        _write(path, dict(state, pid=None, created=None))
        return {"ticket": ticket, "state": "draft_identity_unknown"}
    output = Path(state["output"])
    text = ""
    if output.is_file():
        try:
            text = output.read_text(encoding="utf-8-sig")
        except (OSError, UnicodeError):
            text = ""
    if not text.strip():
        _page(governor, ticket, "", "planner_no_draft",
              "the planner child ended and wrote no draft", at)
        _fact(governor, ticket, "paged", at, code="planner_no_draft")
        _write(path, dict(state, phase="done", pid=None, created=None))
        return {"ticket": ticket, "state": "paged", "code": "planner_no_draft"}
    limit = int(planner.get("max_chars") or DRAFT_LIMIT)
    if len(text) > limit:
        _page(governor, ticket, plan_home.digest_of(text[:limit]),
              "planner_draft_too_long",
              "the draft is %d characters, over the %d limit" % (len(text), limit),
              at)
        _fact(governor, ticket, "paged", at, code="planner_draft_too_long")
        _write(path, dict(state, phase="done", pid=None, created=None))
        return {"ticket": ticket, "state": "paged",
                "code": "planner_draft_too_long"}
    digest = plan_home.digest_of(text)
    policy = (governor.config.get("project") or {}).get("data_policy")
    if not isinstance(policy, dict) or not policy:
        # no policy is no scan, and no scan is no draft: a project that has not
        # said what may leave it does not get a plan out of this lane
        _page(governor, ticket, digest, "planner_no_scan",
              "the project has no data_policy, so the draft cannot be scanned",
              at)
        _fact(governor, ticket, "refused", at, code="planner_no_scan",
              digest=digest)
        _write(path, dict(state, phase="done", pid=None, created=None))
        return {"ticket": ticket, "state": "refused", "code": "planner_no_scan"}
    try:
        outbound_scan.require_allowed(
            "write", "plan draft %s" % (ticket,), body=text, policy=policy)
    except outbound_scan.OutboundRefused as exc:
        # the scan's own reason, never the text it found
        _page(governor, ticket, digest, "planner_draft_refused",
              "the draft is not allowed to leave: %s" % (exc.reason,), at)
        _fact(governor, ticket, "refused", at, code="planner_draft_refused",
              digest=digest)
        _write(path, dict(state, phase="done", pid=None, created=None))
        return {"ticket": ticket, "state": "refused",
                "code": "planner_draft_refused"}
    home = ((governor.config.get("project") or {}).get("plan_home")
            or {"kind": "comment"})
    made = plan_home.drafted(governor.store(), governor.store().connection(),
                             ticket, text, home,
                             request.get("base_version") or "",
                             at=clock.now(at))
    state.update(phase="council", pid=None, created=None, digest=digest,
                 plan_id=(made or {}).get("plan_id") if isinstance(made, dict)
                 else None)
    _write(path, state)
    return {"ticket": ticket, "state": "drafted", "digest": digest}


def _council(governor, target, state, planner, at):
    ticket = target.tracker_ticket
    path = marker(governor.config, ticket)
    work = round_folder(governor.config, ticket, state.get("rounds") or 0)
    digest = state.get("digest")
    if state.get("pid") is None:
        work.mkdir(parents=True, exist_ok=True)
        case = dict(planner.get("council_case") or {})
        (work / CASE_NAME).write_text(json.dumps(case, indent=2, sort_keys=True)
                                      + "\n", encoding="utf-8")
        command = planner.get("council_command")
        if not command:
            _page(governor, ticket, digest, "planner_council_not_configured",
                  "no council command is configured for this project", at)
            _fact(governor, ticket, "paged", at,
                  code="planner_council_not_configured")
            _write(path, dict(state, phase="done", pid=None, created=None))
            return {"ticket": ticket, "state": "paged",
                    "code": "planner_council_not_configured"}
        started = _start(_command(command, case=str(work / CASE_NAME),
                                  ticket=ticket, digest=digest or "",
                                  db=str(governor.config.get("db") or "")),
                         work, at,
                         float(planner.get("council_timeout_s")
                               or DEFAULT_TIMEOUT_S))
        state.update(started)
        _write(path, state)
        return {"ticket": ticket, "state": "council_started",
                "pid": started["pid"]}
    if alive(state):
        if not overdue(state, at):
            return {"ticket": ticket, "state": "council_running",
                    "pid": state["pid"]}
        _page(governor, ticket, state.get("digest") or "",
              "planner_council_overdue",
              "the council child pid %s (created %s) passed its deadline"
              % (state["pid"], state.get("created")), at)
        _fact(governor, ticket, "paged", at, code="planner_council_overdue",
              pid=state["pid"], created=state.get("created"))
        _write(path, dict(state, phase="done", pid=None, created=None))
        return {"ticket": ticket, "state": "paged",
                "code": "planner_council_overdue"}
    state.update(phase="outcome", pid=None, created=None)
    _write(path, state)
    return {"ticket": ticket, "state": "council_done"}


def _rounds(conn, plan_id, digest):
    return conn.execute(
        "SELECT * FROM plan_rounds WHERE plan_id=? AND artifact_hash=? "
        "ORDER BY round_no", (plan_id, digest)).fetchall()


def _outcome(governor, target, state, planner, at):
    ticket = target.tracker_ticket
    path = marker(governor.config, ticket)
    conn = governor.store().connection()
    digest = state.get("digest")
    plan_id = state.get("plan_id")
    rows = _rounds(conn, plan_id, digest) if plan_id else []
    if not rows:
        _page(governor, ticket, digest, "planner_council_missing",
              "the council wrote no round for this draft", at)
        _fact(governor, ticket, "paged", at, code="planner_council_missing")
        _write(path, dict(state, phase="done", pid=None, created=None))
        return {"ticket": ticket, "state": "paged",
                "code": "planner_council_missing"}
    last = rows[-1]
    verdict = last["verdict"]
    if verdict == PASS:
        return _publish(governor, target, state, planner, at, digest)
    if verdict == "NOT CONVERGED":
        findings = _findings(governor.config, ticket)
        _page(governor, ticket, digest, "planner_not_converged",
              "the council did not converge; open findings: %s"
              % (", ".join(findings) or "none named"), at)
        _fact(governor, ticket, "held", at, code="planner_not_converged",
              digest=digest, findings=findings)
        _write(path, dict(state, phase="done", pid=None, created=None))
        return {"ticket": ticket, "state": "held",
                "code": "planner_not_converged"}
    # objections: another draft with them, inside the tier's cap
    tier = state.get("tier") or "T1"
    cap = int(TIER_CAP.get(tier, 1))
    rounds = int(state.get("rounds") or 0) + 1
    if rounds > cap:
        _page(governor, ticket, digest, "planner_round_cap",
              "the council objected %d time(s); the %s cap is %d"
              % (rounds - 1, tier, cap), at)
        _fact(governor, ticket, "held", at, code="planner_round_cap",
              digest=digest)
        _write(path, dict(state, phase="done", pid=None, created=None))
        return {"ticket": ticket, "state": "held", "code": "planner_round_cap"}
    objections = _findings(governor.config, ticket) or [verdict]
    _write(path, dict(state, phase="draft", pid=None, created=None,
                      rounds=rounds, objections=objections))
    return {"ticket": ticket, "state": "redraft", "rounds": rounds}


def _publish(governor, target, state, planner, at, digest):
    ticket = target.tracker_ticket
    path = marker(governor.config, ticket)
    project = governor.config.get("project") or {}
    allowed = bool((project.get("publish") or {}).get("auto_publish_generated"))
    if not allowed:
        _page(governor, ticket, digest, "planner_pass_not_publishable",
              "the council passed and the project does not set "
              "publish.auto_publish_generated: the owner publishes it", at)
        _fact(governor, ticket, "paged", at, code="planner_pass_not_publishable",
              digest=digest)
        _write(path, dict(state, phase="done", pid=None, created=None))
        return {"ticket": ticket, "state": "paged",
                "code": "planner_pass_not_publishable"}
    import plan_publish
    body = (round_folder(governor.config, ticket,
                         state.get("rounds") or 0) / DRAFT_NAME).read_text(
        encoding="utf-8-sig")
    try:
        answer = plan_publish.publish(
            governor.tracker, governor.store(), ticket, body, project,
            lane=target.lane,
            base_version=(state.get("base_version")
                          or (request_base(governor, ticket))),
            generated=True)
    except Exception as exc:                    # noqa: BLE001 - the path's refusal
        _page(governor, ticket, digest, "planner_publish_refused",
              "the publish path refused: %s: %s"
              % (getattr(exc, "code", type(exc).__name__),
                 str(getattr(exc, "detail", "") or exc)[:300]), at)
        _fact(governor, ticket, "paged", at, code="planner_publish_refused",
              digest=digest)
        _write(path, dict(state, phase="done", pid=None, created=None))
        return {"ticket": ticket, "state": "paged",
                "code": "planner_publish_refused"}
    _fact(governor, ticket, "published", at, digest=digest,
          answer=(answer if isinstance(answer, dict) else {}))
    _write(path, dict(state, phase="done", pid=None, created=None))
    return {"ticket": ticket, "state": "published", "digest": digest}


def request_base(governor, ticket):
    """The home version the draft was made from: the empty view's when none."""
    try:
        raw = governor.tracker.read_plan(ticket)
    except Exception:                              # noqa: BLE001 - no plan is 
        return ""
    return str(getattr(raw, "version", "") or "")


def _findings(config, ticket):
    """The open findings the council's own record names, by id."""
    return list(((config.get("planner") or {}).get("findings") or {}).get(
        ticket) or ())
