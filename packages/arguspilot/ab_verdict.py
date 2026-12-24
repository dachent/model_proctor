#!/usr/bin/env python3
"""ab_verdict -- the A/B gate a Done stands on, and the reader that asks it.

The judge is `core/sprint_ab.py compare`; there is no second judge here. This
module puts one shipped entry point in front of it and answers two questions:

**`gate`** -- may this sprint's A/B be read, and what is its answer? It runs the
compare on the collected record, prints the brief (the pinned check's own saved
summary and the host's attempts stand beside the verdict, not in its place), and
adds the one thing the compare can not know: the four replay output files' own
counts, read from each arm's folder. A file that is stable because it is empty
would otherwise look like a file that agrees; a brief that names its counts
shows the difference.

Exit status, the same vocabulary the compare uses: 0 for PASS or NO OUTPUT
CHANGE, 1 for FAIL, 3 for NOT_MEASURED or INCOMPLETE, 2 for a refusal that is no
verdict at all (an unreadable record).

**`done`** -- may this sprint's item be closed? AB-1 as the lead ruled it (F4):
a PASS or a NO OUTPUT CHANGE closes; an INCOMPLETE never does (it is repeated,
and a waiver covers an item, never a run); a FAIL or a NOT_MEASURED closes only
when **every** item the verdict carries that is not `same` has an owner waiver
row against its name. The reason row (`reason:<code>`) is one of those items: a
waiver naming it is what it takes, and nothing else is read as one.

The reader opens the store through `core/state_schema.open_control`, so a store
that exists and cannot be read is a refusal and never "no verdict".

Stdlib only, Python 3.10.

CLI:
  python packages/arguspilot/ab_verdict.py gate --record <record.json> \\
      [--waiver ITEM=SOURCE]... [--brief-out <file>] [--json-out <file>]
  python packages/arguspilot/ab_verdict.py done --state <control.db> \\
      (--sprint <name> | --verdict-id <id>)
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional

_REPO = Path(__file__).resolve().parents[2]
_CORE = _REPO / "core"
if str(_CORE) not in sys.path:
    sys.path.insert(0, str(_CORE))

import ab_cli  # noqa: E402
import sprint_ab  # noqa: E402
import state_schema  # noqa: E402
from sprint_ab import (FAIL, INCOMPLETE, NO_OUTPUT_CHANGE, NOT_MEASURED,  # noqa: E402
                       PASS, AbRefused)

#: The compare's five verdicts as an exit status (AB-1: 0 good, 1 failed,
#: 3 nothing measured). A refusal that is no verdict is 2, as the compare's
#: own command line answers one.
EXIT = {PASS: 0, NO_OUTPUT_CHANGE: 0, FAIL: 1, NOT_MEASURED: 3, INCOMPLETE: 3}
GOOD = (PASS, NO_OUTPUT_CHANGE)
#: A Done with no verdict stored under this sprint is this code's answer.
NO_VERDICT = "no_verdict"


class Refused(RuntimeError):
    """A call this module refuses instead of answering; `code` names the rule."""

    def __init__(self, code: str, detail: str = ""):
        self.code = code
        self.detail = detail
        super().__init__(f"{code}: {detail}" if detail else code)


class Gate:
    """One gate call: the compare's own result and the exit it stands for."""

    def __init__(self, result, brief: str, outputs=None):
        self.result = result
        self.brief = brief
        self.verdict = result.verdict
        self.reason = result.reason
        self.code = EXIT.get(result.verdict, 3)
        # a verdict beside an output file that says FAIL, or one that is empty,
        # is not a pass whatever the hashes agree on
        self.outputs = list(outputs or ())
        if any(one["verdict"] == "FAIL" for one in self.outputs):
            self.code = 1
        elif any(one["verdict"] == "empty" for one in self.outputs):
            self.code = 3 if self.code == 0 else self.code

    @property
    def good(self) -> bool:
        return self.verdict in GOOD

    def payload(self) -> Dict[str, Any]:
        document = ab_cli.payload(self.result)
        document["exit"] = self.code
        document["outputs"] = self.outputs
        return document


class Close:
    """One Done-ask answer: whether the work may be closed, and on what."""

    def __init__(self, allowed: bool, verdict: Optional[str], why: str,
                 open_items: Optional[List[str]] = None, verdict_id: str = "",
                 sprint: str = "", tree_sha: str = "", manifest_sha256: str = ""):
        self.allowed = allowed
        self.verdict = verdict
        self.why = why
        self.open_items = list(open_items or ())
        self.verdict_id = verdict_id
        self.sprint = sprint
        self.tree_sha = tree_sha
        self.manifest_sha256 = manifest_sha256

    def payload(self) -> Dict[str, Any]:
        return {"may_close": self.allowed, "verdict": self.verdict,
                "why": self.why, "open_items": self.open_items,
                "verdict_id": self.verdict_id, "sprint": self.sprint,
                "tree_sha": self.tree_sha,
                "manifest_sha256": self.manifest_sha256}


