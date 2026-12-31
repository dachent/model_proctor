#!/usr/bin/env python3
"""ab_spec — the A/B's own SOP gate, run before the compare (AB-1).

`core/sprint_ab.py compare` judges a sprint A/B: it reads one spec document,
rebuilds it, and answers PASS, FAIL, NOT_MEASURED, NO OUTPUT CHANGE or
INCOMPLETE. This module runs **before** that, on the **same** spec document, and
answers a different question: may this sprint be compared at all?

It refuses, and never judges. There is no second verdict here: the answer is a
list of refusals with their codes, and the compare remains the only producer of
a verdict. Of the facts both read, the git half comes from `core/ab_git.py
facts` — the function `sprint_ab.collect` itself calls — each arm's report from
`sprint_ab.load_report`, the waiver source forms from `sprint_ab.OWNER_FORMS`.

**1. Never disabled, only tightened** (PUB-1c merged into AB-1). The shipped
defaults live in `ab_policy.json` beside this file. The policy is checked at every
depth: an unknown key is refused rather than ignored, a wrong type is refused, and
a value may only move in the tightening direction. Each accepted key has an
effect — `enabled` gates this gate, `waiver.owner_source` makes every waiver carry
an owner source id, `comparability.dirty_tree` refuses a working tree that is not
the commit, `comparability.a_status` refuses an A that did not end complete, and
`last_runs.window` is how many of the most recent runs must have ended well.

**2. A dirty tree is not comparable.** AB-1's A/B compares committed trees. A
working tree with a tracked file modified, staged, deleted or renamed is not the
commit either arm ran on, so the answer is `ab_not_comparable` — refused as not
comparable, never reported as FAIL or NOT_MEASURED, because nothing was measured.
Untracked files are not part of any commit and are ignored.

**3. A is the base tree, and A ended complete.** An A report that names another
tree, or a run that did not end, gives no verdict — and B is not started on it.
The tree rule is `sprint_ab.collect`'s own (`run_elsewhere` at its arm read): the
same comparison, kept in step by a test that drives both on one spec.

**4. A failed restore stops B.** State the two arms share is restored, with a
check, *before* B runs. A failed check is `ab_restore_failed` and B does not
start.

**5. A spec without a pre-registered manifest is not reportable.** At
`--stage before_compare`: every arm names a report, the reports name one
manifest, and that manifest names every leg — each suite, each workflow with its
test step, and at least one output.

**6. A project whose last runs never ended well is named before the sprint**, not
at admission. `--pre-sprint` reads the project's run reports, orders them by the
moment each one started (the report's own `started_at`, compared in UTC, then its
attempt), takes the newest `last_runs.window` distinct runs, and names the project
when **none** of them ended well (status `complete`, no failing or erroring test):
one good run in the window is enough. Fewer distinct runs than the window is
`ab_last_runs_short`: a short history is not evidence. A report that cannot be
read, or that carries no readable `started_at`, is a run that did not end well —
the aborted run is exactly the one this names.

**Note on the field.** `scripts/run_report.py` writes `started_at` into every
per-suite report (the moment that suite's run began, UTC with `Z`) and `join`
writes the **earliest** of them into the arm report; a joined report that carries
none is reported as none, never invented. The field is outside everything a
verdict reads: a test in `core/tests/test_sprint_ab.py` shows `collect` and
`compare` give the same answer with it, without it and with a byte-different time.

Exit status: 0 the gate passed, 1 refused.

Stdlib only, Python 3.10.

CLI:
  python packages/arguspilot/ab_spec.py --spec <spec.json> --stage before_b
  python packages/arguspilot/ab_spec.py --spec <spec.json> --stage before_compare
  python packages/arguspilot/ab_spec.py --check-policy <policy.json>
  python packages/arguspilot/ab_spec.py --pre-sprint --project <name> --report <r.json>
"""
import argparse
import datetime
import json
import os
import subprocess
import sys
from pathlib import Path

