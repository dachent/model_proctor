#!/usr/bin/env python3
"""smoke_run — S-E2Eb: the end-to-end unit on the head it is started on, one bundle.

The unit the plan's row names (table 4.3, S-E2Eb), on the test-only world and
through the shipped entry points:

  * the fixture mission on both host variants — `mission_runner.run()` drives
    `gov/tick.py` as a process of its own, the bar over the recorded platform,
    the closure wrapper and Done ask, the ask and status renderers; the states'
    own readings are the evidence;
  * the three seeded faults, each expected to come out RED for its own code
    when it is let through;
  * the generated plan's challenge, the blocked ticket, the two kills, the page
    settle and the repair — the mission's own states, read here for the cell;
  * the CFG-2 pair and the App check, each as its acceptance test file in its
    own process (a file's exit code is the leg's exit code);
  * the outbound-scan census: for every write kind the governor uses, a body
    carrying a secret shape is refused by the shipped gate with `secret_hit` and
    the fake receives nothing; its clean twin lands.

`run` writes ONE bundle: every artifact with its sha256, the head it ran on, each
leg's exit code, and the list of legs not shown live. `verify` recomputes the
hashes, the sizes and the head; a changed byte, a missing file and another head
are each a named refusal.

Stdlib only, Python 3.10.

Run:
  python packages/arguspilot/tests/smoke_run.py run --out <dir>
  python packages/arguspilot/tests/smoke_run.py verify --bundle <dir>
"""
import argparse
import hashlib
import json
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
import scan_engine  # noqa: E402
import state_schema  # noqa: E402

SCHEMA = "bvh.smoke.bundle/1"
MANIFEST = "bundle.json"
MANIFEST_DIGEST = "bundle.json.sha256"

#: The three seeded faults: the state each turns red, and the code it must carry.
FAULTS = (("blocked-dispatched", "blocked-dispatch", "session_started_for_blocked"),
          ("duplicate-write", "kill-page", "duplicate_page"),
          ("unpublished-plan", "plan-gate-dispatch",
           "session_started_for_unpublished_plan"))

#: Acceptance tests the unit runs as their own process; the exit code is the leg's.
TEST_LEGS = (("cfg2", "test_gov_settings_gate.py",
              "CFG-2: the preflight and the governor's dispatch, refused and its twin"),
             ("app-check", "test_se2eb_app_check.py",
              "R24: the App's check counts, another app's does not"))

#: What one CI unit on the fake adapter cannot show. The cell's own four (plan
#: 3.8), then what S-E2Eb's table found; each is deferred, never simulated.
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
     "the unit kills its own tick process; a real lane's host session is the"
     " host's to cancel",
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


def tree_state(repo=None):
    """`clean` or `dirty`: untracked files are the bundle's own, not the tree's."""
    run = subprocess.run(["git", "-C", str(repo or _REPO), "status", "--porcelain",
                          "--untracked-files=no"],
                         capture_output=True, text=True, timeout=60)
    return "dirty" if run.stdout.strip() else "clean"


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


# -- the mission's own readings, for the cell's clauses --------------------
def _plan_digests(mission, root):
    """The two fixture texts' own digests, as the publisher hashes them."""
    row = mission["tickets"]["generated"]
    out = []
    for name in (row["draft"], row["revision"]):
        text = jira_plan.document_text(
            (root / name).read_text(encoding="utf-8"))
        out.append(plan_home.digest_of(text))
    return out


