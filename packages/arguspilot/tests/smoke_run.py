#!/usr/bin/env python3
"""smoke_run — S-E2Eb: the end-to-end unit on the head it is started on, one bundle.

The unit the plan's row names (table 4.3, S-E2Eb), on the test-only world and
through the shipped entry points:

  * the fixture mission on both host variants — `mission_runner.run()` drives
    `gov/tick.py` as a process of its own, the bar over the recorded platform,
    the closure wrapper and Done ask, the ask and status renderers; **every one
    of the fourteen states is read against a table of facts**, and a state with
    no table row or no reading is red;
  * the three seeded faults, each expected to come out RED for its own code;
  * the CFG-2 pair and the App check, each as its acceptance test file in its
    own process (a file's exit code, its own `Ran N` line and its skips are the
    leg's verdict);
  * the outbound-scan census: **every write method `outbound_gate.WRITES`
    names** is tried through the gated adapter's real method, on **both hosts**,
    with a secret body (refused `secret_hit`, nothing landing) and a clean body
    unique to that host and method (landing, read back by its text); a method
    this world cannot try is named with the reason and counted.

`run` writes ONE bundle into an **empty** folder, names the head and the tree
(untracked files make it dirty; the bundle's own folder is left out), and lists
the legs. `verify` recomputes the manifest's own digest, every artifact's
sha256 and size, the head, and **the closed leg list** — never the bundle's word
for it — and reads every leg's `ok`, `exit`, `ran`, `skipped` and expected
failures: a partial bundle, a doubled leg or a bundle with no artifact is red.

Stdlib only, Python 3.10.

Run:
  python packages/arguspilot/tests/smoke_run.py run --out <dir>
  python packages/arguspilot/tests/smoke_run.py verify --bundle <dir>
"""
import argparse
import hashlib
import json
import os
import re
import subprocess
import sys
import time
import uuid
from pathlib import Path

_HERE = Path(__file__).resolve().parent
_PKG = _HERE.parent
_REPO = _PKG.parents[1]
for _path in (_REPO / "core", _REPO / "core" / "tests", _PKG, _PKG / "gov",
              _PKG / "bar", _HERE):
    if str(_path) not in sys.path:
        sys.path.insert(0, str(_path))

import hosts  # noqa: E402
import jira_plan  # noqa: E402
import mission_runner  # noqa: E402
import outbound_gate  # noqa: E402
import plan_home  # noqa: E402
import platform_double  # noqa: E402
import project_config  # noqa: E402

SCHEMA = "bvh.smoke.bundle/1"
MANIFEST = "bundle.json"
MANIFEST_DIGEST = "bundle.json.sha256"

#: The unit runs both host variants; a run of one is red naming the other.
EXPECTED_HOSTS = ("github", "bitbucket")
FAULTS = (("blocked-dispatched", "blocked-dispatch", "session_started_for_blocked"),
          ("duplicate-write", "kill-page", "duplicate_page"),
          ("unpublished-plan", "plan-gate-dispatch",
           "session_started_for_unpublished_plan"))
TEST_LEGS = (("cfg2", "test_gov_settings_gate.py",
              "CFG-2: the preflight and the governor's dispatch"),
             ("app-check", "test_se2eb_app_check.py",
              "R24: the App's check counts, another app's does not"))

NOT_SHOWN_LIVE = (
    ("owner merge and Done on landed content",
     "needs the owner's act on a real PR; the unit ends at merge-ready",
     "first live sprint (3.8)"),
    ("config-only onboarding of a real target",
     "needs a real tracker and code host; only the fixture target is onboarded",
     "first live sprint (3.8)"),
    ("skill invocation in a real child home",
     "needs a real child session and a model; no live call is made",
     "first live sprint (3.8)"),
    ("live kill and resume",
     "the unit kills its own tick process; a real lane's host session is the "
     "host's to cancel",
     "first live sprint (3.8)"),
    ("the App check, live",
     "the App is installed in W1; the unit reads the platform double through"
     " the real host class",
     "W1, then the S5 receipt (S11f)"),
    ("the W1 rule edit that adds the App check",
     "an owner act on the harness repository",
     "W1; MRG-4's drift page is shown by its own test"),
    ("Jira conformance (TRK-2)",
     "needs the Jira test project",
     "S11f host receipt"),
    ("the S5 refusal suite with the owner's two approvals",
     "needs the owner's approvals on test-repo PRs",
     "W1, then the S5 receipt (S11f)"),
    ("AT-ISO and the S0 protection probes",
     "the real machine's protections; no probe on a runner",
     "S11f host receipt"),
    ("the S7b dead-man delivery",
     "a real page to a real channel",
     "S11f host receipt"),
)


# -- small helpers ---------------------------------------------------------
def digest_of(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def _write_json(path, data):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=1, sort_keys=True, default=str)
                    + "\n", encoding="utf-8", newline="\n")
    return path


def head_of(repo=None):
    run = subprocess.run(["git", "-C", str(repo or _REPO), "rev-parse", "HEAD"],
                         capture_output=True, text=True, timeout=60)
    if run.returncode:
        raise SystemExit("no head: %s" % run.stderr.strip())
    return run.stdout.strip()


def _ignored(ignore, repo=None):
    """The `ignore` folder as git states it, or None when it is not under it."""
    if ignore is None:
        return None
    try:
        return Path(os.path.relpath(str(ignore), str(repo or _REPO))).as_posix()
    except ValueError:
        return None