_REPO = Path(__file__).resolve().parents[2]
_CORE = _REPO / "core"
for _path in (str(_CORE),):
    if _path not in sys.path:
        sys.path.insert(0, _path)

import ab_files  # noqa: E402
import gate_base  # noqa: E402
import sprint_ab  # noqa: E402
from ab_git import AbRefused, facts  # noqa: E402
from ab_table import results_of  # noqa: E402
from publish_gate import git_env  # noqa: E402

# The controls this module ships; core/control_registry.py scans it.
CONTROLS = (
    "s10-ab-policy-disabled",
    "s10-ab-policy-loosened",
    "s10-ab-policy-unknown-key",
    "s10-ab-policy-shape",
    "s10-ab-last-runs-bad",
    "s10-ab-last-runs-short",
)

CODES = (
    "ab_policy_disabled",
    "ab_policy_loosened",
    "ab_policy_unknown_key",
    "ab_policy_shape",
    "ab_spec_invalid",
    "ab_not_comparable",
    "ab_stale_a",
    "ab_a_not_complete",
    "ab_restore_failed",
    "ab_preregistration_missing",
    "ab_last_runs_bad",
    "ab_last_runs_short",
)

POLICY_SCHEMA = "bvh.ab.policy/1"
DEFAULT_POLICY = Path(__file__).resolve().with_name("ab_policy.json")
STAGES = ("before_a", "before_b", "before_compare")
ARMS = ("reference", "repeat", "candidate")
RED = ("fail", "error")
GOOD_ENDING = "complete"
META = ("schema", "note")

# The policy as data: {dotted key: (kind, shipped value)}. `is` is the value it
# must keep, `min` a floor it may only raise. Every key here is read by a check.
POLICY_RULES = {
    "enabled": ("is", True),
    "waiver.owner_source": ("is", True),
    "comparability.dirty_tree": ("is", "refuse"),
    "comparability.a_status": ("is", "complete"),
    "last_runs.window": ("min", 1),
}
POLICY_GROUPS = {"waiver": ("owner_source",),
                 "comparability": ("dirty_tree", "a_status"),
                 "last_runs": ("window",)}
DEFAULTS = {"enabled": True,
            "waiver": {"owner_source": True},
            "comparability": {"dirty_tree": "refuse", "a_status": "complete"},
            "last_runs": {"window": 1}}


class Refused(RuntimeError):
    """One typed refusal; `code` is the report's answer and the seed's code."""

    def __init__(self, code, detail=""):
        self.code = code
        self.detail = detail
        super().__init__("%s: %s" % (code, detail) if detail else code)


class Decision(object):
    """The gate's answer: whether the sprint may go on, and why not."""

    def __init__(self, stage=None, project=None):
        self.stage = stage
        self.project = project
        self.refusals = []
        self.named = []
        self.policy = None
        self.taken = ""          # what the state act did, when this stage acts

    @property
    def ok(self):
        return not self.refusals

    @property
    def may_start_b(self):
        return self.ok and self.stage == "before_b"

    def codes(self):
        return [code for code, _detail in self.refusals]

    def detail(self):
        return "; ".join(detail for _code, detail in self.refusals if detail)

    def as_dict(self):
        return {"ok": self.ok, "may_start_b": self.may_start_b,
                "stage": self.stage, "project": self.project,
                "code": self.refusals[0][0] if self.refusals else None,
                "codes": self.codes(), "detail": self.detail(),
                "refusals": [{"code": code, "detail": detail}
                             for code, detail in self.refusals],
                "state": self.taken,
                "named": list(self.named)}


# ---------------------------------------------------------------------------
# the policy: exact keys at every depth, and only the tightening direction


def _flatten(document, path=""):
    out = {}
    if not isinstance(document, dict):
        return out
    for key, value in document.items():
        here = ("%s.%s" % (path, key)) if path else key
        if isinstance(value, dict) and here in POLICY_GROUPS:
            out.update(_flatten(value, here))
        else:
            out[here] = value
    return out


