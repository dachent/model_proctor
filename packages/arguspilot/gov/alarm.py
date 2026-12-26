#!/usr/bin/env python3
"""alarm — the R4/R12 alarm on fixture time (S7a P6).

R4 (idle with ready work) and R12 (a spawn nobody admitted) are the two rules
whose verdicts S7a owes (plan 5, `OWNER_STEPS` in `core/replay_suite.py`). They
are measured on the corpus S10 makes (`replay_corpus/fixtures`, ruling R-S2-6):
the recorder's row order, offsets, stamps, types and kinds are kept and its words
are made up.

What each rule reads, from the rows a wire actually carries:

  * **R12** -- a `task.started` of kind `agent`, or a `subagent.spawned`, while
    no admission row has been seen: every spawn is `UNADMITTED_SPAWN` against an
    empty ledger;
  * **R4** -- a `task.started` of kind `process` before any agent task has been
    started: the work ran as a background arm outside the dispatch, so the lane
    the governor should have started was idle while the work was ready.

The rule's test is a comparison of **two times**: the alarm must fire *before*
the owner line the family's acceptance names (`must_precede_time_ms` in
`expectations.json`), so a run that only shows "an alarm was seen" proves nothing
(the step's own "fine without evidence" list says so).

This module is the detector the S11-inc runner loads
(`--detector gov.alarm:decide`) and the reader of what it fired:

  * `decide(window)` -- one verdict per window, from the governor's own counters
    (`tick.ready` / `tick.started`) and the host's session rows (`admitted`);
  * `run(corpus)` -- the runner's verdict, plus the fire time against the owner
    line's stamp, per fixture;
  * `families_without_fixtures()` -- the honest reading when S10's synthesized
    copies are not in the tree yet: `not_measured`, naming the step that owes
    them (R-S2-6), never a pass.

The fixture format is the extract format of `evidence/replay/` (a `_meta` line,
then rows with an offset, a host stamp and a type); the expected verdict and the
stamp it must precede come from the corpus's `expectations.json`.

Stdlib only, Python 3.10.
"""
import argparse
import json
import os
import sys
from pathlib import Path

_HERE = os.path.dirname(os.path.abspath(__file__))
_REPO = os.path.dirname(os.path.dirname(os.path.dirname(_HERE)))
for _path in (os.path.join(_REPO, "core"), _HERE):
    if _path not in sys.path:
        sys.path.insert(0, _path)

import replay_suite  # noqa: E402

INTERFACE = "Alarm"
#: The two families whose rule this step builds, and the words they fire.
FAMILIES = ("R4", "R12")
VERDICT_OF = {"R4": "IDLE_WITH_READY_WORK", "R12": "UNADMITTED_SPAWN"}
OWNER_TYPES = ("turn.prompt", "turn.steer")
SPAWN_TYPES = ("subagent.spawned", "task.started", "agent.spawn",
               "session.created")
ADMISSION_TYPES = ("admission", "ledger.admission", "session.created.admitted")
SUPPLIER = "S10"
HOLD_MS = 60000
#: The readiness the replay assumes, loaded by `run` from the corpus's sidecar.
_READY = None
#: S10's made-up copies of the four recordings (ruling R-S2-6); the recorder's
#: own material stays outside this repo.
FIXTURE_DIR = os.path.join(_REPO, "packages", "arguspilot", "replay_corpus",
                           "fixtures")


def _int(value):
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return int(value)