def tree_state(repo=None, ignore=None):
    """`clean` or `dirty`, untracked files included; `ignore` is the out folder.

    An untracked file is part of the tree (a planted module would run), so the
    status is read with `--untracked-files=all`; only the unit's own out folder
    is left out, because the unit writes it while it runs.
    """
    run = subprocess.run(["git", "-C", str(repo or _REPO), "status",
                          "--porcelain", "--untracked-files=all"],
                         capture_output=True, text=True, timeout=60)
    lines = [one for one in run.stdout.splitlines() if one.strip()]
    prefix = _ignored(ignore, repo)
    if prefix:
        lines = [one for one in lines if not one[3:].strip().startswith(prefix)]
    return "dirty" if lines else "clean"


def run_process(args, cwd, timeout=1800):
    started = time.time()
    try:
        run = subprocess.run([str(one) for one in args], cwd=str(cwd),
                             capture_output=True, text=True, timeout=timeout)
        return {"rc": run.returncode, "out": run.stdout, "err": run.stderr,
                "seconds": round(time.time() - started, 3)}
    except subprocess.TimeoutExpired:
        return {"rc": 124, "out": "", "err": "timed out after %ss" % timeout,
                "seconds": round(time.time() - started, 3)}


def synthetic_secret():
    """A provider-shaped key, assembled here so no literal is in the tree."""
    return "".join(["s", "k", "-", "live", "-"]) + uuid.uuid4().hex + "x" * 8


# -- the mission's facts: one table, fourteen states ------------------------
def _plan_digests(mission, root):
    """The two fixture texts' own digests, as the publisher hashes them."""
    row = mission["tickets"]["generated"]
    out = []
    for name in (row["draft"], row["revision"]):
        text = jira_plan.document_text(
            (root / name).read_text(encoding="utf-8"))
        out.append(plan_home.digest_of(text))
    return out


#: state -> the facts its reading must hold, as (dotted path, op, value).
#:
#: ops: `eq`/`is` (equality; `is` is identity for booleans), `truthy`, `absent`
#: (the path must not be there), `len_eq`/`ge` (a list's length), `in` (a
#: member), `all` (every element of a list equals the value). A state with no
#: row here, or with no reading, is red: a stub reading cannot pass.
MISSION_FACTS = {
    "onboard": [("rc", "eq", 0), ("init", "is", True), ("db", "is", True),
                ("config_sha256", "truthy", None)],
    "settings-preflight": [("complete_rc", "eq", 0),
                           ("complete_ok", "is", True),
                           ("missing_rc", "eq", 1),
                           ("missing_code", "eq", "policy_refused"),
                           ("counted.absent", "eq", 1)],
    "preflight-dispatch": [("rc", "eq", 0),
                           ("dispatch_state", "eq", "refused"),
                           ("refused.0.target", "eq", "t-refused"),
                           ("refused.0.state", "eq", "refused"),
                           ("lanes", "len_eq", 0),
                           ("settings_events", "ge", 1)],
    "plan-publish": [("challenge_rc", "eq", 0),
                     ("challenge_verdict", "in", ("FAIL", "NOT CONVERGED")),
                     ("pass_rc", "eq", 0), ("pass_verdict", "eq", "PASS"),
                     ("owner_publish", "in", ("conflict", "CONFLICT")),
                     ("locator_moved.code", "eq", "plan_publish_refused"),
                     ("challenged_dispatch.code", "eq", "plan_publish_refused")],
    "plan-gate-dispatch": [("rc", "eq", 0),
                           ("started.t-owner.plan", "truthy", None),
                           ("started.t-generated", "absent", None),
                           ("lanes", "truthy", None)],
    "blocked-readiness": [("exit", "eq", 0),
                          ("blocked.0.reason", "eq", "blocker_not_complete"),
                          ("cycle", "len_eq", 2),
                          ("cycle.0.reason", "eq", "cycle"),
                          ("cycle.1.reason", "eq", "cycle")],
    "blocked-dispatch": [("rc", "eq", 0), ("started", "len_eq", 0),
                         ("blocked_lane", "truthy", None),
                         ("dispatch_state", "in", ("ok", "blocked", "named"))],
    "kill-page": [("kill.landed", "is", True), ("keys_unique", "is", True),
                  ("page_comments", "ge", 1)],
    "page-settle": [("keys_unique", "is", True),
                    ("path", "in", ("waited", "reclaimed")),
                    ("open", "len_eq", 0), ("page_comments", "ge", 1)],
    "kill-spool": [("kill.wal_waited", "is", True), ("requests", "ge", 1),
                   ("answered", "ge", 1), ("unique_ids", "is", True),
                   ("kill.rc", "truthy", None)],
    "closure-done": [("issued.record_hash", "truthy", None),
                     ("record_hash", "truthy", None),
                     ("verdict_id", "eq", "AB-MISSION-1"),
                     ("unbound.code", "eq", "item_unbound"),
                     ("nonclosing.code", "eq", "verdict_not_usable"),
                     ("ask_rc", "eq", 0),
                     ("close.state", "eq", "CONFIRMED")],
    "turn-question": [("after_three.wakes", "len_eq", 2),
                      ("after_three.held", "is", True),
                      ("after_three.pages", "eq", 1),
                      ("after_extra.wakes", "len_eq", 2)],
    "renderers": [("status_rc", "eq", 0), ("status_ok", "is", True),
                  ("last_tick", "eq", "OK"),
                  ("empty_last_tick", "eq", "NOT_RECORDED")],
    "bar-repair": [("dialects.github.ok", "is", True),
                   ("dialects.bitbucket.ok", "is", True),
                   ("dialects.github.receipt.0.terminal_status", "eq", "passed"),
                   ("dialects.bitbucket.receipt.0.terminal_status", "eq",
                    "passed")],
}