def check_policy(document):
    """Every refusal a project's A/B policy earns; [] when it only tightens."""
    if not isinstance(document, dict):
        return [("ab_policy_shape", "the policy is not an object")]
    problems = []
    schema = document.get("schema")
    if schema is not None and schema != POLICY_SCHEMA:
        problems.append(("ab_policy_shape",
                         "the policy is not a %s document" % POLICY_SCHEMA))
    for key, value in document.items():
        if key in META:
            continue
        if key in POLICY_GROUPS:
            if not isinstance(value, dict):
                problems.append(("ab_policy_shape",
                                 "%s must be an object, found %s"
                                 % (key, type(value).__name__)))
                continue
            for inner in sorted(set(value) - set(POLICY_GROUPS[key])):
                problems.append(("ab_policy_unknown_key",
                                 "%s.%s is a key no rule reads; an unknown key is "
                                 "refused rather than ignored" % (key, inner)))
        elif key not in POLICY_RULES:
            problems.append(("ab_policy_unknown_key",
                             "%s is a key no rule reads; an unknown key is refused "
                             "rather than ignored" % key))
    if problems:
        return problems
    flat = _flatten(document)
    for dotted, (kind, shipped) in POLICY_RULES.items():
        if dotted not in flat:
            continue
        value = flat[dotted]
        if kind == "is":
            if isinstance(shipped, bool):
                same = value is shipped
            elif isinstance(shipped, int):
                same = isinstance(value, int) and not isinstance(value, bool) \
                    and value == shipped
            else:
                same = isinstance(value, str) and value == shipped
            if same:
                continue
            if dotted == "enabled" and value is False:
                problems.append(("ab_policy_disabled",
                                 "the policy disables the A/B: AB-1 says the config "
                                 "may tighten and never disable"))
                continue
            if type(value) is not type(shipped):
                problems.append(("ab_policy_shape",
                                 "%s must be %s, found %r"
                                 % (dotted, type(shipped).__name__, value)))
                continue
            problems.append(("ab_policy_loosened",
                             "%s is %r; the shipped rule is %r and a config may only "
                             "tighten it" % (dotted, value, shipped)))
            continue
        if not isinstance(value, int) or isinstance(value, bool):
            problems.append(("ab_policy_shape",
                             "%s must be a whole number, found %r"
                             % (dotted, value)))
            continue
        if value < shipped:
            problems.append(("ab_policy_loosened",
                             "%s is %r; the shipped floor is %r and a config may "
                             "only raise it" % (dotted, value, shipped)))
    return problems


def load_policy(path=None):
    """The policy in force: the shipped file, or the one named, merged and checked."""
    target = DEFAULT_POLICY if path is None else Path(path)
    document = gate_base.read_json_file(target, kind="json-object", name="policy")
    refusals = check_policy(document)
    if refusals:
        raise Refused(*refusals[0])
    merged = json.loads(json.dumps(DEFAULTS))
    for dotted, value in _flatten(document).items():
        node = merged
        parts = dotted.split(".")
        for part in parts[:-1]:
            node = node.setdefault(part, {})
        node[parts[-1]] = value
    return merged


# ---------------------------------------------------------------------------
# facts: one reader for git, one for a report, one for a waiver


def worktree_changes(repo_path):
    """Tracked changes in the working tree, as `git status --porcelain` words it."""
    try:
        done = subprocess.run(
            ["git", "-C", str(repo_path), "status", "--porcelain",
             "--untracked-files=no"],
            capture_output=True, text=True, timeout=180, env=git_env())
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise Refused("ab_spec_invalid",
                      "the repository cannot be read: %s" % type(exc).__name__) \
            from None
    if done.returncode != 0:
        raise Refused("ab_spec_invalid",
                      "git status refused %s: %s"
                      % (repo_path, (done.stderr or "").strip()[-200:]))
    return [line.strip() for line in (done.stdout or "").splitlines() if line.strip()]


