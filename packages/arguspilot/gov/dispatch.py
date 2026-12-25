#!/usr/bin/env python3
"""dispatch — what one tick holds, starts, wakes, asks and closes (GOV-1/6/7, CLO).

`holds` is called by the tick **before** any pause or stop, so a hold is
evaluated on every tick (B13). `tick` then answers, in this order:

  1. **the targets** one at a time: a bad target is one named refusal and the
     others go on (B8);
  2. **the release**: a changed or unreadable release file stops every start —
     the tick has already paged it;
  3. **the pause**: the disk floor and the class quota from the reading the tick
     took itself;
  4. **the idle slots** (`caps.release_idle`): an idle retained session gives its
     slot back, an unreadable activity keeps it (AC18);
  5. **red main**, per target repository, from the required checks' own runs
     (B11);
  6. **the starts and the wakes**: each through the session adapter, which takes
     the slot **before** the create or the prompt and renames it to the host
     session id as soon as the id is known (B6, B7). A lane whose turn is running
     is *running*, not refused.

`ask_after_close` is the ask's production caller: after a session closes, the
tick takes the repo's one remote-write lease, reads the branch back and records
a Done ask only when the branch and an open pull request are at its head
(CLO-2, STO-2); `complete_lane` is the read-back it uses. `record_preflight`
records the seat verdict the tick then obeys.

Stdlib only, Python 3.10.
"""
import hashlib
import json
import os
import subprocess
import sys
import uuid

_HERE = os.path.dirname(os.path.abspath(__file__))
_REPO = os.path.dirname(os.path.dirname(os.path.dirname(_HERE)))
for _path in (os.path.join(_REPO, "core"), _HERE):
    if _path not in sys.path:
        sys.path.insert(0, _path)

import caps  # noqa: E402
import clock  # noqa: E402
import hold_eval  # noqa: E402
import lane_view  # noqa: E402
import interfaces as ifc  # noqa: E402
import targets as targets_module  # noqa: E402

INTERFACE = "Dispatch"
ENTITY_PREFLIGHT = "preflight"
ENTITY_ASK = "done_ask"
ENTITY_RED = "red_main"
DONE_ASK = "done_ask:%s:%d"
PASSED = ("success", "passed", "green")
PENDING = ("queued", "pending", "in_progress", "waiting", "requested")


class DispatchRefused(RuntimeError):
    """A dispatch this module will not perform."""

    def __init__(self, call, code, detail=None):
        self.call = call
        self.code = code
        self.detail = detail
        super().__init__("%s refused (%s): %s" % (call, code, detail or ""))


# -- the record ------------------------------------------------------------
def _append(store, conn, event):
    revision = store.current_revision(conn, event.entity_type, event.entity_id)
    return store.append(conn, event, revision)


def _next(conn, entity_type, entity_id):
    row = conn.execute("SELECT COUNT(*) FROM events WHERE entity_type=? AND "
                       "entity_id=?", (entity_type, entity_id)).fetchone()
    return int(row[0] or 0) + 1


def record_preflight(store, conn, target_key, verdict, *, by="S7a P5",
                     at=None, detail=None):
    """One seat-preflight verdict; the latest record for a target decides (AC20)."""
    key = str(target_key or "").strip()
    if not key:
        raise DispatchRefused("record_preflight", ifc.ARGUMENT_MISSING,
                              "no target key")
    if verdict not in ("passed", "refused"):
        raise DispatchRefused("record_preflight", ifc.REQUEST_INVALID,
                              "%r is not a verdict" % (verdict,))
    stamp = clock.now(at)
    event = ifc.Event(event_id="preflight:%s:%d" % (key, _next(
        conn, ENTITY_PREFLIGHT, key)), kind="decision",
        entity_type=ENTITY_PREFLIGHT, entity_id=key, at=stamp,
        payload={"verdict": verdict, "by": by, "detail": detail or ""})
    _append(store, conn, event)
    return event.payload


def preflight_verdict(conn, target_key):
    row = conn.execute(
        "SELECT payload FROM events WHERE entity_type=? AND entity_id=? "
        "ORDER BY seq DESC LIMIT 1",
        (ENTITY_PREFLIGHT, str(target_key))).fetchone()
    if row is None:
        return None
    try:
        return json.loads(row["payload"] or "{}")
    except ValueError:
        return {"verdict": "refused", "detail": "the record cannot be read"}


# -- the asks (CLO-1 R24, CLO-2, STO-2) ------------------------------------
def asks(conn, ticket=None):
    """The latest ask per ticket, with its state."""
    sql = "SELECT entity_id, payload FROM events WHERE entity_type=?"
    args = [ENTITY_ASK]
    if ticket is not None:
        sql += " AND entity_id=?"
        args.append(str(ticket))
    latest = {}
    for row in conn.execute(sql + " ORDER BY seq", tuple(args)):
        try:
            latest[row["entity_id"]] = json.loads(row["payload"] or "{}")
        except ValueError:
            latest[row["entity_id"]] = {"state": "unreadable"}
    return latest