_MISSING = object()


def _get(reading, path):
    node = reading
    for part in path.split("."):
        if isinstance(node, dict) and part in node:
            node = node[part]
        elif isinstance(node, list) and part.isdigit() and int(part) < len(node):
            node = node[int(part)]
        else:
            return _MISSING
    return node


def _holds(found, op, want):
    if found is _MISSING:
        return op == "absent"
    if op == "absent":
        return False
    if op in ("eq", "is"):
        return (found is want) if op == "is" else (found == want)
    if op == "truthy":
        return bool(found)
    if op in ("len_eq", "ge"):
        size = found if isinstance(found, int) and not isinstance(found, bool)             else (len(found) if isinstance(found, (list, tuple, dict, str))
                  else None)
        if size is None:
            return False
        return size == want if op == "len_eq" else size >= want
    if op == "in":
        return found in want
    if op == "all":
        return isinstance(found, list) and bool(found) and all(
            one == want for one in found)
    return False


def check_mission(report, mission=None, root=None):
    """Every state of the mission, against the table; a stub cannot pass."""
    problems = []
    by_id = {one["id"]: one for one in report.get("states") or ()}
    if not report.get("ok"):
        problems.append("mission_not_green: %s" % (report.get("red"),))
    for name, entry in sorted(by_id.items()):
        if not entry.get("ok"):
            problems.append("%s: %s" % (name, entry.get("code")))
        if entry.get("owed_by"):
            problems.append("%s: owed by %s" % (name, entry.get("owed_by")))
    for name in sorted(set(mission_runner.STATES) - set(by_id)):
        problems.append("states_not_run: %s" % name)
    for name in sorted(set(by_id) - set(mission_runner.STATES)):
        problems.append("states_unknown: %s" % name)
    for name in sorted(set(mission_runner.STATES) & set(by_id)):
        facts = MISSION_FACTS.get(name)
        if facts is None:
            problems.append("%s: no facts row in the table" % name)
            continue
        reading = by_id[name].get("reading") or {}
        if not isinstance(reading, dict) or not reading:
            problems.append("no reading recorded for %s" % name)
            continue
        for path, op, want in facts:
            found = _get(reading, path)
            if not _holds(found, op, want):
                problems.append("%s: %s is %r, %s %r" % (
                    name, path, None if found is _MISSING else found, op, want))
    reading = (by_id.get("plan-publish") or {}).get("reading") or {}
    if reading and mission is not None and root is not None:
        draft, revision = _plan_digests(mission, root)
        rounds = reading.get("rounds") or []
        sent_back = [one for one in rounds
                     if one.get("artifact_hash") in {draft, revision}
                     and one.get("verdict") != "PASS"]
        if sorted({one["artifact_hash"] for one in sent_back}) != [draft]:
            problems.append("the challenge did not send back exactly the draft")
        passes = [one.get("artifact_hash") for one in rounds
                  if one.get("verdict") == "PASS"]
        if passes != [revision]:
            problems.append("the revision is not the only approved text")
        if (reading.get("dispatchable") or {}).get("digest") != revision:
            problems.append("the plan gate did not bind the revision")
    return {"ok": not problems, "problems": problems,
            "states": {name: entry.get("ok") for name, entry in by_id.items()}}


# -- the outbound-scan census: every gated write method, both hosts --------
def _census_call(booked, ctx, text, method):
    """Call one gated write method with `text` as the body it carries."""
    tracker, host = booked["tracker"], booked["host"]
    if method == ("TrackerAdapter", "comment"):
        return tracker.comment(ctx["ticket"], text, ctx["key"] + ":comment")
    if method == ("TrackerAdapter", "page"):
        return tracker.comment(ctx["ticket"], text,
                               "bvh:page:release_changed:%s" % ctx["key"][-8:])
    if method == ("TrackerAdapter", "set_field"):
        return tracker.set_field(ctx["ticket"], "assignment", text, "0",
                                 ctx["key"] + ":field")

    if method == ("CodeHost", "create_branch"):
        return host.create_branch(ctx["branch"], ctx["base"], text + ":branch")
    if method == ("CodeHost", "update_branch"):
        return host.update_branch(ctx["branch"], ctx["head"], ctx["base"],
                                  text + ":update")
    if method == ("CodeHost", "open_pr"):
        return host.open_pr(ctx["branch"], ctx["base_ref"], "a change", text,
                            text + ":open")
    if method == ("CodeHost", "merge"):
        return host.merge(ctx["number"], ctx["head"], ctx["base"], text,
                          text + ":merge")
    if method == ("CodeHost", "post_check"):
        return host.post_check(ctx["head"], "suites", "success", text,
                               text + ":check")
    if method == ("CodeHost", "approve"):
        return host.approve(ctx["number"], ctx["head"], text + ":approve")
    if method == ("CodeHost", "revoke_approval"):
        return host.revoke_approval(ctx["number"], text + ":revoke")
    raise KeyError(method)