def _report(path, arm):
    """One arm's report through sprint_ab's own reader, or a typed refusal."""
    try:
        return sprint_ab.load_report(path, arm)
    except AbRefused as exc:
        raise Refused("ab_preregistration_missing",
                      "arm %r has no report this gate can read: %s: %s"
                      % (arm, exc.code, exc.detail)) from None


def _waiver_sources(spec):
    try:
        return list(sprint_ab._waivers(spec).items())
    except AbRefused as exc:
        raise Refused("ab_spec_invalid",
                      "the spec's waivers cannot be read: %s: %s"
                      % (exc.code, exc.detail)) from None


def _owner_source(source):
    return isinstance(source, str) and any(form.fullmatch(source)
                                          for form in sprint_ab.OWNER_FORMS)


def _good_ending(report):
    """Did this run end the way a good run ends: complete, with nothing red?"""
    if report.get("status") != GOOD_ENDING:
        return False
    return not any(result in RED for result in results_of(report).values())


def _started_at(report):
    """The moment a run started, from the report's own `started_at`, in UTC."""
    value = report.get("started_at")
    if not isinstance(value, str) or not value.strip() or value != value.strip():
        return None
    try:
        parsed = datetime.datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return None
    return parsed.astimezone(datetime.timezone.utc)


def last_runs(project, paths, policy):
    """(named, short, detail): the window's runs, by the moment each one started.

    A project is named when **none** of the newest `last_runs.window` runs ended
    well: one good run in the window is enough. Runs are ordered by their own
    `started_at` compared as moments in UTC (whole seconds). When two started in the
    same second their order cannot be told, so the one that did not end well counts
    as the newer and is never hidden; then by attempt. The same run id and
    attempt counts once; a run that carries no readable start time cannot be
    placed or shown to have ended well, so it is named with the project.
    """
    window = int((policy or DEFAULTS)["last_runs"]["window"])
    paths = list(paths)
    seen = {}
    for path in paths:
        try:
            report = sprint_ab.load_report(path, "history")
        except AbRefused as exc:
            report = {"unreadable": "%s: %s" % (Path(str(path)).name, exc.code)}
        key = (str(report.get("run_id")), report.get("attempt"))
        seen.setdefault(key, report)
    reports = list(seen.values())
    if len(reports) < window:
        return ([project or "the project"], True,
                "%s has %d distinct run(s) for a window of %d: a short history is "
                "not evidence" % (project or "the project", len(reports), window))
    placed, unplaceable = [], []
    for report in reports:
        when = _started_at(report)
        if when is None:
            unplaceable.append(str(report.get("run_id")))
        else:
            placed.append((when, not _good_ending(report),
                           int(report.get("attempt") or 0), report))
    if unplaceable:
        return ([project or "the project"], False,
                "%s's runs include %s, which carry no readable started_at: a run "
                "that cannot be placed is not a run that ended well"
                % (project or "the project", ", ".join(sorted(unplaceable))))
    placed.sort(key=lambda row: row[:3], reverse=True)
    recent = [row[3] for row in placed[:window]]
    if any(_good_ending(one) for one in recent):
        return [], False, ""
    return ([project or "the project"], False,
            "%s's last %d run(s) never ended well: none of them ended complete with "
            "nothing red" % (project or "the project", len(recent)))


# ---------------------------------------------------------------------------
# the gate


def _state(spec):
    """(path, snapshot, repo) of the shared state the spec declares (AB-1#9)."""
    shared = spec.get("shared_state") if isinstance(spec, dict) else None
    if not isinstance(shared, dict):
        raise Refused("ab_spec_invalid", "shared_state is not an object")
    path, snapshot = shared.get("path"), shared.get("snapshot")
    if not (isinstance(path, str) and path
            and isinstance(snapshot, str) and snapshot):
        raise Refused("ab_restore_failed",
                      "no shared state named (path, snapshot): a claim is no restore")
    repo = ((spec.get("repo") or {}).get("path")) if isinstance(spec.get("repo"), dict) else None
    # S4-O15 B-4: what was taken is recorded beside the run record -- the folder
    # that holds the reference arm's report -- never inside the snapshot alone
    try:
        record = ab_files.record_path(shared, spec.get("runs"))
    except sprint_ab.AbRefused as exc:
        raise Refused("ab_" + exc.code, exc.detail) from None
    return path, snapshot, repo, record


