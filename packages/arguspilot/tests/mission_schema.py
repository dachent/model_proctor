#!/usr/bin/env python3
"""mission_schema — what the fixture mission's data must be, checked against the tree.

The mission is data, so its schema is checked the way a schema is: every key it
may carry, every state in order, every caller a real `path:line` in this
repository, every plan and council file present and internally consistent, and
every seeded fault naming a code the runner can raise.

A problem is a typed entry, never a traceback: one bad item is named and the
others are still read (the lead's lesson 3). The validator is the one the CI test
runs, and the test's mutants show it goes red for each kind of break.

Stdlib only, Python 3.10.
"""
import json
import os
import sys
from pathlib import Path

_HERE = Path(__file__).resolve().parent
_PKG = _HERE.parent
_REPO = _PKG.parents[1]
for _path in (_REPO / "core", _REPO / "core" / "tests", _PKG, _PKG / "gov",
              _HERE):
    if str(_path) not in sys.path:
        sys.path.insert(0, str(_path))

import jira_plan  # noqa: E402
import plan_home  # noqa: E402

SCHEMA = "bvh.mission/1"
VARIANT_SCHEMA = "bvh.mission.variant/1"
MISSION_KEYS = ("schema", "mission_id", "note", "project_config", "tickets",
                "council", "settings", "scenes", "states", "owed_ids",
                "kill_states", "faults", "owed")
TICKET_KEYS = ("key", "state", "title", "lane")
STATE_KEYS = ("id", "expect", "caller", "claim")
FAULT_KEYS = ("id", "variant", "red_code", "clean_twin", "falsifies")
OWED_KEYS = ("id", "owes", "why")
VARIANT_KEYS = ("schema", "fault", "note", "red_code", "falsifies")
EXPECT = ("green", "owed")


def _problem(where, code, detail):
    return {"where": where, "code": code, "detail": detail}


def _read(path):
    try:
        return json.loads(Path(path).read_text(encoding="utf-8")), None
    except OSError as exc:
        return None, "cannot be read: %s" % exc
    except ValueError as exc:
        return None, "is not JSON: %s" % exc


def _caller_problem(repo, caller, where):
    """`path:line` must be a real file with that line, and that line must exist."""
    if not isinstance(caller, str) or caller.count(":") != 1:
        return _problem(where, "caller_shape", "%r is not path:line" % (caller,))
    name, line = caller.rsplit(":", 1)
    try:
        number = int(line)
    except ValueError:
        return _problem(where, "caller_shape", "%r has no line number" % (caller,))
    target = Path(repo) / name
    if not target.is_file():
        return _problem(where, "caller_file", "%s is not a file" % (name,))
    lines = target.read_text(encoding="utf-8", errors="replace").splitlines()
    if number < 1 or number > len(lines):
        return _problem(where, "caller_line",
                        "%s:%d is past the file's %d lines"
                        % (name, number, len(lines)))
    return None