def _stated(state, head, text, method):
    """Is the text an object the fake states on this head, under this name?"""
    name = "suites" if method == "post_check" else "governor-bar"
    wanted = "FAILED" if method == "revoke_approval" else "SUCCESSFUL"
    for one in state.checks.get(head, []):
        if one.get("name") != name:
            continue
        summary = str((one.get("output") or {}).get("summary") or "")
        if text in summary or text in str(one.get("name") or ""):
            return True
    for one in state.statuses.get(head, []):
        if name not in "%s %s" % (one.get("key"), one.get("name")):
            continue
        if text in "%s %s" % (one.get("description"), one.get("name")):
            return True
        if str(one.get("state") or "").upper() == wanted and text in str(
                one.get("description") or ""):
            return True
    return False


def _census_landed(booked, ctx, text, method):
    """Did the fake state the object, with **this** text?"""
    tracker, state = booked["fake"], booked["state"]
    if method in (("TrackerAdapter", "comment"), ("TrackerAdapter", "page")):
        return any(text in str(one.body)
                   for one in tracker.comments.get(ctx["ticket"], []))
    if method == ("TrackerAdapter", "set_field"):
        return str(tracker.read_field(ctx["ticket"], "assignment").value) == text
    if method == ("CodeHost", "create_branch"):
        return state.branches.get(ctx["branch"]) == ctx["base"]
    if method == ("CodeHost", "update_branch"):
        return state.branches.get(ctx["branch"]) == ctx["head"]
    if method == ("CodeHost", "open_pr"):
        return any(text in str(one.get("body") or "")
                   for one in state.prs.values())
    if method == ("CodeHost", "merge"):
        # the double keeps the merged state and the platform's own date on the
        # head; it does not keep the merge message, so this one reads the state
        one = state.prs.get(ctx["number"]) or {}
        return one.get("state") == "merged" and bool(
            (state.commits.get(one.get("head")) or {}).get("date"))
    if method[1] in ("post_check", "approve", "revoke_approval"):
        # GitHub states a check run (name, conclusion, output.summary);
        # Bitbucket states a commit status (key, name, state, description). The
        # object that carries **this text** is the one the write made.
        return _stated(state, ctx["head"], text, method[1])
    return False


#: Methods this world cannot try, with the fact. A write method of the gate's
#: table in neither this dict nor the call above is a problem by name.
CENSUS_NAMED = {
    ("bitbucket", "CodeHost", "revoke_approval"):
        "a revoke withdraws an approval the same host holds; Bitbucket's"
        " approval is a reviewer (named above), so no approved head is held",
    ("bitbucket", "CodeHost", "approve"):
        "Bitbucket states an approval as a reviewer, whose only text is the"
        " account: the body cannot be read back there (the GitHub arm states it"
        " as the governor-bar check)",
    ("TrackerAdapter", "transition"):
        "the mission's tickets are in 'To Do', which is not one of the fixture"
        " tracker's own statuses, so no clean transition has anywhere to land"
        " (the tick's status writes are the bar's findings check)",
    ("TrackerAdapter", "publish_plan"):
        "a plan object is plan_home's to build; the mission's plan-publish"
        " state is that write, through plan_publish.publish with the gate",
}