def _records(spec):
    """The two acts' own records, checked after B: a take and a restore (AB-1#9)."""
    path, snapshot, _repo, record = _state(spec)
    try:
        return ab_files.restored_record(snapshot, path, record)
    except sprint_ab.AbRefused as exc:
        raise Refused("ab_" + exc.code, exc.detail) from None


def _act(spec, stage):
    """The act AB-1#9 asks of this stage: take before A, put back before B."""
    path, snapshot, repo, record = _state(spec)
    try:
        if stage == "before_a":
            taken = ab_files.take_state(path, snapshot, repo, record)
            return "%d file(s) taken to %s" % (len(taken["files"]), snapshot)
        put_back = ab_files.restore_state(path, snapshot, repo, record)
        kept = put_back.get("kept")
        return "%d file(s) put back (%s)" % (
            len(put_back["files"]),
            "the used folder is kept at %s" % kept if kept
            else "no used folder was there")
    except sprint_ab.AbRefused as exc:
        raise Refused("ab_state_unsafe" if exc.code == "state_unsafe" else
                      "ab_" + exc.code, exc.detail) from None


def check(spec, policy=None, stage="before_compare", history=None,
          project=None):
    """The SOP answer for one spec; refuses, and produces no verdict."""
    decision = Decision(stage=stage, project=project)
    try:
        if stage not in STAGES:
            raise Refused("ab_spec_invalid",
                          "stage is %r, not one of %s" % (stage, list(STAGES)))
        decision.policy = load_policy(policy) if policy else load_policy()
        if not isinstance(spec, dict):
            raise Refused("ab_spec_invalid", "the spec is not an object")
        repo = spec.get("repo")
        if not isinstance(repo, dict):
            raise Refused("ab_spec_invalid", "the spec names no repo")
        path = repo.get("path")
        if not isinstance(path, str) or not path or not os.path.isdir(path):
            raise Refused("ab_spec_invalid",
                          "repo.path is not a directory: %r" % (path,))
        admission = spec.get("admission")
        if not isinstance(admission, dict) or not (
                admission.get("main_ref") or admission.get("main_tree_sha")):
            raise Refused("ab_spec_invalid", "admission names no main")
        shared = spec.get("shared_state")
        if not isinstance(shared, dict):
            raise Refused("ab_spec_invalid", "shared_state is not an object")
        if stage == "before_a":
            # the state is taken now, before A runs; nothing else is asked of a
            # spec whose runs have not happened
            decision.taken = _act(spec, stage)
            return decision
        runs = spec.get("runs")
        if not isinstance(runs, dict):
            raise Refused("ab_spec_invalid", "the spec's runs are not an object")
        host = spec.get("host")
        if host is not None and not isinstance(host, dict):
            raise Refused("ab_spec_invalid", "the spec's host is not an object")

        dirty = worktree_changes(path)
        if dirty:
            raise Refused("ab_not_comparable",
                          "the working tree is not the commit either arm ran on: %s"
                          % ", ".join(dirty[:6]))
        if stage == "before_compare":
            _records(spec)

        try:
            git = facts(path, repo.get("base_ref"), repo.get("head_ref"),
                        _pull_requests(host), main_ref=admission.get("main_ref"),
                        main_tree_sha=admission.get("main_tree_sha"))
        except AbRefused as exc:
            raise Refused("ab_spec_invalid",
                          "%s: %s" % (exc.code, exc.detail)) from None
        if git.get("main_tree_sha") != git.get("base_tree_sha"):
            raise Refused("ab_stale_a",
                          "A's tree is %s, main's tree at admission is %s: the A "
                          "that ran describes another tree, so there is no verdict"
                          % (str(git.get("base_tree_sha"))[:7],
                             str(git.get("main_tree_sha"))[:7]))

        # A ran on the base tree and ended complete, or B is not started on it.
        arms = ARMS if stage == "before_compare" else ARMS[:2]
        seen = {}
        for arm in arms:
            named = (runs.get(arm) or {}).get("report") \
                if isinstance(runs.get(arm), dict) else None
            if not isinstance(named, str) or not named:
                raise Refused("ab_preregistration_missing",
                              "arm %r pre-registers no report" % arm)
            report = _report(named, arm)
            seen[arm] = (str(report.get("run_id")), report.get("attempt"))
            if arm == "candidate":
                if report["tree_sha"] != git.get("head_tree_sha"):
                    raise Refused("ab_preregistration_missing",
                                  "the candidate ran on tree %s, not on the frozen "
                                  "head %s"
                                  % (str(report["tree_sha"])[:7],
                                     str(git.get("head_tree_sha"))[:7]))
                continue
            if report["tree_sha"] != git.get("base_tree_sha"):
                raise Refused("ab_stale_a",
                              "%s ran on tree %s, not on the base tree %s: that A "
                              "describes another tree"
                              % (arm, str(report["tree_sha"])[:7],
                                 str(git.get("base_tree_sha"))[:7]))
            if report["status"] != GOOD_ENDING \
                    and decision.policy["comparability"]["a_status"] == GOOD_ENDING:
                raise Refused("ab_a_not_complete",
                              "%s is %r, not %r: a run that did not end gives no "
                              "verdict" % (arm, report["status"], GOOD_ENDING))
        # one run given twice is not a noise floor: the compare refuses it too
        if seen.get("repeat") == seen.get("reference"):
            raise Refused("ab_preregistration_missing",
                          "A and its repeat are run %s attempt %s twice; the noise "
                          "floor needs two distinct runs"
                          % (seen["reference"][0], seen["reference"][1]))
        _preregistration(spec, runs, git, stage)
        _waivers_check(spec, decision.policy)

        if history:
            named, short, detail = last_runs(project, history, decision.policy)
            if named:
                decision.named = named
                raise Refused("ab_last_runs_short" if short else "ab_last_runs_bad",
                              detail)
        if stage == "before_b":
            # S4-O15 B-5: the act is the LAST thing this command does. Every
            # check above has already refused (a refusal writes no record and
            # touches nothing), and a rename that cannot be made is the
            # refusal that keeps B from starting.
            decision.taken = _act(spec, stage)
    except gate_base.InputRefused as exc:
        decision.refusals.append((exc.code, str(exc)))
    except Refused as exc:
        decision.refusals.append((exc.code, exc.detail))
    return decision