def check_mission(report, mission=None, root=None):
    """The cell's clauses, read from the states the mission wrote.

    A clause whose reading is absent is a problem **by name**: an empty reading
    is not "nothing to check", it is the state having written nothing, and a
    check that skips itself on an empty reading would pass a run that measured
    none of the cell's clauses.
    """
    problems = []
    by_id = {one["id"]: one for one in report["states"]}
    if not report["ok"]:
        problems.append("mission_not_green: %s" % (report["red"],))
    for name, entry in sorted(by_id.items()):
        if not entry["ok"]:
            problems.append("%s: %s" % (name, entry["code"]))
        if entry["owed_by"]:
            problems.append("%s: owed by %s" % (name, entry["owed_by"]))
    missing = set(mission_runner.STATES) - set(by_id)
    if missing:
        problems.append("states_not_run: %s" % sorted(missing))

    readings = {}
    for name in ("blocked-dispatch", "kill-page", "page-settle", "plan-publish",
                 "bar-repair"):
        reading = (by_id.get(name) or {}).get("reading") or {}
        readings[name] = reading
        if not reading:
            problems.append("no reading recorded for %s" % name)

    reading = readings["blocked-dispatch"]
    if reading.get("started"):
        problems.append("blocked ticket dispatched: %s" % (reading["started"],))
    if reading.get("blocked_lane") and any(
            reading["blocked_lane"] in one for one in reading.get("lanes") or ()):
        problems.append("blocked lane started: %s" % (reading.get("lanes"),))

    reading = readings["kill-page"]
    if reading and not (reading.get("kill") or {}).get("landed"):
        problems.append("the kill did not land inside the write")
    if reading and not reading.get("keys_unique"):
        problems.append("a duplicate page key after the kill")
    # the settle is `page-settle`'s own reading: its own checks require that no
    # intent is left open after the lease's end and that every key is written
    # once, and the loop above requires that state green.

    reading = readings["plan-publish"]
    if reading and mission is not None and root is not None:
        draft, revision = _plan_digests(mission, root)
        published = {draft, revision}
        rounds = reading.get("rounds") or []
        sent_back = [one for one in rounds
                     if one["artifact_hash"] in published
                     and one["verdict"] != "PASS"]
        if sorted({one["artifact_hash"] for one in sent_back}) != [draft]:
            problems.append("the challenge did not send back exactly the draft")
        passes = [one["artifact_hash"] for one in rounds
                  if one["verdict"] == "PASS"]
        if passes != [revision]:
            problems.append("the revision is not the only approved text")
        if "dispatched" in (reading.get("challenged_dispatch") or {}):
            problems.append("the sent-back plan dispatched")
        if (reading.get("dispatchable") or {}).get("digest") != revision:
            problems.append("the plan gate did not bind the revision")
    return {"ok": not problems, "problems": problems,
            "states": {name: entry["ok"] for name, entry in by_id.items()}}


# -- the outbound-scan census ----------------------------------------------
def _code_host():
    """The bar's own GitHub class over the recorded platform (its fixture)."""
    state = platform_double.platform()
    return state, hosts.GitHubHost(platform_double.github(state),
                                   platform_double.REPO,
                                   principal=platform_double.APP)


#: The write kinds the ledger speaks (`state_schema.REMOTE_WRITE_KINDS`), each
#: either tried here or named with the reason this world cannot try it. A kind
#: in the ledger's table that is in neither is a problem by name, so a new kind
#: cannot enter the product without this leg saying something about it.
CENSUS_TRIED = ("comment", "page", "status_write", "pr_open", "approval",
                "pr_merge", "field_write")
CENSUS_NAMED = {
    "plan_publish": "the plan publisher writes through plan_publish.publish with"
                    " the gate in hand; the mission's plan-publish state is that"
                    " write",
    "prompt": "the session host's prompt, not an adapter method",
    "push": "a lane's git push, not an adapter method",
    "anchor_post": "anchor.py posts it as a comment carrying the anchor's key",
    "custody_export": "a custody file write, not an adapter method",
}