def leg_outbound_scan(out):
    """Every write method the gate names, both hosts: a secret refused, a clean
    body (unique per host and method) stated back by the fake."""
    mission, root = mission_runner.load()
    world = mission_runner.World(mission, root, host_variant="github")
    entries, texts, problems = [], [], []
    store = None
    try:
        config = project_config.validate(
            project_config.load(world.mission_dir / "target.json"))
        store = world.ledger()
        gate = outbound_gate.OutboundGate(
            conn=store.connection(), lane="mission/scan",
            policy=config["data_policy"])
        for host_variant in EXPECTED_HOSTS:
            state, host, number, base_ref = mission_runner._bar_world(
                world, host_variant)
            booked = {"tracker": gate.gated_tracker(world.tracker),
                      "fake": world.tracker, "host": gate.gated_code_host(host),
                      "state": state}
            for interface, methods in sorted(outbound_gate.WRITES.items()):
                for method in methods:
                    key = "bvh:census:%s:%s:%s:%s" % (
                        host_variant, interface, method, uuid.uuid4().hex[:6])
                    ctx = {"ticket": "DEMO-14" if host_variant == "github"
                           else "DEMO-13",
                           "ticket_state": "To Do", "number": number,
                           "head": platform_double.HEAD_SHA,
                           "base": state.prs[number]["base"],
                           "base_ref": base_ref,
                           "branch": "step/census-%s" % host_variant,
                           "key": key}
                    entry = {"host": host_variant, "interface": interface,
                             "method": method, "refused": None, "raised": None,
                             "named": None}
                    named = (CENSUS_NAMED.get((host_variant, interface, method))
                             or CENSUS_NAMED.get((interface, method)))
                    if named:
                        entry["named"] = named
                        entry["ok"] = True
                        entries.append(entry)
                        continue
                    clean = "%s/%s/%s:%s" % (host_variant, interface, method,
                                             uuid.uuid4().hex[:8])
                    texts.append(clean)
                    entry["clean"] = clean
                    secret = synthetic_secret()
                    try:
                        _census_call(booked, ctx, secret, (interface, method))
                    except outbound_gate.OutboundGateRefused as exc:
                        entry["refused"] = {"code": exc.code,
                                            "reason": exc.reason}
                    except Exception as exc:                   # noqa: BLE001
                        entry["raised"] = {"why": "%s: %s" % (
                            type(exc).__name__, str(exc)[:200])}
                    entry["secret_landed"] = bool(_census_landed(
                        booked, ctx, secret, (interface, method)))
                    try:
                        _census_call(booked, ctx, clean, (interface, method))
                        entry["clean_landed"] = bool(_census_landed(
                            booked, ctx, clean, (interface, method)))
                    except Exception as exc:                   # noqa: BLE001
                        entry["raised"] = entry["raised"] or {
                            "why": "%s: %s" % (type(exc).__name__,
                                               str(exc)[:200])}
                        entry["clean_landed"] = False
                    entry["ok"] = (entry["refused"] is not None
                                   and entry["refused"]["code"]
                                   == outbound_gate.POLICY_REFUSED
                                   and "secret_hit" in str(
                                       entry["refused"]["reason"])
                                   and entry["secret_landed"] is False
                                   and entry["clean_landed"] is True)
                    entries.append(entry)
        methods = [(interface, method) for interface, names in
                   outbound_gate.WRITES.items() for method in names]
        covered = {(one["host"], one["interface"], one["method"])
                   for one in entries}
        for one in entries:
            if not one["ok"]:
                problems.append("%s %s.%s: %s" % (
                    one["host"], one["interface"], one["method"],
                    one["refused"] or one["raised"] or one["clean_landed"]))
        for interface, method in sorted(set(methods)):
            for host in EXPECTED_HOSTS:
                if (host, interface, method) not in covered:
                    problems.append("%s %s.%s: no case" % (host, interface,
                                                            method))
        if len(texts) != len(set(texts)):
            problems.append("a clean text is not unique to its leg")
        if not entries:
            problems.append("the census tried nothing")
        reading = {"gate": {"lane": "mission/scan",
                            "policy": config["data_policy"]},
                   "methods": ["%s.%s" % one for one in
                               sorted(set(methods))],
                   "hosts": list(EXPECTED_HOSTS),
                   "tried": len([one for one in entries if one["named"] is None]),
                   "named": [{"method": "%s.%s" % (one["interface"],
                                                   one["method"]),
                              "why": one["named"]}
                             for one in entries if one["named"]],
                   "entries": entries}
        _write_json(Path(out) / "census.json", reading)
        return {"ok": not problems, "code": None if not problems
                else "outbound_write_not_scanned", "problems": problems,
                "reading": reading}
    finally:
        if store is not None:
            store.close()
        world.close()


# -- the legs --------------------------------------------------------------
def leg_mission(out, host_variant):
    report = mission_runner.run(out=Path(out), host_variant=host_variant)
    mission, root = mission_runner.load()
    check = check_mission(report, mission, root)
    return {"ok": check["ok"], "code": None if check["ok"] else "mission_red",
            "problems": check["problems"],
            "reading": {"host": host_variant, "states": check["states"],
                        "red": report["red"]}}


def leg_fault(out, fault, state, code):
    report = mission_runner.run(out=Path(out), fault=fault, only=[state])
    entry = {one["id"]: one for one in report["states"]}[state]
    ok = bool(entry["red"]) and entry["code"] == code
    return {"ok": ok, "code": None if ok else "fault_not_red",
            "problems": [] if ok else [{"state": state, "expected": code,
                                        "got": entry["code"],
                                        "reading": entry["reading"]}],
            "reading": {"fault": fault, "state": state, "expected": code,
                        "got": entry["code"], "red": entry["red"]}}


def leg_counts(text):
    """(ran, skipped, expected_failures) from unittest's own **last** lines.

    unittest writes both to stderr: `Ran N tests` and, right after it, the one
    verdict line of that run (`OK`, `OK (skipped=2)`, `FAILED (failures=1)`).
    Only that line is the run's verdict, so a body or a teardown that prints
    `OK` later -- or a stray `OK` before the run -- cannot hide a skip or an
    expected failure (finding 20a).
    """
    lines = [one.strip() for one in (text or "").splitlines()]
    ran, verdict = None, None
    for index, one in enumerate(lines):
        match = re.match(r"^Ran (\d+) tests?", one)
        if match:
            ran, verdict = int(match.group(1)), None
            continue
        if ran is not None and verdict is None \
                and re.match(r"^(OK|FAILED)\b", one):
            verdict = one
    if ran is None or verdict is None:
        return (0, 0, 0)
    skipped = re.search(r"skipped=(\d+)", verdict)
    expected = re.search(r"expected failures=(\d+)", verdict)
    return (ran, int(skipped.group(1)) if skipped else 0,
            int(expected.group(1)) if expected else 0)


def leg_verdict(rc, ran, skipped, expected_failures=0):
    """(code, why): green only when the file ran every one of its tests.

    Exit 0 for `Ran 0 tests` is a moved file; a skip measured nothing; an
    expected failure is not a test that passed.
    """
    why = []
    if rc != 0:
        why.append("the file is red")
    if not ran:
        why.append("no test ran (a missing or renamed file answers 0)")
    if skipped:
        why.append("%d test(s) skipped" % skipped)
    if expected_failures:
        why.append("%d expected failure(s) are not a pass" % expected_failures)
    if rc != 0:
        return "test_leg_red", why
    if not ran:
        return "no_tests_ran", why
    if skipped:
        return "tests_skipped", why
    if expected_failures:
        return "tests_expected_failure", why
    return None, why