def _pull_requests(host):
    named = (host or {}).get("pull_requests")
    if not named:
        return []
    source = gate_base.Source("pull_requests", str(named), kind="json-array")
    return gate_base.read_required([source]).value("pull_requests")


def _preregistration(spec, runs, git, stage):
    """Every arm names one manifest, and that manifest names every leg."""
    arms = ARMS if stage == "before_compare" else ARMS[:2]
    manifests = {}
    for arm in arms:
        report = _report(runs[arm]["report"], arm)
        manifests[arm] = report["manifest_sha256"]
    if len(set(manifests.values())) > 1:
        raise Refused("ab_preregistration_missing",
                      "the arms pre-registered different manifests: %s"
                      % ", ".join("%s=%s" % (arm, sha[:7])
                                  for arm, sha in sorted(manifests.items())))
    manifest = git.get("manifest") or {}
    if manifest.get("sha256") not in set(manifests.values()):
        raise Refused("ab_preregistration_missing",
                      "the arms pre-registered manifest %s; the tree's is %s"
                      % (list(manifests.values())[0][:7],
                         str(manifest.get("sha256"))[:7]))
    legs = []
    if not manifest.get("suites"):
        legs.append("no suite")
    for workflow in manifest.get("workflows") or []:
        if not (manifest.get("test_steps") or {}).get(workflow):
            legs.append("workflow %r has no test step" % workflow)
    if not manifest.get("outputs"):
        legs.append("no output path")
    if legs:
        raise Refused("ab_preregistration_missing",
                      "the pre-registered manifest misses %s, so a verdict over it "
                      "measures less than the sprint" % "; ".join(legs))