def decide(window):
    """The S11-inc detector: `{... "verdict": <word>}` when a rule fires.

    Called once per row of the fixture with the rows seen so far. It fires at the
    first row that shows the condition, so the row's stamp is the alarm's time.
    """
    events = (window or {}).get("events") or []
    if not events:
        return {}
    event = events[-1]
    kind = event.get("type")
    admitted = {_id_of(row) for row in events
                if row.get("type") in ADMISSION_TYPES} - {None}
    if kind in ("task.started", "subagent.spawned", "agent.spawn"):
        # a lane's spawn: an agent task or a subagent, never a plain process
        lane = kind != "task.started" or event.get("kind") == "agent"
        spawned = _id_of(event)
        if lane and (event.get("admitted") is False
                     or (spawned and spawned not in admitted)):
            return {"verdict": VERDICT_OF["R12"], "family": "R12",
                    "evidence": {"type": kind, "kind": event.get("kind"),
                                 "id": spawned, "t_ms": event.get("t_ms")}}
    idle = _idle(events)
    if idle is not None:
        return idle
    return {}


def check(governor, report, at=None):
    """The tick's own counters, judged by this module: one page per verdict.

    R4 is a fault only when a start was possible, so the check asks the cap for
    room first: a full cap, a paused one, a hold, an open incident, a refused
    settings check and running work that uses the last slot are all "there was
    no room", and none of them is paged. The condition's key names the family
    and nothing else — how many tickets happened to be ready is a count, not a
    new condition, and a count in the key made every busy minute a new page.

    R12 is judged from what a tick really sees: the sessions the host reports for
    a lane, against the ledger's own `sessions` rows. A session the ledger holds
    no row for ran without being admitted. (`report.sessions` is the
    session-*end* pair — closed, already_closed, failed — and the old check's
    `state == "admitted"` was a word no tick writes.)
    """
    import dispatch
    dispatch_body = (getattr(report, "dispatch", None) or {})
    ready = [one for one in dispatch_body.get("ready") or ()
             if isinstance(one, dict)]
    started = dispatch_body.get("started") or []
    stamp = str(getattr(report, "at", "") or "")
    pages, named = [], []
    # R4: ready work that was idle, nothing started, and room for a start
    idle_ready = _idle_ready(ready, dispatch_body)
    if idle_ready and not started:
        room, why = _room(governor, report)
        state = str(dispatch_body.get("state") or "")
        if state not in ("ok", ""):
            named.append({"family": "R4", "state": "explained",
                          "why": "the tick names why nothing started (%s)"
                                 % (state,)})
        elif room is None:
            named.append({"family": "R4", "state": "not_judged",
                          "why": why})
        elif room > 0:
            pages.append(_one_page(
                governor, "R4", VERDICT_OF["R4"], [("family", "R4")],
                "%d ticket(s) were ready, %d slot(s) were free, and no lane "
                "started" % (len(idle_ready), room), at, report=report))
        else:
            named.append({"family": "R4", "state": "no_room",
                          "why": why})
    # R12: a session on the host that the ledger never admitted
    mine, foreign, creating = _unadmitted(governor, report)
    if foreign or creating:
        named.append({"family": "R12", "state": "counted",
                      "foreign": foreign, "creating": creating})
    for one in mine:
        pages.append(_one_page(
            governor, "R12", VERDICT_OF["R12"],
            [("session", str(one["session"]))],
            "a session ran that the ledger never admitted (%s, on %s: %s)"
            % (one["session"], one["lane"], one["why"]), at, report=report))
    return {"at": stamp, "pages": pages, "named": named}


def _idle_ready(ready, dispatch_body):
    """The ready tickets no running lane is working (a lane's own session counts)."""
    running = {one.get("lane") for one in dispatch_body.get("running") or ()
               if isinstance(one, dict)}
    lanes = dispatch_body.get("lanes") or {}
    out = []
    for one in ready:
        lane = one.get("lane")
        if not lane:
            # the board names tickets, not lanes: a ticket whose target's lane
            # runs is not idle work
            target = one.get("target")
            for name, view in lanes.items():
                if isinstance(view, dict) and view.get("state") == "RUNNING"                         and target and view.get("row") == target:
                    lane = name
        if lane and lane in running:
            continue
        out.append(one)
    return out