def validate(mission_path=None, repo=None):
    """Every problem the mission's data has; an empty list is a valid mission."""
    here = Path(__file__).resolve().parent
    root = Path(mission_path).parent if mission_path else here / "fixtures" / "mission"
    repo = Path(repo or here.parents[2])
    mission_path = Path(mission_path) if mission_path else root / "mission.json"
    problems = []
    mission, why = _read(mission_path)
    if mission is None:
        return [_problem(str(mission_path), "unreadable", why)]
    unknown = sorted(set(mission) - set(MISSION_KEYS))
    if unknown:
        problems.append(_problem("mission", "unknown_key", str(unknown)))
    if mission.get("schema") != SCHEMA:
        problems.append(_problem("mission.schema", "schema",
                                 "%r is not %r" % (mission.get("schema"), SCHEMA)))
    if not str(mission.get("mission_id") or "").strip():
        problems.append(_problem("mission.mission_id", "missing", "no id"))
    tickets = mission.get("tickets") or {}
    if not isinstance(tickets, dict) or not tickets:
        problems.append(_problem("tickets", "shape", "a non-empty object"))
        tickets = {}
    for name, row in tickets.items():
        where = "tickets.%s" % name
        if not isinstance(row, dict):
            problems.append(_problem(where, "shape", "an object"))
            continue
        unknown = sorted(set(row) - set(TICKET_KEYS)
                         - {"plan", "plan_author", "draft", "revision",
                            "blocked_by", "body"})
        if unknown:
            problems.append(_problem(where, "unknown_key", str(unknown)))
        if "body" in row and not isinstance(row["body"], str):
            problems.append(_problem(where + ".body", "shape", "a string"))
        for key in ("key", "state", "title", "lane"):
            if not str(row.get(key) or "").strip():
                problems.append(_problem(where + "." + key, "missing", "empty"))
    states = mission.get("states") or []
    if not isinstance(states, list) or not states:
        problems.append(_problem("states", "shape", "a non-empty list"))
        states = []
    seen = set()
    for index, row in enumerate(states):
        where = "states[%d]" % index
        if not isinstance(row, dict):
            problems.append(_problem(where, "shape", "an object"))
            continue
        unknown = sorted(set(row) - set(STATE_KEYS) - {"owed_by"})
        if unknown:
            problems.append(_problem(where, "unknown_key", str(unknown)))
        ident = str(row.get("id") or "")
        if not ident:
            problems.append(_problem(where + ".id", "missing", "empty"))
        elif ident in seen:
            problems.append(_problem(where + ".id", "duplicate", ident))
        seen.add(ident)
        if row.get("expect") not in EXPECT:
            problems.append(_problem(where + ".expect", "value",
                                     "%r is not one of %s"
                                     % (row.get("expect"), list(EXPECT))))
        if not str(row.get("claim") or "").strip():
            problems.append(_problem(where + ".claim", "missing", "empty"))
        problem = _caller_problem(repo, row.get("caller"), where + ".caller")
        if problem is not None:
            problems.append(problem)
    owed_ids = mission.get("owed_ids")
    if not isinstance(owed_ids, list):
        problems.append(_problem("owed_ids", "shape", "a list, empty when none"))
    for row in mission.get("owed") or ():
        if not isinstance(row, dict):
            problems.append(_problem("owed", "shape", "an object"))
            continue
        unknown = sorted(set(row) - set(OWED_KEYS))
        if unknown:
            problems.append(_problem("owed", "unknown_key", str(unknown)))
        if row.get("id") not in (owed_ids or ()):
            problems.append(_problem("owed.%s" % row.get("id"), "unlisted",
                                     "not in owed_ids"))
        if not str(row.get("why") or "").strip():
            problems.append(_problem("owed.%s.why" % row.get("id"), "missing",
                                     "empty"))
    faults = mission.get("faults") or []
    if len(faults) != 3:
        problems.append(_problem("faults", "count",
                                 "%d seeded faults, the row names three"
                                 % len(faults)))
    twins = {row.get("id") for row in states}
    codes = set()
    for index, row in enumerate(faults):
        where = "faults[%d]" % index
        if not isinstance(row, dict):
            problems.append(_problem(where, "shape", "an object"))
            continue
        unknown = sorted(set(row) - set(FAULT_KEYS))
        if unknown:
            problems.append(_problem(where, "unknown_key", str(unknown)))
        variant, why = _read(root / str(row.get("variant") or "missing.json"))
        if variant is None:
            problems.append(_problem(where + ".variant", "unreadable", why))
            continue
        if variant.get("schema") != VARIANT_SCHEMA:
            problems.append(_problem(where + ".variant.schema", "schema",
                                     str(variant.get("schema"))))
        if variant.get("fault") != row.get("id"):
            problems.append(_problem(where + ".variant.fault", "mismatch",
                                     "%r is not %r" % (variant.get("fault"),
                                                       row.get("id"))))
        if variant.get("red_code") != row.get("red_code"):
            problems.append(_problem(where + ".red_code", "mismatch",
                                     "%r is not %r" % (variant.get("red_code"),
                                                       row.get("red_code"))))
        if row.get("clean_twin") not in twins:
            problems.append(_problem(where + ".clean_twin", "unknown",
                                     "%r is no state" % (row.get("clean_twin"),)))
        codes.add(row.get("red_code"))
        unknown = sorted(set(variant) - set(VARIANT_KEYS) - {"dispatch", "kill",
                                                             "resend_page"})
        if unknown:
            problems.append(_problem(where + ".variant", "unknown_key",
                                     str(unknown)))
    # the plans, the council cases and their one digest form
    documents = {}
    for name in ("owner", "generated"):
        row = tickets.get(name) or {}
        for key in ("plan", "draft", "revision"):
            rel = row.get(key)
            if not rel:
                continue
            path = root / rel
            if not path.is_file():
                problems.append(_problem("tickets.%s.%s" % (name, key), "missing",
                                         str(rel)))
                continue
            documents[rel] = jira_plan.document_text(
                path.read_text(encoding="utf-8"))
    cap = root / "plans" / "generated-cap.txt"
    if not cap.is_file():
        problems.append(_problem("plans.generated-cap", "missing", "the cap text"))
    council = mission.get("council") or {}
    for key, rel in (("challenge", "council/challenge.json"),
                     ("pass", "council/pass.json")):
        rel = council.get(key) or rel
        case, why = _read(root / rel)
        if case is None:
            problems.append(_problem("council.%s" % key, "unreadable", why))
            continue
        digest = str((case.get("artifact") or {}).get("sha256") or "")
        wanted = None
        if key == "challenge":
            wanted = documents.get((tickets.get("generated") or {}).get("draft"))
        else:
            wanted = documents.get((tickets.get("generated") or {}).get("revision"))
        if wanted is not None and digest != plan_home.digest_of(wanted):
            problems.append(_problem("council.%s" % key, "digest",
                                     "%s is not the plan's %s"
                                     % (digest[:12], plan_home.digest_of(wanted)[:12])))
    for rel in ((mission.get("settings") or {}).values()):
        if rel and not (root / rel).is_file():
            problems.append(_problem("settings", "missing", rel))
    for rel in ((mission.get("scenes") or {}).values()):
        if rel and not (root / rel).is_file():
            problems.append(_problem("scenes", "missing", rel))
    project = root / str(mission.get("project_config") or "target.json")
    if not project.is_file():
        problems.append(_problem("project_config", "missing", str(project)))
    return problems


def main(argv=None):
    import argparse
    parser = argparse.ArgumentParser(description="Check the fixture mission's data.")
    parser.add_argument("--mission", default=None)
    parser.add_argument("--repo", default=None)
    args = parser.parse_args(argv)
    problems = validate(args.mission, args.repo)
    print(json.dumps({"ok": not problems, "problems": problems}, indent=1,
                     sort_keys=True))
    return 0 if not problems else 1


if __name__ == "__main__":
    import sys
    sys.exit(main())