def _waivers_check(spec, policy):
    """`waiver.owner_source`: every waiver carries an owner source id."""
    if not policy["waiver"]["owner_source"]:
        return
    for item, source in _waiver_sources(spec):
        if not _owner_source(source):
            raise Refused("ab_spec_invalid",
                          "the waiver of %r names source %r, which is no owner "
                          "source id: AB-1's waiver is the owner's per item"
                          % (item, source))


def pre_sprint(project, paths, policy=None):
    """The pre-sprint naming: a project whose last runs never ended well."""
    decision = Decision(stage="pre_sprint", project=project)
    try:
        decision.policy = load_policy(policy) if policy else load_policy()
        if not project:
            raise Refused("ab_spec_invalid", "--pre-sprint needs --project")
        if not paths:
            raise Refused("ab_spec_invalid", "--pre-sprint needs at least one --report")
        named, short, detail = last_runs(project, paths, decision.policy)
        decision.named = named
        if named:
            raise Refused("ab_last_runs_short" if short else "ab_last_runs_bad",
                          detail)
    except gate_base.InputRefused as exc:
        decision.refusals.append((exc.code, str(exc)))
    except Refused as exc:
        decision.refusals.append((exc.code, exc.detail))
    return decision


def main(argv=None):
    parser = argparse.ArgumentParser(
        description="May this sprint be compared at all? (AB-1) Prints one JSON "
                    "answer; it never prints a verdict.")
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--spec", help="the spec document sprint_ab.compare reads")
    mode.add_argument("--check-policy", help="check one A/B policy and stop")
    mode.add_argument("--pre-sprint", action="store_true",
                      help="name a project whose last runs never ended well")
    parser.add_argument("--policy", default=None, help="the project's A/B policy")
    parser.add_argument("--stage", default="before_compare", choices=list(STAGES))
    parser.add_argument("--project", default=None)
    parser.add_argument("--report", action="append", default=[],
                        help="a previous run report (--pre-sprint)")
    parser.add_argument("--history", action="append", default=[],
                        help="previous run reports the compare stage must also read")
    args = parser.parse_args(sys.argv[1:] if argv is None else list(argv))

    report = {"ok": False, "may_start_b": False, "stage": None, "project": None,
              "code": None, "codes": [], "detail": "", "refusals": [], "named": []}
    try:
        if args.check_policy:
            policy = load_policy(args.check_policy)
            print(json.dumps({"ok": True, "code": None, "policy": policy}, indent=2))
            return 0
        if args.pre_sprint:
            decision = pre_sprint(args.project, args.report, args.policy)
        else:
            spec = gate_base.read_json_file(args.spec, kind="json-object",
                                            name="spec")
            decision = check(spec, policy=args.policy, stage=args.stage,
                             history=args.history, project=args.project)
        report = decision.as_dict()
        if decision.policy is not None:
            report["policy"] = decision.policy
        print(json.dumps(report, indent=2))
        return 0 if decision.ok else 1
    except gate_base.InputRefused as exc:
        report.update(code=exc.code, codes=[exc.code], detail=str(exc),
                      counts=exc.counts)
    except Refused as exc:
        report.update(code=exc.code, codes=[exc.code], detail=exc.detail,
                      refusals=[{"code": exc.code, "detail": exc.detail}])
    print(json.dumps(report, indent=2))
    return 1


if __name__ == "__main__":
    sys.exit(main())