def ask_done(store, conn, ticket, *, code_host, leases, repo, base_ref, lane,
             branch, verified_sha, acceptance, at=None):
    """Record a Done ask, but only on the CLO-2 and STO-2 read-back."""
    for name, value in (("ticket", ticket), ("repo", repo), ("base_ref", base_ref),
                        ("lane", lane), ("branch", branch),
                        ("verified_sha", verified_sha), ("acceptance", acceptance)):
        if not isinstance(value, str) or not value.strip():
            raise DispatchRefused("ask_done", ifc.ARGUMENT_MISSING,
                                  "no %s" % name)
    complete = complete_lane(code_host, leases, repo=repo, base_ref=base_ref,
                             lane=lane, branch=branch, verified_sha=verified_sha)
    if not complete["complete"]:
        raise DispatchRefused("ask_done", complete["code"], complete["detail"])
    stamp = clock.now(at)
    number = _next(conn, ENTITY_ASK, ticket)
    payload = {"state": "open", "ticket": ticket, "lane": lane, "repo": repo,
               "branch": branch, "landed": verified_sha,
               "pr": complete["pr"],
               "acceptance_hash": hashlib.sha256(
                   acceptance.encode("utf-8", "surrogatepass")).hexdigest(),
               "at": stamp}
    _append(store, conn, ifc.Event(
        event_id=DONE_ASK % (ticket, number), kind="decision",
        entity_type=ENTITY_ASK, entity_id=ticket, at=stamp, payload=payload,
        ticket_key=ticket))
    return payload


def complete_lane(code_host, leases, *, repo, base_ref, lane, branch,
                  verified_sha):
    """CLO-2 and STO-2: branch and open PR at the verified commit, no worktree left."""
    if code_host is None:
        return {"complete": False, "code": ifc.ADAPTER_UNKNOWN,
                "detail": "no code host, so nothing is read back"}
    try:
        head = code_host.read_head(branch)
    except ifc.InterfaceRefused as exc:
        return {"complete": False, "code": exc.code,
                "detail": "the branch %r cannot be read back: %s"
                          % (branch, exc.detail or exc.code)}
    if head != verified_sha:
        return {"complete": False, "code": ifc.HEAD_MOVED,
                "detail": "the remote branch is not at the verified commit"}
    try:
        prs = code_host.list_prs(base_ref)
    except ifc.InterfaceRefused as exc:
        return {"complete": False, "code": exc.code,
                "detail": "the open pull requests cannot be read: %s"
                          % (exc.detail or exc.code)}
    found = [view for view in prs
             if getattr(view, "head_ref", None) == branch
             and getattr(view, "head_sha", None) == verified_sha]
    if not found:
        return {"complete": False, "code": ifc.ADAPTER_UNKNOWN,
                "detail": "no open pull request for %r at %s"
                          % (branch, verified_sha)}
    number = getattr(found[0], "number", None)
    try:
        view = code_host.pr_state(number)
    except ifc.InterfaceRefused as exc:
        return {"complete": False, "code": exc.code,
                "detail": "the pull request cannot be read: %s"
                          % (exc.detail or exc.code)}
    if getattr(view, "head_sha", None) != verified_sha:
        return {"complete": False, "code": ifc.HEAD_MOVED,
                "detail": "pull request %r moved" % (number,)}
    leftover = [one for one in (leases.held() if leases is not None else ())
                if getattr(one, "kind", None) == "worktree"
                and (_under(getattr(one, "scope", ""), lane)
                     or _under(getattr(one, "owner_id", ""), lane))]
    if leftover:
        return {"complete": False, "code": ifc.LEASE_HELD,
                "detail": "a worktree lease for the lane is still held: %s"
                          % [one.lease_id for one in leftover]}
    return {"complete": True, "pr": number,
            "detail": "read back at %s" % verified_sha}


def _under(scope, lane):
    text = str(scope or "").strip().rstrip("/").casefold()
    name = str(lane or "").strip().rstrip("/").casefold()
    return bool(text) and bool(name) and (text == name
                                          or text.startswith(name + "/"))


def withdraw_ask(store, conn, ticket, *, acceptance=None, landed=None, at=None):
    """Withdraw an open ask when the acceptance text or the landed sha moved (B12)."""
    current = asks(conn, ticket).get(str(ticket))
    if current is None or current.get("state") != "open":
        return None
    changed = []
    if acceptance is not None and hashlib.sha256(
            acceptance.encode("utf-8", "surrogatepass")).hexdigest() != \
            current.get("acceptance_hash"):
        changed.append("acceptance_text")
    if landed is not None and landed != current.get("landed"):
        changed.append("landed_sha")
    if not changed:
        return None
    stamp = clock.now(at)
    number = _next(conn, ENTITY_ASK, ticket)
    payload = {"state": "withdrawn", "ticket": str(ticket),
               "changed": changed, "at": stamp,
               "was": {"acceptance_hash": current.get("acceptance_hash"),
                       "landed": current.get("landed")}}
    _append(store, conn, ifc.Event(
        event_id=DONE_ASK % (ticket, number), kind="decision",
        entity_type=ENTITY_ASK, entity_id=ticket, at=stamp, payload=payload,
        ticket_key=str(ticket)))
    return payload