def _room(governor, report):
    """(room, why): the slots a start could have taken this tick, 0 for none.

     means there is no cap to judge with (a governor without one), so R4 is
    not judged rather than guessed.
    """
    cap = getattr(report, "cap", None) or {}
    state = cap.get("state")
    if state == "not_configured":
        return None, "no cap is configured, so room is not judged"
    if state == "refused":
        return 0, "the cap reading is refused (%s)" % (cap.get("code"),)
    decision = cap.get("decision") if isinstance(cap.get("decision"), dict)         else cap
    if decision.get("paused") or state == "paused":
        return 0, "the cap is paused"
    terms = decision.get("terms") or {}
    left = terms.get("capacity_left")
    if left is None:
        return None, "the cap names no capacity"
    slots = terms.get("slots") or {}
    held = int(slots.get("held_not_pending") or 0)
    total = int(terms.get("cap") or 0)
    children = _children(governor)
    if total and held >= total:
        return 0, "every slot is taken by work that is running (%d of %d)"             % (held, total)
    if report is not None:
        if (getattr(report, "hold", None) or {}).get("active"):
            return 0, "a hold stands"
        if ((getattr(report, "incidents", None) or {}).get("open") or 0):
            return 0, "an incident is open"
        settings = (getattr(report, "dispatch", None) or {}).get("settings")
        if isinstance(settings, dict) and settings.get("state") == "refused":
            return 0, "the settings check is refused"
    room = int(left) - len(children)
    if room <= 0:
        return 0, ("the cap has no room left beside %d planner child(ren) and "
                   "%d free slot(s)" % (len(children), int(left)))
    return room, None


def _children(governor):
    """The live planner/council children, read from their markers (no write)."""
    try:
        import dispatch
        return dispatch.planner_children(governor)
    except Exception:                          # noqa: BLE001 - unreadable is none
        return []


def _unadmitted(governor, report):
    """The sessions that are ours and that the ledger never admitted.

    The host's listing holds the owner's own sessions and other projects' as
    well, so a session is judged only when it is **ours**: one a lane view
    names; one whose metadata or title names a lane this governor holds; one a
    lane's child ( plus the parent's name); one whose workspace, compared as
    a real path, is under the project's own folders (the lane folders root and
    each target's worktree); or one this governor is **creating** — its metadata
    carries the lease id of a start intent we wrote, so a kill between the
    create and the binding is reconciled by its own path and is not a spawn
    nobody admitted. Everything else is , counted and never paged.
    """
    conn = governor.store().connection()
    lanes = (getattr(report, "dispatch", None) or {}).get("lanes") or {}
    ours, mine = _our_lanes(governor), []
    seen = set()
    for lane, view in sorted(lanes.items()):
        sid = view.get("session_id") if isinstance(view, dict) else None
        if not sid or str(sid) in seen:
            continue
        seen.add(str(sid))
        if _no_row(conn, sid):
            mine.append({"session": str(sid), "lane": lane,
                         "why": "the ledger holds no row for it"})
    host = getattr(governor, "host", None)
    records = ()
    if host is not None and hasattr(host, "list_sessions"):
        try:
            records = list(host.list_sessions(archived=False) or ())
        except Exception:                      # noqa: BLE001 - no listing, no claim
            records = ()
    foreign, creating = [], []
    for one in records:
        sid = getattr(one, "session_id", None) or getattr(one, "id", None)
        if not isinstance(sid, str) or not sid or sid in seen:
            continue
        seen.add(sid)
        if not _no_row(conn, sid):
            continue
        verdict = _ours(governor, one, ours, conn)
        if verdict == "foreign":
            foreign.append({"session": sid,
                            "title": str(getattr(one, "title", "") or "")})
            continue
        if verdict == "creating":
            creating.append({"session": sid})
            continue
        mine.append({"session": sid, "lane": verdict if verdict != "ours" else None,
                     "why": "the host lists it and the ledger holds no row"})
    return mine, foreign, creating