def leg_outbound_scan(out):
    """Every write kind the ledger speaks is scanned, and the fake says so."""
    mission, root = mission_runner.load()
    world = mission_runner.World(mission, root, host_variant="github")
    store = None
    try:
        config = project_config.validate(
            project_config.load(world.mission_dir / "target.json"))
        store = world.ledger()
        gate = outbound_gate.OutboundGate(
            conn=store.connection(), lane="mission/scan",
            policy=config["data_policy"])
        tracker = gate.gated_tracker(world.tracker)
        state, host = _code_host()
        head = platform_double.HEAD_SHA
        state.branches["step/7"] = head
        code_host = gate.gated_code_host(host)
        ticket = mission["tickets"]["blocker"]["key"]
        key = "bvh:scan:%s" % uuid.uuid4().hex[:8]
        clean = "a hand-written line, %s\n" % uuid.uuid4().hex[:6]

        def comment_landed(body):
            return any(body in str(one.body)
                       for one in world.tracker.comments.get(ticket, []))

        def check_landed(body):
            return any(one.get("name") == "suites"
                       for one in state.checks.get(head, []))

        def pr_landed(body):
            return any(body in str(one.get("body") or "")
                       for one in state.prs.values())

        def field_landed(body):
            return str(world.tracker.read_field(
                ticket, "assignment").value) == body

        def approval_landed(body):
            return any(one.get("name") == "governor-bar"
                       for one in state.checks.get(head, []))

        def merge_landed(body):
            return any(one.get("state") == "merged"
                       for one in state.prs.values())

        writes = (
            {"kind": "comment",
             "call": lambda body: tracker.comment(ticket, body, key + ":c"),
             "landed": comment_landed},
            {"kind": "page",
             "call": lambda body: tracker.comment(
                 ticket, body, "bvh:page:release_changed:%s" % key[-8:]),
             "landed": comment_landed},
            {"kind": "status_write",
             "call": lambda summary: code_host.post_check(
                 head, "suites", "success", summary, key + ":k"),
             "landed": check_landed},
            {"kind": "pr_open",
             "call": lambda body: code_host.open_pr(
                 "step/7", platform_double.BASE_BRANCH, "a change", body,
                 key + ":p"),
             "landed": pr_landed},
            {"kind": "approval",
             "call": lambda body: code_host.approve(
                 max(state.prs), head, key + ":a:" + body),
             "landed": approval_landed},
            {"kind": "pr_merge",
             "call": lambda body: code_host.merge(
                 max(state.prs), head, state.prs[max(state.prs)]["base"], body,
                 key + ":m"),
             "landed": merge_landed},
            {"kind": "field_write",
             "call": lambda value: tracker.set_field(
                 ticket, "assignment", value, "0", key + ":f"),
             "landed": field_landed},
        )
        secret = synthetic_secret()
        entries = []
        for one in writes:
            entry = {"kind": one["kind"], "refused": None, "raised": None}
            try:
                one["call"](secret)
            except outbound_gate.OutboundGateRefused as exc:
                entry["refused"] = {"code": exc.code, "field": exc.field,
                                    "reason": exc.reason}
            except Exception as exc:                   # noqa: BLE001
                # a write the gate let through can fail at the fake (a duplicate
                # of the same key): the entry is red by name, never a leg error
                entry["raised"] = {"code": getattr(exc, "code", None),
                                   "detail": str(exc)[:200]}
            entry["secret_landed"] = bool(one["landed"](secret))
            try:
                one["call"](clean)
            except Exception as exc:                   # noqa: BLE001
                entry["raised"] = entry["raised"] or {
                    "code": getattr(exc, "code", None),
                    "detail": str(exc)[:200]}
            entry["clean_landed"] = bool(one["landed"](clean))
            entry["ok"] = (entry["refused"] is not None
                           and entry["raised"] is None
                           and entry["refused"]["code"] == outbound_gate.POLICY_REFUSED
                           and "secret_hit" in str(entry["refused"]["reason"])
                           and entry["secret_landed"] is False
                           and entry["clean_landed"] is True)
            entries.append(entry)
        ledger_kinds = list(state_schema.REMOTE_WRITE_KINDS)
        accounted = set(CENSUS_TRIED) | set(CENSUS_NAMED)
        reading = {"gate": {"lane": "mission/scan",
                            "policy": config["data_policy"]},
                   "ledger_kinds": ledger_kinds,
                   "tried": list(CENSUS_TRIED),
                   "named": [{"kind": name, "why": why}
                             for name, why in sorted(CENSUS_NAMED.items())],
                   "writes": entries}
        _write_json(Path(out) / "census.json", reading)
        problems = ["%s: %s" % (one["kind"], one) for one in entries
                    if not one["ok"]]
        problems += ["%s: neither tried nor named" % name
                     for name in sorted(set(ledger_kinds) - accounted)]
        problems += ["%s: tried and named" % name
                     for name in sorted(set(CENSUS_TRIED) & set(CENSUS_NAMED))]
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
    # a seeded fault comes out RED for its own code: the runner marks that state
    # `ok` (the fault ran as expected) and `red` with the code it was caught by
    ok = bool(entry["red"]) and entry["code"] == code
    return {"ok": ok, "code": None if ok else "fault_not_red",
            "problems": [] if ok else [{"state": state, "expected": code,
                                        "got": entry["code"],
                                        "reading": entry["reading"]}],
            "reading": {"fault": fault, "state": state, "expected": code,
                        "got": entry["code"], "red": entry["red"]}}


def leg_counts(text):
    """(ran, skipped) from a unittest report; a report without a count ran none."""
    ran = re.search(r"(?m)^Ran (\d+) tests?", text or "")
    skipped = re.search(r"skipped=(\d+)", text or "")
    return (int(ran.group(1)) if ran else 0,
            int(skipped.group(1)) if skipped else 0)


def leg_verdict(rc, ran, skipped):
    """(code, why): a leg is green only when its file ran every one of its tests.

    Python 3.10 answers exit 0 for `Ran 0 tests` — a file that was moved or
    renamed answers green — and a skipped test measured nothing.
    """
    why = []
    if rc != 0:
        why.append("the file is red")
    if not ran:
        why.append("no test ran (a missing or renamed file answers 0)")
    if skipped:
        why.append("%d test(s) skipped" % skipped)
    if rc != 0:
        return "test_leg_red", why
    if not ran:
        return "no_tests_ran", why
    if skipped:
        return "tests_skipped", why
    return None, why