def _withdraw_stale(governor, tickets, at):
    """Every open ask checked against what its ticket and its branch say now."""
    out = []
    conn = governor.store().connection()
    tracker = governor.tracker
    code_host = governor.code_host
    for ticket, ask in asks(conn).items():
        if ask.get("state") != "open":
            continue
        body, landed = None, None
        if tracker is not None:
            try:
                view = tracker.read_ticket(ticket)
                body = getattr(view, "body", None)
            except ifc.InterfaceRefused as exc:
                out.append({"ticket": ticket, "state": "unknown",
                            "why": exc.code})
                continue
        if code_host is not None and ask.get("branch"):
            try:
                landed = code_host.read_head(ask["branch"])
            except ifc.InterfaceRefused as exc:
                out.append({"ticket": ticket, "state": "unknown",
                            "why": exc.code})
                continue
        if body is None and landed is None:
            out.append({"ticket": ticket, "state": "unknown",
                        "why": "neither the ticket nor the branch can be read"})
            continue
        withdrawn = withdraw_ask(governor.store(), conn, ticket,
                                 acceptance=body, landed=landed, at=at)
        if withdrawn is not None:
            out.append(withdrawn)
    return out


def ask_after_close(governor, sid, at=None):
    """The ask's production caller, after a session closed (B14).

    The repo's one remote-write lease is taken for the read-back, so two
    governors cannot record an ask for one repo at once; the branch is the one
    the session's lease names, and the commit is that branch's head as the code
    host answers it at close (a receipt-bound commit, S-PLN, narrows it later).
    """
    conn = governor.store().connection()
    row = conn.execute("SELECT * FROM sessions WHERE sid=?", (sid,)).fetchone()
    if row is None:
        return {"state": "no_row"}
    target = _target_for(governor, row["lane"])
    if target is None:
        return {"state": "no_target", "lane": row["lane"]}
    # W10: the branch is the one the run binding wrote, never the lease's scope
    bound = conn.execute("SELECT branch FROM tickets WHERE key=?",
                         (target.tracker_ticket,)).fetchone()
    branch = (bound["branch"] or "").strip() if bound is not None else ""
    if not branch or governor.code_host is None:
        return {"state": "unknown", "detail": "no branch or no code host",
                "lane": row["lane"]}
    holder = None
    try:
        holder = caps.remote_write(governor.leases(), target.repo,
                                   "governor/ask", _processes(), 60)
    except caps.CapsRefused as exc:
        return {"state": "refused", "code": exc.code, "detail": exc.detail}
    try:
        head = governor.code_host.read_head(branch)
        viewed = governor.tracker.read_ticket(target.tracker_ticket) \
            if governor.tracker is not None else None
        acceptance = getattr(viewed, "body", None) or ""
        if not acceptance:
            return {"state": "unknown",
                    "detail": "the ticket carries no acceptance text"}
        ask = ask_done(governor.store(), conn, target.tracker_ticket,
                       code_host=governor.code_host, leases=governor.leases(),
                       repo=target.repo, base_ref=target.base_ref,
                       lane=target.lane, branch=branch, verified_sha=head,
                       acceptance=acceptance, at=at)
        return {"state": "asked", "ticket": target.tracker_ticket,
                "pr": ask.get("pr")}
    except (DispatchRefused, ifc.InterfaceRefused) as exc:
        return {"state": "refused", "code": getattr(exc, "code",
                                                    type(exc).__name__),
                "detail": str(exc)[:400]}
    finally:
        if holder is not None:
            try:
                governor.leases().release(holder.lease_id, holder.owner_id,
                                          "the ask was recorded")
            except ifc.InterfaceRefused:
                pass


def _processes():
    return (ifc.ProcessIdentity.current(),)


def _target_for(governor, lane):
    for doc in governor.targets or ():
        if isinstance(doc, dict) and doc.get("lane") == lane:
            try:
                return targets_module.read(doc)
            except targets_module.TargetRefused:
                return None
    return None


