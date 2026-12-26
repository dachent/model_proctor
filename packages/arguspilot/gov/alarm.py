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

    The tick already knows what the window would say — how much work was ready,
    how many lanes ran, which sessions nobody admitted — so the window is built
    from those counters and the detector judges it. A verdict is paged through the
    governor's own page path, once per condition; the clause's own words (R4,
    R12) are the page's code, so a repeated tick does not post twice.
    """
    import dispatch
    dispatch_body = report.dispatch or {}
    ready = [one for one in dispatch_body.get("ready") or ()
             if isinstance(one, dict)]
    started = dispatch_body.get("started") or []
    running = [one for one in dispatch_body.get("running") or ()
               if isinstance(one, dict)]
    stamp = str(report.at or "")
    pages = []
    # R4: ready work, room, and nothing started in this tick
    if ready and not started:
        verdict = VERDICT_OF["R4"]
        pages.append(_one_page(governor, "R4", verdict, [("ready", str(len(ready)))],
                               "%d ticket(s) were ready and no lane started"
                               % (len(ready),), at))
    # R12: a session the ledger never admitted
    for one in report.sessions or ():
        if not isinstance(one, dict) or one.get("state") != "admitted":
            continue
        if one.get("admitted") is False:
            verdict = VERDICT_OF["R12"]
            pages.append(_one_page(governor, "R12", verdict,
                                   [("session", str(one.get("sid")))],
                                   "a session ran that the ledger never admitted"
                                   " (%s)" % (one.get("sid"),), at))
    return {"at": stamp, "pages": pages}


def _one_page(governor, family, verdict, parts, text, at=None):
    import dispatch
    try:
        entry = dispatch.page_condition(governor, None, verdict, list(parts),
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