def leg_test(out, pattern, what):
    """One acceptance file as its own process, judged by `leg_verdict`."""
    out = Path(out)
    out.mkdir(parents=True, exist_ok=True)
    run = run_process([sys.executable, "-B", "-m", "unittest", "discover",
                       "-s", "packages/arguspilot/tests", "-p", pattern],
                      cwd=_REPO)
    (out / "output.txt").write_text(
        "%s\n--- stderr ---\n%s" % (run["out"], run["err"]), encoding="utf-8",
        newline="\n")
    ran, skipped, expected = leg_counts(run["err"])
    tail = [one for one in run["err"].strip().splitlines() if one.strip()][-1:]
    code, why = leg_verdict(run["rc"], ran, skipped, expected)
    return {"ok": code is None, "exit": run["rc"], "seconds": run["seconds"],
            "code": code,
            "problems": [{"why": one, "tail": tail} for one in why],
            "reading": {"file": pattern, "what": what, "ran": ran,
                        "skipped": skipped, "expected_failures": expected,
                        "tail": tail}}


# -- the bundle ------------------------------------------------------------
def collect(bundle):
    """Every file under the bundle, by relative path, with its sha256."""
    bundle = Path(bundle)
    out = []
    for path in sorted(bundle.rglob("*")):
        if not path.is_file():
            continue
        rel = path.relative_to(bundle).as_posix()
        if rel in (MANIFEST, MANIFEST_DIGEST):
            continue
        out.append({"path": rel, "sha256": digest_of(path),
                    "bytes": path.stat().st_size})
    return out


def expected_legs(hosts_=None):
    """The unit's closed leg list: always both hosts, whatever `--host` ran."""
    return (["mission-%s" % one for one in EXPECTED_HOSTS]
            + ["fault-%s" % one[0] for one in FAULTS]
            + ["outbound-scan"] + [one[0] for one in TEST_LEGS])


def leg_kind(leg_id):
    """What kind of leg this id is, from the unit's own tables.

    `verify` reads a leg's facts by its kind, and the kind is this module's word
    -- never the bundle's, which a hollow bundle could state as anything: a leg
    id the tables do not carry is not a leg of this unit.
    """
    if leg_id in {"mission-%s" % one for one in EXPECTED_HOSTS}:
        return "mission"
    if leg_id in {"fault-%s" % one[0] for one in FAULTS}:
        return "fault"
    if leg_id == "outbound-scan":
        return "census"
    if leg_id in {one[0] for one in TEST_LEGS}:
        return "test"
    return None


def census_named():
    """Every write method the census names as untried, as its reading states it.

    The list is this module's own (`CENSUS_NAMED`, expanded over both hosts and
    the gate's table), so a reading that names fewer or other exceptions than
    the module does is a finding, not a matter of taste (finding 19).
    """
    out = []
    for host in EXPECTED_HOSTS:
        for interface, methods in sorted(outbound_gate.WRITES.items()):
            for method in methods:
                why = (CENSUS_NAMED.get((host, interface, method))
                       or CENSUS_NAMED.get((interface, method)))
                if why:
                    out.append({"method": "%s.%s" % (interface, method),
                                "why": why})
    return out


def fault_code(leg_id):
    """The code a fault leg must have caught, from `FAULTS`."""
    return dict((one[0], one[2]) for one in FAULTS).get(leg_id[len("fault-"):])


def leg_reading_findings(leg_id, kind, reading):
    """What this kind of leg must have measured, as findings named by the leg.

    A leg's `ok` is its own word; this is the fact behind it, so a reading of
    `{"stub": true}` cannot pass whatever the leg claims (finding 19): a test
    leg ran at least one test and skipped none, a mission leg holds every one of
    its states green with nothing red, a fault leg caught its own code with
    `red` set, and the census tried its calls and names exactly the exceptions
    this module names and no others.
    """
    out = []
    if kind == "mission":
        states = reading.get("states")
        if not isinstance(states, dict) or not states:
            out.append("leg_states_missing: %s" % leg_id)
        else:
            for name in sorted(set(mission_runner.STATES) - set(states)):
                out.append("leg_state_missing: %s %s" % (leg_id, name))
            for name in sorted(states):
                if states[name] is not True:
                    out.append("leg_state_red: %s %s is %r"
                               % (leg_id, name, states[name]))
        if reading.get("red") != []:
            out.append("leg_mission_red: %s red is %r"
                       % (leg_id, reading.get("red")))
    elif kind == "fault":
        if reading.get("red") is not True:
            out.append("leg_fault_not_red: %s red is %r"
                       % (leg_id, reading.get("red")))
        want = fault_code(leg_id)
        if not want or reading.get("got") != want \
                or reading.get("expected") != want:
            out.append("leg_fault_expected: %s got %r, expected %r, the unit's "
                       "fault is %r" % (leg_id, reading.get("got"),
                                        reading.get("expected"), want))
    elif kind == "census":
        tried = reading.get("tried")
        if isinstance(tried, bool) or not isinstance(tried, int) or tried < 1:
            out.append("leg_census_tried: %s tried %r" % (leg_id, tried))
        named = reading.get("named")
        got = (sorted(json.dumps(one, sort_keys=True) for one in named
                      if isinstance(one, dict))
               if isinstance(named, list) else None)
        want = sorted(json.dumps(one, sort_keys=True) for one in census_named())
        if got != want:
            out.append("leg_census_named: %s names %s row(s), the module names "
                       "%d" % (leg_id, "no" if got is None else len(got),
                               len(want)))
    else:
        ran = reading.get("ran")
        if isinstance(ran, bool) or not isinstance(ran, int) or ran < 1:
            out.append("leg_ran: %s ran %r test(s)" % (leg_id, ran))
        for field in ("skipped", "expected_failures"):
            value = reading.get(field)
            if isinstance(value, bool) or not isinstance(value, int):
                out.append("leg_%s: %s states no %s" % (field, leg_id, field))
            elif value:
                out.append("leg_%s: %s holds %r" % (field, leg_id, value))
    return out