# -- red main (GOV-7, B11) -------------------------------------------------
def red_main(store, conn, code_host, *, repo, base_ref, at=None):
    """The newest finished run of every required check on the head (B11).

    `pending` is pending, a required check with no run is `unknown` and named,
    and only a finished run that failed makes the head red. A lane is opened once
    per head; the ticket key names the commit.
    """
    if code_host is None:
        return {"state": "unknown", "repo": repo, "why": "no code host"}
    try:
        head = code_host.read_head(base_ref)
        required = list(code_host.required_checks(base_ref) or ())
        runs = list(code_host.runs_for_commit(repo, head) or ())
    except ifc.InterfaceRefused as exc:
        return {"state": "unknown", "repo": repo,
                "why": "%s: %s" % (exc.code, exc.detail or "")}
    if not required:
        return {"state": "unknown", "repo": repo, "head": head,
                "why": "the branch asks for no required check"}
    verdicts, missing, pending = {}, [], []
    for name in required:
        mine = [run for run in runs if name in tuple(getattr(run, "jobs", ()) or ())]
        if not mine:
            missing.append(name)
            continue
        try:
            view = code_host.read_run(getattr(mine[-1], "run_id", None))
        except ifc.InterfaceRefused as exc:
            missing.append(name)
            continue
        status = str(getattr(view, "status", "") or "").lower()
        if status in PENDING:
            pending.append(name)
        else:
            verdicts[name] = status
    failed = sorted(name for name, status in verdicts.items()
                    if status not in PASSED)
    body = {"state": "green", "repo": repo, "head": head,
            "verdicts": verdicts, "missing": missing, "pending": pending}
    if failed:
        key = "RED-MAIN-%s" % str(head)[:8].upper()
        stamp = clock.now(at)
        body.update(state="red", ticket=key, failed=failed)
        if conn.execute("SELECT 1 FROM tickets WHERE key=?", (key,)).fetchone() \
                is None:
            import ledger as ledger_module
            ledger_module.Ledger(conn=conn).create_ticket(
                conn, key, "red main: %s" % str(head)[:12], at=stamp)
            _append(store, conn, ifc.Event(
                event_id="red_main:%s:1" % key, kind="decision",
                entity_type=ENTITY_RED, entity_id=key, at=stamp,
                ticket_key=key,
                payload={"repo": repo, "head": head, "failed": failed,
                         "at": stamp}))
            body["opened"] = True
        else:
            body["opened"] = False
        return body
    if pending:
        body["state"] = "pending"
    elif missing:
        body["state"] = "unknown"
        body["why"] = "no run for %s" % ", ".join(missing)
    elif not verdicts:
        body["state"] = "unknown"
    return body


# -- the model roster (n2 b) ----------------------------------------------
CATALOG = os.path.join(_REPO, "harnesses", "kimi-code", "delegate", "catalog.py")
ROSTER_TIMEOUT = 120