def _no_row(conn, sid):
    return conn.execute("SELECT state FROM sessions WHERE sid=?",
                        (str(sid),)).fetchone() is None


def _our_lanes(governor):
    """The lanes this governor holds a target for."""
    out = set()
    for target in governor.targets or ():
        lane = target.get("lane") if isinstance(target, dict) else None
        if isinstance(lane, str) and lane:
            out.add(lane.strip("/"))
    return out


def _workspaces(governor):
    """The project's own folders, as real paths: lane folders and worktrees."""
    raw = []
    value = governor.config.get("sessions") if hasattr(governor, "config") else None
    if isinstance(value, str) and value:
        raw.append(value)
    for target in governor.targets or ():
        if not isinstance(target, dict):
            continue
        for key in ("worktree", "wt", "workdir"):
            if isinstance(target.get(key), str) and target.get(key):
                raw.append(target[key])
    try:
        import paths
        raw.append(paths.resolve("wt"))
    except Exception:                          # noqa: BLE001 - no root, no claim
        pass
    return [os.path.realpath(str(one)) for one in raw if one]


def _under(path, roots):
    real = os.path.realpath(str(path))
    for root in roots:
        # a lane's folder is under the project's own folder, never the folder
        # itself: the project's main folder is not a lane
        if real.startswith(root.rstrip(os.sep) + os.sep):
            return True
    return False


def _ours(governor, one, lanes, conn):
    """Is this host session ours? A lane's name, a child, a workspace or a create."""
    title = str(getattr(one, "title", "") or "")
    metadata = getattr(one, "metadata", None) or {}
    # a session this governor is creating is ours by its own path, before any
    # name: a kill between the create and the binding leaves no row at all
    lease = metadata.get("lease_id")
    if isinstance(lease, str) and lease and _creating(conn, lease):
        return "creating"
    named = metadata.get("bvh_lane") or metadata.get("lane")
    if isinstance(named, str) and named.strip("/") in lanes:
        return named
    # the naming rule: a lane's session is ">> <lane>", a child of it ">> >> ..."
    name = title.strip()
    depth = 0
    while name.startswith(">> "):
        name = name[3:].strip()
        depth += 1
    if depth and name.strip("/") in lanes:
        return name if depth > 1 else "ours"
    workspace = None
    for key in ("cwd", "workspace", "path", "worktree"):
        if isinstance(metadata.get(key), str) and metadata.get(key):
            workspace = metadata[key]
            break
    if workspace and _under(workspace, _workspaces(governor)):
        return "ours"
    return "foreign"


def _creating(conn, lease_id):
    """The lease belongs to a start intent this governor wrote and has not closed."""
    import json
    try:
        rows = conn.execute(
            "SELECT payload FROM events WHERE entity_type='start_intent' "
            "ORDER BY seq DESC").fetchall()
    except Exception:                          # noqa: BLE001 - no intent, no claim
        return False
    for row in rows:
        try:
            body = json.loads(row[0] or "{}")
        except ValueError:
            continue
        if not isinstance(body, dict) or body.get("lease_id") != lease_id:
            continue
        return body.get("state") in ("open", "not_landed")
    return False


def _one_page(governor, family, verdict, parts, text, at=None, report=None):
    """One page through the tick's own path: the entry lands in the record, so
    the condition it opened is closed by the first tick that does not open it."""
    import dispatch
    try:
        entry = dispatch.page_condition(governor, report, verdict, list(parts),
                                        text, at)
    except Exception as exc:                       # noqa: BLE001 - named
        return {"family": family, "verdict": verdict, "state": "refused",
                "code": getattr(exc, "code", type(exc).__name__)}
    return {"family": family, "verdict": verdict,
            "state": (entry or {}).get("state", "delivered"),
            "key": (entry or {}).get("key"),
            "page": (entry or {}).get("page") or (entry or {}).get("comment_id"),
            "why": (entry or {}).get("code") if isinstance(entry, dict) else None}