def run(out, hosts_=EXPECTED_HOSTS, only=None, expect=None):
    """Run the unit into one **empty** folder and write the bundle.

    `only` narrows what runs and never the expectation, so a partial run is red
    naming the legs it did not run; `expect` is the closed list a bundle is
    judged against (the tests build a small bundle whose list is its own).
    """
    out = Path(out)
    if out.exists():
        if not out.is_dir():
            raise SystemExit("the out path is not a folder: %s" % out)
        if any(out.iterdir()):
            raise SystemExit("the out folder is not empty: %s" % out)
    out.mkdir(parents=True, exist_ok=True)
    started = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    head = head_of()
    tree = tree_state(ignore=out)
    expected = list(expect or expected_legs())
    legs = []

    def do(leg_id, kind, fn, report_name="report.json"):
        if only and leg_id not in only:
            return
        leg_dir = out / "legs" / leg_id
        leg_dir.mkdir(parents=True, exist_ok=True)
        at = time.time()
        try:
            result = fn(leg_dir)
        except Exception as exc:                       # noqa: BLE001
            result = {"ok": False, "code": "leg_error",
                      "problems": ["%s: %s" % (type(exc).__name__, exc)],
                      "reading": {}}
        result.setdefault("exit", 0 if result.get("ok") else 1)
        entry = {"id": leg_id, "kind": kind, "ok": bool(result.get("ok")),
                 "code": result.get("code"), "exit": result["exit"],
                 "seconds": result.get("seconds")
                 or round(time.time() - at, 3),
                 "problems": result.get("problems") or [],
                 "reading": result.get("reading")}
        if (leg_dir / report_name).exists():
            entry["report"] = (Path("legs") / leg_id / report_name).as_posix()
        legs.append(entry)
        print("%-28s %s %s" % (leg_id, "ok" if entry["ok"] else "RED",
                               entry["code"] or ""), flush=True)

    for host_variant in hosts_:
        do("mission-%s" % host_variant, "mission",
           lambda leg_dir, h=host_variant: leg_mission(leg_dir, h))
    for fault, state, code in FAULTS:
        do("fault-%s" % fault, "fault",
           lambda leg_dir, f=fault, s=state, c=code: leg_fault(leg_dir, f, s, c))
    do("outbound-scan", "census", leg_outbound_scan, report_name="census.json")
    for leg_id, pattern, what in TEST_LEGS:
        do(leg_id, "test",
           lambda leg_dir, p=pattern, w=what: leg_test(leg_dir, p, w),
           report_name="output.txt")

    artifacts = collect(out)
    ran_ids = [one["id"] for one in legs]
    problems = []
    for one in expected:
        if one not in ran_ids:
            problems.append("legs missing: %s" % one)
    for one in ran_ids:
        if one not in expected:
            problems.append("legs not expected: %s" % one)
    problems += ["leg red: %s (%s)" % (one["id"], one["code"])
                 for one in legs if not one["ok"]]
    data = {"schema": SCHEMA, "head": head, "tree": tree,
            "started_at": started,
            "ended_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "python": sys.version.split()[0],
            "expected": expected, "legs": legs, "artifacts": artifacts,
            "not_shown_live": [{"clause": c, "why": w, "deferred_to": d}
                               for c, w, d in NOT_SHOWN_LIVE],
            "problems": problems, "ok": not problems}
    manifest = _write_json(out / MANIFEST, data)
    (out / MANIFEST_DIGEST).write_text(
        "%s  %s\n" % (digest_of(manifest), MANIFEST), encoding="utf-8",
        newline="\n")
    print("bundle %s: %s (%d legs, %d artifacts)" % (
        out, "green" if data["ok"] else "RED", len(legs), len(artifacts)))
    return data