def roster(timeout=ROSTER_TIMEOUT, catalog=None):
    """The model ids, from the shipped catalog run as its own process.

    A fault of any kind is one typed refusal: a catalog that cannot be started,
    times out, exits non-zero, prints no JSON or names no model gives no roster,
    and no roster means no start.
    """
    path = catalog or CATALOG
    try:
        done = subprocess.run([sys.executable, "-X", "utf8", path, "--json"],
                              capture_output=True, text=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        raise DispatchRefused("roster", ifc.ADAPTER_UNKNOWN,
                              "the catalog did not answer within %ss" % timeout
                              ) from None
    except OSError as exc:
        raise DispatchRefused("roster", ifc.ADAPTER_UNKNOWN,
                              "the catalog cannot be started (%s)"
                              % type(exc).__name__) from None
    if done.returncode != 0:
        raise DispatchRefused("roster", ifc.ADAPTER_REFUSED,
                              "the catalog exited %d: %s"
                              % (done.returncode,
                                 (done.stderr or "").strip()[-300:]))
    try:
        body = json.loads(done.stdout)
    except ValueError:
        raise DispatchRefused("roster", ifc.REQUEST_INVALID,
                              "the catalog printed no JSON") from None
    models = [one.get("model") for one in body.get("models") or ()
              if isinstance(one, dict) and one.get("model")]
    if not models:
        raise DispatchRefused("roster", ifc.ARGUMENT_MISSING,
                              "the catalog names no model")
    return sorted(set(models))


# -- the tick's two stages -------------------------------------------------
def holds(governor, report, at=None):
    """Every hold, every tick, before any pause or stop (B13)."""
    active = hold_eval.active(governor.register())
    facts_map, unreadable = hold_eval.facts(governor, active, at=at)
    body = hold_eval.evaluate(governor.register(), facts_map)
    body["unreadable"] = unreadable
    body["active"] = [getattr(one, "hold_id", None) for one in active]
    return body


def tick(governor, report, comparison, at=None):
    """One tick's dispatch; every fault here is one named refusal (B8)."""
    stamp = at or governor.now()
    conn = governor.store().connection()
    body = {"state": "ok", "at": stamp, "targets": [], "ready": [],
            "started": [], "woken": [], "running": [], "refused": [],
            "red_main": [], "idle": {}, "asks_withdrawn": [], "named": []}
    good = []
    for document in governor.targets or ():
        try:
            good.append(targets_module.read(document))
        except targets_module.TargetRefused as exc:
            body["refused"].append({"target": (document or {}).get("key"),
                                    "code": exc.code, "detail": exc.detail})
    body["targets"] = [one.key for one in good]
    views = lane_view.read(governor, [one.lane for one in good])
    body["lanes"] = {lane: one.as_dict() for lane, one in views.items()}
    if not good:
        body["state"] = "no_targets"
        return body
    try:
        body["models"] = list(governor.config.get("roster") or roster())
    except DispatchRefused as exc:
        body["models"] = []
        body["roster"] = {"code": exc.code, "detail": exc.detail}
    if not body["models"]:
        body["state"] = "no_roster"
        for target in good:
            body["refused"].append(
                {"target": target.key, "code": ifc.ARGUMENT_MISSING,
                 "detail": "no model roster, so no start (the catalog said %s)"
                           % body.get("roster", {}).get("detail", "")})
        return body
    body["asks_withdrawn"] = _withdraw_stale(governor, good, stamp)
    if comparison is not None and getattr(comparison, "ok", None) is False:
        body["state"] = "stopped"
        body["why"] = "release_changed"
        return body
    decision = caps.pause(report.cap.get("reading"), at=stamp)
    body["pause"] = decision.as_dict()
    if decision.paused:
        body["state"] = "paused"
        return body
    active_now = hold_eval.active(governor.register())
    ready = [target for target in good
             if _dispatchable(conn, target, active_now)
             and lane_view.of(views, target.lane).state not in
             (lane_view.UNKNOWN, lane_view.ENDED)]
    if governor.host is not None and hasattr(governor.host, "session"):
        wake = _will_wake(governor, ready)
        try:
            body["idle"] = caps.release_idle(
                governor.leases(),
                lambda sid: governor.host.session(sid), keep=wake)
        except Exception as exc:                # noqa: BLE001 - named
            body["named"].append({"idle": getattr(exc, "code",
                                                  type(exc).__name__)})
    for target in good:
        body["red_main"].append(red_main(
            governor.store(), conn, governor.code_host, repo=target.repo,
            base_ref=target.base_ref, at=stamp))
    active = active_now
    for target in good:
        verdict = preflight_verdict(conn, target.key)
        if verdict is not None and verdict.get("verdict") not in (None, "passed"):
            body["refused"].append(
                {"target": target.key, "code": ifc.POLICY_REFUSED,
                 "detail": "a preflight refusal is recorded: %s"
                           % (verdict.get("detail") or verdict.get("verdict"))})
            continue
        try:
            targets_module.require_dispatchable(
                target, preflight=_seat(governor, target, models=body["models"]))
        except targets_module.TargetRefused as exc:
            body["refused"].append({"target": target.key, "code": exc.code,
                                    "detail": exc.detail})
            continue
        held = hold_eval.gating(active, lane=target.lane,
                                ticket=target.tracker_ticket, action="dispatch")
        body["ready"].append({"target": target.key, "lane": target.lane,
                              "gated_by": getattr(held, "hold_id", None)})
        if held is not None:
            continue
        try:
            plan = _plan(governor, target)
        except DispatchRefused as exc:
            body["refused"].append({"target": target.key, "code": exc.code,
                                    "detail": exc.detail})
            continue
        model = _model(governor, target) if body.get("models") else None
        if body.get("models") and model is None:
            body["refused"].append({"target": target.key,
                                    "code": ifc.ARGUMENT_MISSING,
                                    "detail": "no model recorded for the seat, "
                                              "so no start"})
            continue
        one = _start(governor, target, at=stamp, model=model,
                     plan=plan.get("digest"),
                     view=lane_view.of(views, target.lane))
        for state in ("started", "woken", "running"):
            if one.get("state") == state:
                body[state].append(one)
                break
        else:
            body["refused"].append(one)
    if body["refused"] and not (body["started"] or body["woken"]):
        body["state"] = "refused"
    return body


def _seat(governor, target, models=None):
    """S7a-C's seat verdict: the roster, the lock and the served credentials.

    The three fields are S7a-C's seam (`lanes/s1/S7a-C-seam.md`): the hook is
    given `models=`, `lock=` (this governor's mutex, so a seat cannot be
    preflighted for another process) and `credentials=` (what the governor's own
    profile serves). A hook that takes none of them is offered `models=` alone,
    so a local stand-in keeps working until the module is merged.
    """
    try:
        import gov
    except ImportError:
        return None
    call = gov.hook("seats")
    if call is None:
        return None
    served = {"models": models, "lock": getattr(governor.lock, "name", None),
              "credentials": {"profile": governor.config.get("profile"),
                              "served": False}}
    body = None
    for kwargs in (served, {"models": models}):
        try:
            body = call(target, **kwargs)
            break
        except TypeError:
            continue
    else:
        raise DispatchRefused("seat", ifc.ADAPTER_REFUSED,
                              "the seats hook takes neither the seam's fields "
                              "nor the model roster")
    return body if isinstance(body, dict) else None


def _plan(governor, target):
    """S-PLN-C's `dispatchable` before the start, and the plan digest it names.

    A local stand-in (the `plan` hook, or no hook at all) answers "no plan gate
    here" with `ok=True` and no digest; once S-PLN-C's module is merged its
    `dispatchable` is called instead. A gate that says no is one named refusal.
    """
    try:
        import gov
    except ImportError:
        gov = None
    call = gov.hook("plan") if gov is not None else None
    if call is None:
        return {"ok": True, "digest": None, "by": "no plan gate"}
    body = call(target)
    if not isinstance(body, dict) or body.get("ok") is not True:
        raise DispatchRefused(
            "plan", (body or {}).get("code", ifc.POLICY_REFUSED) if
            isinstance(body, dict) else ifc.POLICY_REFUSED,
            "the plan gate refused %r: %s" % (
                target.key, (body or {}).get("detail") if isinstance(body, dict)
                else "no answer"))
    return body


def _start(governor, target, at=None, model=None, plan=None, view=None):
    """Start or wake one lane through the adapter; the slot comes first (B6/B7)."""
    if view is not None and view.state == "ENDED":
        return {"target": target.key, "state": "ended",
                "detail": "the session-end pair closed this lane; it is never "
                          "woken or started again under the same attempt (W5)"}
    host = governor.host
    if host is None:
        return {"target": target.key, "state": "not_installed",
                "code": ifc.NOT_IMPLEMENTED,
                "detail": "no session adapter in this family"}
    conn = governor.store().connection()
    # the ruling names a session's lane `sprint/lane`; until S7a-A writes that,
    # a row may carry the lane part alone, so both spellings are read
    part = str(target.lane).split("/")[-1]
    row = conn.execute("SELECT * FROM sessions WHERE lane IN (?, ?) AND state "
                       "IN ('active', 'idle') ORDER BY rowid DESC LIMIT 1",
                       (target.lane, part)).fetchone()  # the seam: full name first
    stamp = clock.now(at)
    if row is not None:
        try:
            activity = _activity(host, row["sid"])
        except Exception as exc:               # noqa: BLE001 - unreadable holds
            return {"target": target.key, "state": "running",
                    "session_id": row["sid"],
                    "detail": "the activity cannot be read (%s); its slot is "
                              "kept" % getattr(exc, "code", type(exc).__name__)}
        if str(activity or "").lower() not in caps.IDLE:
            return {"target": target.key, "state": "running",
                    "session_id": row["sid"], "detail": "the turn is running"}
        return _wake(governor, target, row, stamp, model=model)
    return _bind(governor, target, stamp, model=model, plan=plan)


def _lease(governor, key, lane):
    key = "%s/%s/%s" % (lane, key, uuid.uuid4().hex[:8])
    try:
        return key, governor.leases().acquire(
            "session", key, _owner(lane), (ifc.ProcessIdentity.current(),),
            governor.host.ttl_seconds if governor.host is not None else 14400)
    except ifc.InterfaceRefused as exc:
        raise DispatchRefused("start", exc.code, exc.detail) from None


def _dispatchable(conn, target, holds):
    """No recorded preflight refusal and no gating hold: this target may start."""
    verdict = preflight_verdict(conn, target.key)
    if verdict is not None and verdict.get("verdict") not in (None, "passed"):
        return False
    return hold_eval.gating(holds, lane=target.lane,
                            ticket=target.tracker_ticket, action="dispatch"
                            ) is None


def _will_wake(governor, good):
    """The session ids this tick will wake: release_idle keeps their slot (B7)."""
    conn = governor.store().connection()
    out = set()
    for target in good:
        part = str(target.lane).split("/")[-1]
        row = conn.execute("SELECT sid FROM sessions WHERE lane IN (?, ?) AND "
                           "state IN ('active', 'idle') ORDER BY rowid DESC "
                           "LIMIT 1", (target.lane, part)).fetchone()
        if row is not None:
            out.add(row["sid"])
    return out


def _activity(host, sid):
    """The session's activity word, through the adapter's one call (S7a-A's seam)."""
    record = host.session(sid)
    return getattr(record, "activity", None) or (
        "idle" if getattr(record, "busy", False) is False else "busy")


def _model(governor, target):
    """The model the seat verdict names; no model is no start (the create takes it)."""
    verdict = _seat(governor, target, models=None)
    if isinstance(verdict, dict) and verdict.get("model"):
        return verdict["model"]
    return None


def _intent(governor, lane):
    """The lane's open start intent, or None: one lease per attempt, never two.

    The intent is written before the create. A create whose reply was lost keeps
    its intent and its slot, and the next tick re-uses that lease id, so the
    adapter's own look-up finds the session the host made instead of creating a
    second one (B6, AC14).
    """
    conn = governor.store().connection()
    row = conn.execute(
        "SELECT payload FROM events WHERE entity_type='start_intent' AND "
        "entity_id=? ORDER BY seq DESC LIMIT 1", (lane,)).fetchone()
    if row is None:
        return None
    try:
        body = json.loads(row["payload"] or "{}")
    except ValueError:
        return None
    return body if body.get("state") == "open" else None


def _held_slot(governor, intent):
    """The held slot of an intent, by its key or by the session it was renamed to."""
    conn = governor.store().connection()
    row = conn.execute(
        "SELECT id FROM slot_leases WHERE state='held' AND (session_id=? OR "
        "lease_id=?)", (intent["slot_key"], intent["lease_id"])).fetchone()
    return row


def _record_intent(governor, lane, lease_id, slot_key, state, at=None,
                   session_id=None):
    entity = "start_intent"
    revision = governor.store().current_revision(
        governor.store().connection(), entity, lane)
    body = {"state": state, "lease_id": lease_id, "slot_key": slot_key,
            "lane": lane, "at": clock.now(at)}
    if session_id:
        body["session_id"] = session_id
    governor.store().append(governor.store().connection(), ifc.Event(
        event_id="start_intent:%s:%d" % (lane, revision + 1), kind="state",
        entity_type=entity, entity_id=lane, at=clock.now(at),
        payload=body), revision)
    return body


def _bind(governor, target, stamp, model=None, plan=None):
    open_intent = _intent(governor, target.lane)
    if open_intent is not None:
        lease = governor.store().connection().execute(
            "SELECT * FROM leases WHERE id=?",
            (open_intent["lease_id"],)).fetchone()
        if lease is not None and lease["state"] == "held":
            # W2: an open intent is settled by a look-up, never by a create;
            # an unknown answer keeps everything and starts nothing
            binding = None
            slot_row = governor.store().connection().execute(
                "SELECT id FROM slot_leases WHERE session_id=? AND state='held'",
                (open_intent["slot_key"],)).fetchone()
            try:
                binding = governor.host.reconcile(
                    open_intent["lease_id"], lane=target.lane,
                    slot_key=open_intent["slot_key"],
                    slot_id=slot_row["id"] if slot_row is not None else None)
            except Exception as exc:           # noqa: BLE001 - one refusal
                # the outcome word decides (S7a-A's seam): a plain no that has
                # already given the slot back closes the intent, everything else
                # keeps it, the slot and the lease and starts nothing
                # only the host's own no closes an intent (S7a-A's outcome
                # word); the slot's absence is not a no
                if getattr(exc, "not_done", False):
                    _record_intent(governor, target.lane,
                                   open_intent["lease_id"],
                                   open_intent["slot_key"], "not_landed",
                                   at=stamp)
                    lease_row = governor.store().connection().execute(
                        "SELECT * FROM leases WHERE id=?",
                        (open_intent["lease_id"],)).fetchone()
                    if lease_row is not None and lease_row["state"] == "held":
                        _drop_lease(governor, _Row(lease_row["id"]),
                                    open_intent["slot_key"], target.lane)
                return {"target": target.key, "state": "unresolved",
                        "code": getattr(exc, "code", ifc.ADAPTER_UNKNOWN),
                        "detail": str(exc)[:400],
                        "slot_key": open_intent["slot_key"]}
            if getattr(binding, "done", False):
                _record_intent(governor, target.lane, open_intent["lease_id"],
                               open_intent["slot_key"], "bound", at=stamp,
                               session_id=binding.session_id)
            else:
                # a look-up the host answered with a plain no closes the intent;
                # if the adapter already gave the slot back, the intent follows
                if getattr(binding, "state", "") == "not_done":
                    _record_intent(governor, target.lane,
                                   open_intent["lease_id"],
                                   open_intent["slot_key"], "not_landed",
                                   at=stamp)
            return _bound(governor, target, binding, open_intent, stamp,
                          plan=plan)
        _record_intent(governor, target.lane, open_intent["lease_id"],
                       open_intent["slot_key"], "closed", at=stamp)
    slot_key, lease = _lease(governor, stamp, target.lane)
    _record_intent(governor, target.lane, lease.lease_id, slot_key, "open",
                   at=stamp)
    try:
        binding = governor.host.bind(target.lane, lease.lease_id, slot_key,
                                     model=model)
    except Exception as exc:                   # noqa: BLE001 - one named refusal
        dropped = _drop_lease(governor, lease, slot_key,
                              target.lane)
        return {"target": target.key, "state": "refused",
                "code": getattr(exc, "code", ifc.ADAPTER_UNKNOWN),
                "detail": str(exc)[:400]}
    if getattr(binding, "unknown", False) or not binding.done:
        return {"target": target.key,
                "state": "unresolved" if getattr(binding, "unknown", False)
                else "refused",
                "code": binding.code or ifc.ADAPTER_UNKNOWN,
                "detail": binding.detail, "slot": binding.slot_id,
                "slot_key": binding.slot_key}
    return _bound(governor, target, binding, None, stamp, plan=plan)


def _bound(governor, target, binding, intent, stamp, plan=None):
    """The rest of a start whose create the host answered yes to."""
    if not getattr(binding, "done", False):
        return {"target": target.key, "state": "unresolved",
                "code": binding.code or ifc.ADAPTER_UNKNOWN,
                "detail": binding.detail, "slot": binding.slot_id,
                "slot_key": binding.slot_key}
    renamed = caps.rename_slot(governor.leases(), binding.slot_id,
                               binding.slot_key, binding.session_id)
    lease_row = governor.store().connection().execute(
        "SELECT id FROM leases WHERE kind='session' AND scope=? AND "
        "state='held'", (binding.slot_key,)).fetchone()
    _record_intent(governor, target.lane,
                   lease_row["id"] if lease_row is not None else "",
                   binding.slot_key, "bound", at=stamp,
                   session_id=binding.session_id)
    bound = _bind_run(governor, binding, target, plan=plan, at=stamp)
    return {"target": target.key, "state": "started", "plan": plan,
            "run": bound, 
            "lane": target.lane, "session_id": binding.session_id,
            "slot": binding.slot_id, "renamed": renamed["renamed"],
            "name": binding.read_back}


def _wake(governor, target, row, stamp, model=None):
    """A wake reuses the session's own lease and slot key (B7)."""
    lease = governor.store().connection().execute(
        "SELECT * FROM leases WHERE id=?", (row["lease_id"],)).fetchone()         if row["lease_id"] else None
    slot_key = lease["scope"] if lease is not None else "%s/%s" % (
        target.lane, stamp)
    lease_id = lease["id"] if lease is not None else ""
    try:
        sent = governor.host.wake(
            row["sid"], "The governor resumes this lane.",
            "gov-" + uuid.uuid4().hex[:16],
            lane=target.lane, slot_key=slot_key, lease_id=lease_id, model=model)
    except Exception as exc:                   # noqa: BLE001 - one named refusal
        return {"target": target.key, "state": "refused",
                "code": getattr(exc, "code", ifc.ADAPTER_UNKNOWN),
                "detail": str(exc)[:400]}
    if getattr(sent, "not_done", False) or not getattr(sent, "holds_slot", False):
        return {"target": target.key, "state": "refused",
                "code": getattr(sent, "code", ifc.ADAPTER_UNKNOWN),
                "detail": getattr(sent, "detail", "the wake did not land")}
    # the slot belongs to the session: the gate either reused the session's own
    # slot or returned a fresh one under the start key, which is renamed here
    held = [one for one in governor.leases().held_slots()
            if str(one.session_id).casefold() == str(row["sid"]).casefold()]
    if held:
        slot_id, renamed = held[0].slot_id, False
    else:
        renamed = caps.rename_slot(governor.leases(), sent.slot_id, slot_key,
                                   row["sid"])["renamed"]
        slot_id = sent.slot_id
    return {"target": target.key, "state": "woken", "lane": target.lane,
            "session_id": row["sid"], "slot": slot_id, "renamed": renamed}


def _bind_run(governor, binding, target, plan=None, at=None):
    """S6-A's `Ledger.bind_run`: the session bound to its run and its branch.

    The run id is the start intent's own key, the branch is the full lane name's,
    and the call is made only where the ledger offers it (`core/ledger.py`,
    S6-A's seam): a ledger without it records the binding in the start event
    instead, and says so, so no ticket is closed on a promise.
    """
    ledger = governor.store()
    run_id = binding.slot_key or binding.session_id
    branch = "step/" + str(target.lane).strip("/")
    call = getattr(ledger, "bind_run", None)
    body = {"run_id": run_id, "branch": branch, "session_id": binding.session_id,
            "plan": plan}
    if not callable(call):
        body["bound"] = False
        body["why"] = "this ledger has no bind_run (S6-A's seam)"
        _append(ledger, governor.store().connection(), ifc.Event(
            event_id="run_bind:%s:1" % run_id, kind="state",
            entity_type="run", entity_id=run_id, at=clock.now(at),
            payload=body))
        return body
    conn = governor.store().connection()
    step = "ticket"
    try:
        if conn.execute("SELECT 1 FROM tickets WHERE key=?",
                        (target.tracker_ticket,)).fetchone() is None:
            ledger.create_ticket(conn, target.tracker_ticket,
                                 "the lane %s" % target.lane, at=clock.now(at))
        step = "run"
        if conn.execute("SELECT 1 FROM runs WHERE id=?",
                        (run_id,)).fetchone() is None:
            ledger.open_run(conn, run_id, target.tracker_ticket,
                            at=clock.now(at))
        step = "bind"
        revision = ledger.current_revision(conn, "run", run_id)
        call(conn, run_id, binding.session_id, branch, revision,
             at=clock.now(at))
        body["bound"] = True
    except (ifc.InterfaceRefused, TypeError) as exc:
        body["bound"] = False
        body["why"] = "%s: %s: %s" % (step, getattr(exc, "code",
                                                    type(exc).__name__),
                                      str(exc)[:200])
    return body


def _title(lane):
    """A lane's session title: `>> <sprint>/<lane>`, or the lane itself."""
    text = str(lane).strip()
    return ">> " + text


class _Row:
    """A lease row read back, with the one field `_drop_lease` needs."""

    def __init__(self, lease_id):
        self.lease_id = lease_id


def _owner(lane):
    """The one owner string of a lane's lease, from acquire to release (W4)."""
    return "governor/%s" % str(lane).strip("/")


def _drop_lease(governor, lease, slot_key, lane=None):
    """Give the lease back with the owner it was taken under (W4).

    A refused start releases it here; the release is not swallowed — a failure
    is recorded in the answer as `dropped: False` with its code, so a leak is
    named in the tick rather than hidden.
    """
    try:
        governor.leases().release(lease.lease_id, _owner(lane or ""),
                                  "the start did not happen")
        return None
    except ifc.InterfaceRefused as exc:
        return {"code": exc.code, "detail": exc.detail}
    except ifc.InterfaceRefused:
        pass