# ---------------------------------------------------------------------------
# the four replay outputs, read from each arm's own folder


def output_lines(record: Dict[str, Any]) -> List[str]:
    """One line per manifest output path: what each arm's file says it measured.

    The compare hashes these files; a hash says two files agree, never that a
    file measured anything. These are the files' own words, or the reason there
    are none.
    """
    if not isinstance(record, dict):
        return ["- the record is not an object: there is no arm to read"]
    facts = record.get("facts") or {}
    paths = list((facts.get("manifest") or {}).get("outputs") or [])
    runs = facts.get("runs") or {}
    if not paths:
        return ["- the manifest names no output path"]
    lines = []
    for path in paths:
        cells = []
        for arm in ("reference", "candidate"):
            folder = (runs.get(arm) or {}).get("folder")
            if not folder:
                cells.append("%s: no run" % arm)
                continue
            target = Path(folder) / path
            if not target.is_file():
                cells.append("%s: absent" % arm)
                continue
            try:
                data = json.loads(target.read_text(encoding="utf-8"))
            except (OSError, UnicodeError, ValueError) as exc:
                cells.append("%s: unreadable (%s)" % (arm, type(exc).__name__))
                continue
            if not isinstance(data, dict) or "verdict" not in data:
                cells.append("%s: no verdict in the file" % arm)
                continue
            counts = data.get("counts")
            if not isinstance(counts, dict):
                cells.append("%s: %s, and its counts are not an object"
                             % (arm, data.get("verdict")))
                continue
            cells.append("%s: %s (%s pass, %s fail, %s not measured)"
                         % (arm, data.get("verdict"),
                            counts.get("pass", 0), counts.get("fail", 0),
                            counts.get("not_measured", 0)))
        lines.append("- `%s`: %s" % (path, "; ".join(cells)))
    return lines


def brief(result) -> str:
    """The compare's own brief, then the outputs' counts, then the exit."""
    record = result.record if isinstance(result.record, dict) else None
    text = "# Sprint A/B brief\n\n## Verdict\n"
    if record is not None:
        try:
            text = ab_cli.render(result)
        except Exception as exc:      # a record of a shape the renderer cannot read
            text = ("# Sprint A/B brief\n\n- the record's facts cannot be printed: "
                    "%s: %s\n\n## Verdict\n" % (type(exc).__name__, exc))
    marker = "\n## Verdict\n"
    head, sep, tail = text.rpartition(marker)
    if not sep:                       # a rendering with no verdict block
        head, sep, tail = text, marker, ""
    lines = ["", "## Replay outputs, by what each file says it measured"]
    lines += output_lines(record)
    states = output_states(record)
    if states:
        bad = [one["path"] for one in states
               if one["verdict"] in ("FAIL", "empty")]
        if bad:
            lines.append("- this is not a pass: %d output file(s) say FAIL or are "
                         "empty (%s)" % (len(bad), ", ".join(bad)))
    lines.append("")
    verdict_line = "%s%s" % (result.verdict,
                             " (%s)" % result.reason if result.reason else "")
    return "%s\n%s\n%s%s\n\nexit %d" % (head, "\n".join(lines), sep,
                                        verdict_line,
                                        EXIT.get(result.verdict, 3))


# ---------------------------------------------------------------------------
# the gate


def output_states(record) -> List[dict]:
    """{path, verdict} per manifest output, as each arm's file says it measured.

    Only a file that says something is judged: zero bytes is empty, and a JSON
    object whose `verdict` is `FAIL` or blank is a family that did not pass. A
    file of another shape (an arm's own binary, a document of its own) gets no
    opinion here -- the compare hashes it, and that is all this reader can say.
    """
    out = []
    if not isinstance(record, dict):
        return out
    facts = record.get("facts") or {}
    runs = facts.get("runs") or {}
    for path in list((facts.get("manifest") or {}).get("outputs") or []):
        states = []
        for arm in ("reference", "candidate"):
            folder = (runs.get(arm) or {}).get("folder")
            states.append(_say(folder, path))
        worst = "FAIL" if "FAIL" in states else (
            "empty" if "empty" in states else "")
        out.append({"path": path, "reference": states[0], "candidate": states[1],
                    "verdict": worst})
    return out