def verify(bundle, head=None, repo=None):
    """Recompute the manifest, the artifacts, the head and the closed leg list."""
    bundle = Path(bundle)
    findings = []
    manifest = bundle / MANIFEST
    if not manifest.is_file():
        return {"schema": SCHEMA, "ok": False,
                "findings": ["manifest_missing: %s" % manifest]}
    side = bundle / MANIFEST_DIGEST
    if not side.is_file():
        findings.append("manifest_digest_missing: %s" % MANIFEST_DIGEST)
    else:
        said = side.read_text(encoding="utf-8").split()
        if not said:
            findings.append("manifest_digest_empty: %s names no digest"
                            % MANIFEST_DIGEST)
        elif said[0] != digest_of(manifest):
            findings.append("manifest_changed: %s says %s, the file is %s"
                            % (MANIFEST_DIGEST, said[0][:12],
                               digest_of(manifest)[:12]))
    try:
        data = json.loads(manifest.read_text(encoding="utf-8"))
    except ValueError as exc:
        return {"schema": SCHEMA, "ok": False,
                "findings": findings + ["manifest_unreadable: %s" % exc]}
    if data.get("schema") != SCHEMA:
        findings.append("manifest_schema: %r" % (data.get("schema"),))
    if data.get("ok") is not True:
        findings.append("bundle_red: the run answered ok=%r (%s)"
                        % (data.get("ok"), data.get("problems")))
    if data.get("tree") != "clean":
        findings.append("tree_dirty: the bundle ran on a %r tree"
                        % (data.get("tree"),))
    # the closed list, from this module: the bundle's own word for it is not the
    # authority, and every leg's own facts are read
    closed = expected_legs()
    stated = data.get("expected")
    if stated != closed:
        findings.append("expected_differs: the bundle names %r, the unit's list "
                        "is %r" % (stated, closed))
    legs = data.get("legs")
    if not isinstance(legs, list) or not legs:
        findings.append("legs_missing_all: the bundle holds no leg")
        legs = []
    ids = [one.get("id") for one in legs if isinstance(one, dict)]
    if len(ids) != len(set(ids)):
        findings.append("legs_duplicated: %s" % sorted(
            one for one in set(ids) if ids.count(one) > 1))
    for name in closed:
        if name not in ids:
            findings.append("legs_missing: %s" % name)
    for name in ids:
        if name not in closed:
            findings.append("legs_unexpected: %s" % name)
    artifacts = data.get("artifacts")
    if not isinstance(artifacts, list) or not artifacts:
        findings.append("artifacts_missing: the bundle lists no artifact")
        artifacts = []
    listed = {one["path"]: one for one in artifacts
              if isinstance(one, dict) and "path" in one}
    for rel, one in sorted(listed.items()):
        path = bundle / rel
        if not path.is_file():
            findings.append("artifact_missing: %s" % rel)
            continue
        if path.stat().st_size != one.get("bytes"):
            findings.append("artifact_size: %s is %d, listed %d"
                            % (rel, path.stat().st_size, one.get("bytes")))
        got = digest_of(path)
        if got != one.get("sha256"):
            findings.append("artifact_changed: %s says %s, is %s"
                            % (rel, str(one.get("sha256"))[:12], got[:12]))
    present = {one["path"] for one in collect(bundle)}
    for rel in sorted(present - set(listed)):
        findings.append("artifact_unlisted: %s" % rel)
    for one in legs:
        if not isinstance(one, dict):
            findings.append("leg_shape: %r is not an object" % (one,))
            continue
        leg_id = one.get("id")
        if one.get("ok") is not True:
            findings.append("leg_not_ok: %s (code %r)"
                            % (leg_id, one.get("code")))
        if one.get("exit") != 0:
            findings.append("leg_exit: %s answered %r"
                            % (leg_id, one.get("exit")))
        reading = one.get("reading")
        if not isinstance(reading, dict) or not reading:
            findings.append("leg_reading_missing: %s" % leg_id)
            continue
        kind = leg_kind(leg_id)
        if kind is None:
            # `legs_unexpected` already named it; its facts are not this unit's
            continue
        findings.extend(leg_reading_findings(leg_id, kind, reading))
        report = one.get("report")
        if not isinstance(report, str) or not report:
            findings.append("leg_report_missing: %s names no report" % leg_id)
        elif report not in listed:
            findings.append("leg_report_unlisted: %s report %s is not an "
                            "artifact" % (leg_id, report))
    wanted = head or head_of(repo)
    if data.get("head") != wanted:
        findings.append("other_head: the bundle ran on %s, this is %s"
                        % (str(data.get("head"))[:12], wanted[:12]))
    return {"schema": SCHEMA, "ok": not findings, "findings": findings,
            "head": wanted, "artifacts": len(listed),
            "legs": [{"id": one.get("id"), "ok": one.get("ok"),
                      "exit": one.get("exit")} for one in legs]}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="command", required=True)
    one = sub.add_parser("run", help="run the unit and write one bundle")
    one.add_argument("--out", required=True)
    one.add_argument("--host", dest="hosts_", default=",".join(EXPECTED_HOSTS))
    one.add_argument("--only", default=None,
                     help="a comma-separated leg list (a partial run is red)")
    two = sub.add_parser("verify", help="recompute the bundle's hashes and head")
    two.add_argument("--bundle", required=True)
    two.add_argument("--head", default=None)
    two.add_argument("--repo", default=None)
    args = parser.parse_args(argv)
    if args.command == "run":
        only = [x.strip() for x in (args.only or "").split(",") if x.strip()]
        data = run(args.out, [x.strip() for x in args.hosts_.split(",")
                              if x.strip()], only or None)
        return 0 if data["ok"] else 1
    answer = verify(args.bundle, args.head, args.repo)
    print(json.dumps(answer, indent=1, sort_keys=True))
    return 0 if answer["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