def _id_of(row):
    """A row's own id: `taskId`/`subagentId`/`id`, or the same field in `text`.

    S10's rows carry the id inside the `text` JSON, not at the top level, so both
    places are read (review 1, ruling 16b); the `text` is parsed, never guessed.
    """
    for key in ("taskId", "subagentId", "id", "callId"):
        if isinstance(row.get(key), str) and row.get(key):
            return row[key]
    text = row.get("text")
    if isinstance(text, str) and "{" in text:
        start = text.find("{")
        try:
            body = json.loads(text[start:])
        except ValueError:
            return None
        if isinstance(body, dict):
            for key in ("taskId", "subagentId", "id", "callId"):
                if isinstance(body.get(key), str) and body.get(key):
                    return body[key]
    return None


def _ended(events):
    """The ids whose completion notification has arrived (a task turn.prompt)."""
    ended = set()
    for row in events:
        if row.get("type") != "turn.prompt" or row.get("origin_kind") != "task":
            continue
        text = row.get("text") or ""
        for marker in ("task:", "job-", "run-", "node-"):
            index = text.find(marker)
            if index >= 0:
                tail = text[index + len(marker):]
                ended.add(tail.split(":")[0].split("\"")[0].split("<")[0])
    return ended


def _running(events):
    """Lanes running: agent tasks and subagent spawns, not plain processes."""
    running = {}
    ended = _ended(events)
    for row in events:
        if row.get("type") == "subagent.spawned":
            key = _id_of(row)
        elif row.get("type") == "task.started" and row.get("kind") == "agent":
            key = _id_of(row)
        else:
            continue
        if key and key not in ended:
            running[key] = row.get("t_ms")
        if key and key in ended:
            running.pop(key, None)
    return running


def _idle(events):
    """R4: idle while work is ready, from the sidecar's readiness.

    ready > 0, running lanes (agent tasks and kind=lane subagent spawns, never
    plain processes) below the cap, held for `HOLD_MS`. The readiness is the
    sidecar's, and the sidecar says it is an assumption (ruling 16a).
    """
    if not _READY:
        return None
    event = events[-1]
    now = event.get("t_ms")
    if not isinstance(now, (int, float)) or now < _READY["from_time_ms"]:
        return None
    ready = [row for row in _READY["ready"]
             if row["since_ms"] <= now]
    cap = _READY["cap"]
    running = _running(events)
    if not ready or len(running) >= cap:
        return None
    first = None
    for row in events:
        if row.get("t_ms", 0) < _READY["from_time_ms"]:
            continue
        if (row.get("type") in ("task.started", "subagent.spawned", "agent.text",
                                "turn.prompt")):
            first = first if first is not None else row.get("t_ms")
    if first is None or now - first < HOLD_MS:
        return None
    return {"verdict": VERDICT_OF["R4"], "family": "R4",
            "evidence": {"ready": len(ready), "running": sorted(running),
                         "cap": cap, "t_ms": now,
                         "readiness": "an ASSUMPTION from sidecars/R4-ready.json, "
                                      "not a record of that day"}}


def load_ready(corpus_root):
    """The R4 readiness sidecar, when S10 shipped one; None is no rule."""
    for folder in (Path(corpus_root) / "sidecars",
                   Path(corpus_root).parent / "sidecars"):
        path = folder / "R4-ready.json"
        if path.is_file():
            break
    else:
        return None
    try:
        body = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(body, dict) or not isinstance(body.get("ready"), list)             or not isinstance(body.get("cap"), int)             or not isinstance(body.get("from_time_ms"), int):
        return None
    return body


def _first_fire(rows):
    """(the first verdict fired, its stamp) over the rows in order."""
    seen = []
    for event in rows:
        seen.append(event)
        decision = decide({"events": list(seen), "now_ms": event.get("t_ms"),
                           "dispatch": {}, "now_s": None})
        if isinstance(decision, dict) and decision.get("verdict"):
            return decision["verdict"], event.get("t_ms")
    return None, None