def leg_test(out, pattern, what):
    """One acceptance file as its own process, judged by `leg_verdict`."""
    out = Path(out)
    out.mkdir(parents=True, exist_ok=True)
    run = run_process([sys.executable, "-B", "-m", "unittest", "discover",
                       "-s", "packages/arguspilot/tests", "-p", pattern],
                      cwd=_REPO)
    text = run["out"] + run["err"]
    (out / "output.txt").write_text(
        "%s\n--- stderr ---\n%s" % (run["out"], run["err"]), encoding="utf-8",
        newline="\n")
    ran, skipped = leg_counts(text)
    tail = [one for one in text.strip().splitlines() if one.strip()][-1:]
    code, why = leg_verdict(run["rc"], ran, skipped)
    return {"ok": code is None, "exit": run["rc"], "seconds": run["seconds"],
            "code": code,
            "problems": [{"why": one, "tail": tail} for one in why],
            "reading": {"file": pattern, "what": what, "ran": ran,
                        "skipped": skipped, "tail": tail}}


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


#: The unit always expects both host variants: `--host` narrows what runs, never
#: what the bundle must hold, so a one-host run is red naming the missing leg.
EXPECTED_HOSTS = ("github", "bitbucket")


def expected_legs(hosts_=None):
    """The unit's closed leg list: always both hosts, whatever `--host` ran."""
    return (["mission-%s" % one for one in EXPECTED_HOSTS]
            + ["fault-%s" % one[0] for one in FAULTS]
            + ["outbound-scan"] + [one[0] for one in TEST_LEGS])


def run(out, hosts_=("github", "bitbucket"), only=None, expect=None):
    """Run the unit and write one bundle.

    `only` narrows what runs; the expectation does **not** narrow with it, so a
    partial run is red naming the legs it did not run. `expect` is the closed
    list a bundle is judged against (the tests use it to build a small bundle
    whose list is its own).
    """
    out = Path(out)
    out.mkdir(parents=True, exist_ok=True)
    started = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    head = head_of()
    tree = tree_state()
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
    missing = [one for one in expected if one not in ran_ids]
    extra = [one for one in ran_ids if one not in expected]
    if missing:
        problems.append("legs missing: %s" % ", ".join(missing))
    if extra:
        problems.append("legs not expected: %s" % ", ".join(extra))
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
    """Recompute the manifest's digest, every artifact's, and the head."""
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
        said = side.read_text(encoding="utf-8").split()[0]
        if said != digest_of(manifest):
            findings.append("manifest_changed: %s says %s, the file is %s"
                            % (MANIFEST_DIGEST, said[:12],
                               digest_of(manifest)[:12]))
    try:
        data = json.loads(manifest.read_text(encoding="utf-8"))
    except ValueError as exc:
        return {"schema": SCHEMA, "ok": False,
                "findings": findings + ["manifest_unreadable: %s" % exc]}
    if data.get("schema") != SCHEMA:
        findings.append("manifest_schema: %r" % (data.get("schema"),))
    # the bundle's own facts: a run that answered red or on a dirty tree is not
    # a pass just because its files are intact
    if data.get("ok") is not True:
        findings.append("bundle_red: the run answered ok=%r (%s)"
                        % (data.get("ok"), data.get("problems")))
    if data.get("tree") != "clean":
        findings.append("tree_dirty: the bundle ran on a %r tree"
                        % (data.get("tree"),))
    expected = data.get("expected")
    ran_ids = [one.get("id") for one in data.get("legs") or ()]
    if not isinstance(expected, list) or not expected:
        findings.append("expected_missing: the bundle names no expected leg"
                        " list, so a missing leg cannot be seen")
    else:
        for name in expected:
            if name not in ran_ids:
                findings.append("legs_missing: %s" % name)
        for name in ran_ids:
            if name not in expected:
                findings.append("legs_unexpected: %s" % name)
    wanted = head or head_of(repo)
    if data.get("head") != wanted:
        findings.append("other_head: the bundle ran on %s, this is %s"
                        % (str(data.get("head"))[:12], wanted[:12]))
    listed = {one["path"]: one for one in data.get("artifacts") or ()}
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
    return {"schema": SCHEMA, "ok": not findings, "findings": findings,
            "head": wanted, "artifacts": len(listed),
            "legs": [{"id": one["id"], "ok": one["ok"], "exit": one["exit"]}
                     for one in data.get("legs") or ()]}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="command", required=True)
    one = sub.add_parser("run", help="run the unit and write one bundle")
    one.add_argument("--out", required=True)
    one.add_argument("--host", dest="hosts_", default="github,bitbucket")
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