def _say(folder, path) -> str:
    """What one arm's file says: FAIL, empty, or nothing this reader can judge."""
    if not folder:
        return ""
    target = Path(folder) / path
    try:
        data = target.read_bytes()
    except OSError:
        return ""
    if not data.strip():
        return "empty"
    try:
        document = json.loads(data.decode("utf-8-sig"))
    except (UnicodeError, ValueError):
        return ""
    if not isinstance(document, dict) or "verdict" not in document:
        return ""
    if document["verdict"] == "FAIL":
        return "FAIL"
    if not isinstance(document["verdict"], str) or not document["verdict"].strip():
        return "empty"
    return ""


def gate(record, waivers: Optional[Dict[str, str]] = None) -> Gate:
    """Judge one collected record and answer with its exit status."""
    if not isinstance(record, dict):
        try:
            document = json.loads(Path(record).read_text(encoding="utf-8-sig"))
        except (OSError, UnicodeError, ValueError) as exc:
            raise Refused("record_invalid",
                          "%s: %s" % (record, type(exc).__name__)) from None
        if not isinstance(document, dict):
            raise Refused("record_invalid",
                          "%s: the record is not an object" % record)
        record = document
    for key in ("spec", "facts"):
        if key in record and not isinstance(record[key], dict):
            raise Refused("record_invalid",
                          "the record's %s is not an object" % key)
    try:
        result = sprint_ab.compare(record, waivers=waivers)
    except AbRefused as exc:
        raise Refused(exc.code, exc.detail) from None
    states = output_states(result.record)
    return Gate(result, brief(result), states)


# ---------------------------------------------------------------------------
# the Done ask


def _verdicts(conn, sprint: str) -> list:
    """Every verdict of the sprint with its B run, newest by the store's sequence."""
    return [dict(one) for one in conn.execute(
        "SELECT v.*, r.tree_sha AS b_tree_sha, r.manifest_hash AS b_manifest_hash "
        "FROM ab_verdicts v LEFT JOIN ab_runs r ON r.id = v.b_run "
        "WHERE v.sprint=? ORDER BY v.rowid DESC", (sprint,)).fetchall()]


def may_close(state, sprint: str, tree_sha: str, manifest_sha256: str,
              verdict_id: Optional[str] = None) -> Close:
    """May the work on this tree and manifest be closed on this sprint's A/B?

    The Done names what it closes: the sprint, the tree and the manifest hash the
    caller is about to land. The **newest** verdict of that sprint, by the store's
    own sequence, has to stand on exactly those -- a PASS of an earlier head never
    closes a later one. A verdict id may only narrow that: naming an older verdict
    is refused and the newest one is named back.
    """
    for name, value in (("sprint", sprint), ("tree_sha", tree_sha),
                        ("manifest_sha256", manifest_sha256)):
        if not isinstance(value, str) or not value.strip():
            raise Refused("argument_invalid",
                          "a Done names the %s it closes" % name)
    try:
        conn = state_schema.open_control(Path(state))
    except state_schema.SchemaRefused as exc:
        raise Refused(exc.code, exc.detail or exc.path or "") from None
    try:
        rows = _verdicts(conn, sprint)
        if not rows:
            return Close(False, None,
                         "%s: no verdict is stored for %s" % (NO_VERDICT, sprint),
                         sprint=sprint, tree_sha=tree_sha,
                         manifest_sha256=manifest_sha256)
        newest = rows[0]
        if (newest.get("b_tree_sha"), newest.get("b_manifest_hash")) != (
                tree_sha, manifest_sha256):
            return Close(False, newest["verdict"],
                         "the newest verdict of %s stands on tree %s and manifest "
                         "%s, not on what is being closed"
                         % (sprint, str(newest.get("b_tree_sha"))[:7],
                            str(newest.get("b_manifest_hash"))[:7]),
                         verdict_id=newest["id"], sprint=sprint, tree_sha=tree_sha,
                         manifest_sha256=manifest_sha256)
        chosen = newest
        if verdict_id:
            named = [one for one in rows if one["id"] == verdict_id]
            if not named:
                return Close(False, newest["verdict"],
                             "%s: no verdict %r is stored for %s"
                             % (NO_VERDICT, verdict_id, sprint),
                             verdict_id=newest["id"], sprint=sprint,
                             tree_sha=tree_sha, manifest_sha256=manifest_sha256)
            if named[0]["id"] != newest["id"]:
                return Close(False, newest["verdict"],
                             "verdict %r is not the newest of %s: %r is, and an "
                             "older one may not replace it"
                             % (verdict_id, sprint, newest["id"]),
                             verdict_id=newest["id"], sprint=sprint,
                             tree_sha=tree_sha, manifest_sha256=manifest_sha256)
            chosen = named[0]
        items = [dict(one) for one in conn.execute(
            "SELECT path, result FROM ab_items WHERE verdict_id=? ORDER BY path",
            (chosen["id"],)).fetchall()]
        waivers = {one["item"]: one["owner_source_id"] for one in conn.execute(
            "SELECT item, owner_source_id FROM waivers WHERE verdict_id=?",
            (chosen["id"],)).fetchall()}
    finally:
        conn.close()
    answer = dict(sprint=sprint, tree_sha=tree_sha,
                  manifest_sha256=manifest_sha256, verdict_id=chosen["id"])
    verdict = chosen["verdict"]
    if verdict in GOOD:
        return Close(True, verdict,
                     "%s closes: nothing the compare looks at moved" % verdict
                     if verdict == NO_OUTPUT_CHANGE else
                     "%s closes: its changes are declared and measured" % verdict,
                     **answer)
    if verdict == INCOMPLETE:
        return Close(False, verdict,
                     "INCOMPLETE is no verdict: the run is repeated, and a waiver "
                     "covers an item, never a run", **answer)
    # a waiver is the owner's, and only a source of the closed list is one
    unknown = sorted(item for item, source in waivers.items()
                     if not sprint_ab._owner_source(source))
    if unknown:
        return Close(False, verdict,
                     "a waiver needs an owner source that core/sprint_ab.py accepts; "
                     "%d item(s) name another source" % len(unknown),
                     open_items=unknown, **answer)
    open_items = sorted(one["path"] for one in items
                        if one["result"] != "same" and one["path"] not in waivers)
    if open_items:
        return Close(False, verdict,
                     "%s closes only with an owner waiver for every item it "
                     "carries; %d item(s) have none"
                     % (verdict, len(open_items)),
                     open_items=open_items, **answer)
    return Close(True, verdict,
                 "every item this %s carries is waived by its owner" % verdict,
                 **answer)