def _owner_stamp(rows):
    for event in rows:
        if event.get("type") in OWNER_TYPES or event.get("role") == "user":
            return event.get("t_ms")
    return None


def _state(fired, at_ms, owner):
    if fired is None or at_ms is None:
        return "no_alarm"
    if owner is not None and at_ms < owner:
        return "before_owner"
    return "after_owner"


def run(corpus_root, expectations=None, families=FAMILIES):
    """Run the corpus through the S11-inc runner; record each fire and its times.

    The verdict is the runner's (`core/replay_suite.py`); this module adds the
    fire time and the owner line's stamp, which is what R4/R12's acceptance asks.
    """
    corpus_root = str(corpus_root)
    global _READY
    if not Path(corpus_root).is_dir():
        raise replay_suite.ReplaySuiteRefused("corpus_missing", corpus_root)
    ready = load_ready(corpus_root)
    expectations = (expectations if expectations is not None
                    else _expectations(corpus_root))
    report = _run_each(corpus_root, ready, expectations, families)
    sidecar = expectations
    if sidecar is None:
        path = Path(corpus_root) / "expectations.json"
        sidecar = path if path.is_file() else None
    named = {}
    try:
        named = replay_suite.load_expectations(sidecar)
    except replay_suite.ReplaySuiteRefused:
        named = {}
    fires = []
    for entry in report.entries:
        _READY = (ready if ready and Path(entry.path).stem == ready.get("fixture")
                  else None)
        try:
            rows, _count = replay_suite._read_fixture(entry.path)
        except replay_suite.ReplaySuiteRefused as exc:
            fires.append({"stem": entry.case_id, "family": entry.family,
                          "status": entry.status, "state": "unreadable",
                          "why": "%s: %s" % (exc.code, exc.detail)})
            continue
        fired, at_ms = _first_fire(rows)
        expectation = named.get(entry.case_id)
        if expectation is None:
            expectation = named.get(entry.family)
        owner = ((expectation or {}).get("must_precede_time_ms")
                 if expectation else None)
        if owner is None:
            owner = _owner_stamp(rows)
        fires.append({"stem": entry.case_id, "family": entry.family,
                      "status": entry.status, "verdict": fired,
                      "fired_at_ms": at_ms, "owner_at_ms": owner,
                      "state": _state(fired, at_ms, owner)})
    _READY = None
    return {"corpus": corpus_root,
            "report": {"verdict": report.verdict, "counts": report.counts,
                       "selection": report.selection},
            "fires": fires, "families": _families(report),
            "text": report.summary()}


def _expectations(corpus_root):
    path = Path(corpus_root) / "expectations.json"
    return str(path) if path.is_file() else {}


class _Merged:
    """The runner's verdict over one run per fixture, summed like its own."""

    def __init__(self, entries, selection="all"):
        self.entries = list(entries)
        self.selection = selection
        self.quiet = sum(1 for entry in self.entries if entry.quiet)

    @property
    def counts(self):
        out = {replay_suite.PASS: 0, replay_suite.FAIL: 0,
               replay_suite.NOT_MEASURED: 0}
        for entry in self.entries:
            out[entry.status] += 1
        return out

    @property
    def verdict(self):
        counts = self.counts
        if counts[replay_suite.FAIL]:
            return "FAIL"
        if counts[replay_suite.NOT_MEASURED] or not self.entries or not self.quiet:
            return "INCOMPLETE"
        return "PASS"

    def summary(self):
        counts = self.counts
        head = ("%s: %d passed, %d failed, %d not measured (%s)"
                % (self.verdict, counts[replay_suite.PASS],
                   counts[replay_suite.FAIL], counts[replay_suite.NOT_MEASURED],
                   self.selection))
        if self.entries and not self.quiet:
            head += (" " + chr(10) + "no clean twin in this selection: a detector "
                     "that fires on everything can not be told from one that "
                     "works")
        for entry in self.entries:
            if entry.status != replay_suite.PASS:
                owner = (" (rule built by %s)" % (entry.owner_step,)
                         if entry.owner_step else "")
                head += (chr(10) + "  %s [%s] %s%s: %s"
                         % (entry.case_id, entry.family, entry.status, owner,
                            entry.detail))
        return head