# ---------------------------------------------------------------------------
# the command line


def _waivers(pairs) -> Dict[str, str]:
    out = {}
    for item in pairs:
        key, _sep, source = item.rpartition("=")
        if not key.strip() or not source.strip():
            raise Refused("waiver_invalid", "--waiver needs ITEM=SOURCE")
        out[key.strip()] = source.strip()
    return out


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    commands = parser.add_subparsers(dest="command", required=True)
    judge = commands.add_parser("gate", help="judge one collected record")
    judge.add_argument("--record", required=True)
    judge.add_argument("--waiver", action="append", default=[],
                       metavar="ITEM=SOURCE")
    judge.add_argument("--brief-out")
    judge.add_argument("--json-out")
    ask = commands.add_parser("done", help="may this sprint's item be closed?")
    ask.add_argument("--state", required=True)
    ask.add_argument("--sprint", required=True)
    ask.add_argument("--tree", required=True,
                     help="the tree the work being closed stands on")
    ask.add_argument("--manifest", required=True,
                     help="the manifest hash that tree was measured on")
    ask.add_argument("--verdict-id", dest="verdict_id")
    args = parser.parse_args(sys.argv[1:] if argv is None else list(argv))
    try:
        for path in (getattr(args, "brief_out", None),
                     getattr(args, "json_out", None)):
            if path and not Path(path).parent.is_dir():
                raise Refused("outputs_unwritable",
                              "%s: its folder is not there" % path)
        if args.command == "gate":
            answer = gate(args.record, _waivers(args.waiver) or None)
            if args.brief_out:
                Path(args.brief_out).write_text(answer.brief + "\n", encoding="utf-8")
            if args.json_out:
                Path(args.json_out).write_text(
                    json.dumps(answer.payload(), indent=2, default=str) + "\n",
                    encoding="utf-8")
            print(answer.brief)
            return answer.code
        answer = may_close(args.state, args.sprint, args.tree, args.manifest,
                           args.verdict_id)
        print(json.dumps(answer.payload(), indent=2))
        return 0 if answer.allowed else 1
    except Refused as exc:
        print(json.dumps({"refused": exc.code, "code": exc.code,
                          "detail": exc.detail}, indent=2))
        return 2
    except AbRefused as exc:
        print(json.dumps({"refused": exc.code, "code": exc.code,
                          "detail": exc.detail}, indent=2))
        return 2
    except Exception as exc:          # never a traceback, never an exit of 1
        print(json.dumps({"refused": "internal_error", "code": "internal_error",
                          "detail": "%s: %s" % (type(exc).__name__, exc)},
                         indent=2))
        return 2


if __name__ == "__main__":
    sys.exit(main())