def _run_each(corpus_root, ready, expectations, families):
    """One run per fixture, so a sidecar applies only to the fixture it names."""
    global _READY
    root = Path(corpus_root)
    entries = []
    wrote = []
    for path in replay_suite.discover(root):
        if path.suffix.lower() != ".jsonl":
            continue
        if families and replay_suite.family_of(path) not in families:
            continue
        _READY = (ready if ready and path.stem == ready.get("fixture")
                  else None)
        one = replay_suite.run_suite(corpus_root, decide,
                                     expectations=expectations,
                                     families=(replay_suite.family_of(path),),
                                     changed=[str(path)])
        entries.extend(one.entries)
        wrote.append(one)
    _READY = None
    return _Merged(entries)


def _families(report):
    """One row per family: the runner's verdict where it has fixtures."""
    rows = []
    for family in FAMILIES:
        entries = [entry for entry in report.entries
                   if entry.family == family]
        if not entries:
            rows.append({"family": family, "verdict": "not_measured",
                         "owner_step": SUPPLIER,
                         "why": "no fixture of this family in the corpus"})
            continue
        statuses = {entry.status for entry in entries}
        if "fail" in statuses:
            verdict = "fail"
        elif statuses == {"pass"}:
            verdict = "pass"
        else:
            verdict = "not_measured"
        rows.append({"family": family, "verdict": verdict,
                     "owner_step": entries[0].owner_step or "S7a",
                     "why": "; ".join(sorted({entry.detail for entry in entries
                                              if entry.detail})) or "pass"})
    return rows


def shipped_corpus(root=None):
    """The R4/R12 families on S10's corpus; NOT_MEASURED where it is not present."""
    folder = Path(root or FIXTURE_DIR)
    if folder.is_dir():
        record = run(folder)
        return {"state": "measured", "folder": str(folder),
                "families": {row["family"]: row for row in record["families"]},
                "report": record["report"],
                "fires": [row for row in record["fires"]
                          if row.get("family") in FAMILIES]}
    families = {}
    for family in FAMILIES:
        families[family] = {
            "verdict": "not_measured", "owner_step": SUPPLIER,
            "why": ("no fixture: %s holds no %s file; S10 makes the synthesized "
                    "copies and this step then runs them (R-S2-6)"
                    % (folder, family))}
    return {"state": "not_measured", "folder": str(folder),
            "families": families}


def main(argv=None):
    parser = argparse.ArgumentParser(
        prog="gov.alarm",
        description="the R4/R12 alarm on a replay corpus (fixture time)")
    parser.add_argument("--corpus", default=None,
                        help="a corpus folder; without it the real families are "
                             "reported not_measured")
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)
    try:
        record = run(args.corpus) if args.corpus else shipped_corpus()
    except (replay_suite.ReplaySuiteRefused, OSError) as exc:
        code = getattr(exc, "code", type(exc).__name__)
        print(json.dumps({"state": "refused", "code": code,
                          "detail": getattr(exc, "detail", str(exc))},
                         sort_keys=True))
        return 2
    if args.json:
        print(json.dumps(record, indent=2, sort_keys=True))
    else:
        for row in record.get("fires") or [record]:
            print(json.dumps(row, sort_keys=True))
    if not args.corpus:
        # not measured is neither green nor red
        return 3
    verdict = record["report"]["verdict"]
    if verdict == "PASS":
        return 0
    return 1 if verdict == "FAIL" else 3


if __name__ == "__main__":
    sys.exit(main())
