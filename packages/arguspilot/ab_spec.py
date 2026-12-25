#!/usr/bin/env python3
"""ab_spec — the A/B's own SOP gate, run before the compare (AB-1).

`core/sprint_ab.py compare` judges a sprint A/B: it reads one spec document,
rebuilds it, and answers PASS, FAIL, NOT_MEASURED, NO OUTPUT CHANGE or
INCOMPLETE. This module runs **before** that, on the **same** spec document, and
answers a different question: may the sprint be compared at all?

It refuses, and never judges. There is no second verdict here: the answer is a
list of refusals with their codes, and the compare remains the only producer of
a verdict. Of the facts both read, the git half comes from `core/ab_git.py
facts` — the function `sprint_ab.collect` itself calls — and each arm's report is
read by `sprint_ab.load_report`. One reader of the spec, one judge.

Four rules, all AB-1:

**1. Never disabled, only tightened** (PUB-1c merged into AB-1; table 5 of the 4.3
S10 row). The shipped defaults live in `ab_policy.json` beside this file. A
project's policy may change a key only in the tightening direction — more arms,
more repeats, a wider last-runs window, a waiver that needs an owner source, a
dirty tree refused. `enabled: false`, a lowered floor or an automatic waiver is
refused, and so is a key nobody knows: a typo must not silently relax a rule.

**2. A dirty tree is not comparable.** AB-1's A/B compares committed trees. A
working tree with a tracked file modified, staged, deleted or renamed is not the
commit either arm ran on, so the answer is `ab_not_comparable` — the run is
refused as *not comparable*, never reported as FAIL or NOT_MEASURED, because
nothing was measured. Untracked files are not part of any commit and are
ignored; a run keeps its outputs outside the tree.

**3. A stale A gives no verdict.** `main`'s tree must be A's tree at admission.
If it is not, the A that ran describes a tree nobody is admitting, and there is
no verdict to give.

**4. A failed restore stops B.** State the two arms share is restored, with a
check, *before* B runs. A failed check is `ab_restore_failed` and B does not
start. (The compare would also refuse it at verdict time; this gate is what
keeps the run from being spent.)

And one rule of timing: **a project whose last runs never ended well is named
before the sprint starts**, not at admission. `--pre-sprint` reads the last
`last_runs.window` run reports and names the project when none of them ended the
way a good run ends (status `complete`, no failing or erroring test). Naming at
admission is too late: the sprint has already been run.

Pre-registration, checked at `--stage before_compare`: every arm names a report,
the three reports name one manifest, and that manifest names every leg — each
suite, each workflow with its test step, and at least one output. A sprint whose
spec names no manifest, or misses a leg, is not reportable.

Exit status: 0 the gate passed, 1 refused.

Stdlib only, Python 3.10.

CLI:
  python packages/arguspilot/ab_spec.py --spec <spec.json> --stage before_b
  python packages/arguspilot/ab_spec.py --spec <spec.json> --stage before_compare
  python packages/arguspilot/ab_spec.py --check-policy <policy.json>
  python packages/arguspilot/ab_spec.py --pre-sprint --project <name> --report <r.json>
"""
import argparse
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

import gate_base  # noqa: E402
from ab_git import AbRefused, facts  # noqa: E402
from sprint_ab import load_report  # noqa: E402

# The controls this module ships; core/control_registry.py scans it.
CONTROLS = (
    "s10-ab-policy-disabled",
    "s10-ab-policy-loosened",
    "s10-ab-policy-unknown-key",
    "s10-ab-policy-shape",
    "s10-ab-last-runs-bad",
)

CODES = (
    "ab_policy_disabled",
    "ab_policy_loosened",
    "ab_policy_unknown_key",
    "ab_policy_shape",
    "ab_spec_invalid",
    "ab_not_comparable",
    "ab_stale_a",
    "ab_restore_failed",
    "ab_preregistration_missing",
    "ab_last_runs_bad",
)

POLICY_SCHEMA = "bvh.ab.policy/1"
DEFAULT_POLICY = Path(__file__).resolve().with_name("ab_policy.json")
STAGES = ("before_b", "before_compare")
ARMS = ("reference", "repeat", "candidate")
RED = ("fail", "error")
GOOD_ENDING = "complete"

# Each key a project may change, and the direction it may move: `is` is the
# shipped value it must keep, `min` the floor it may only raise.
TIGHTEN = {
    "enabled": ("is", True),
    "arms": ("min", 3),
    "repeat_runs": ("min", 1),
    "planted_outputs": ("is", "every"),
    "waiver.auto": ("is", False),
    "waiver.owner_source": ("is", True),
    "noise_floor.repeats": ("min", 1),
    "comparability.dirty_tree": ("is", "refuse"),
    "last_runs.window": ("min", 1),
}
META = ("schema", "note")
DEFAULTS = {
    "enabled": True,
    "arms": 3,
    "repeat_runs": 1,
    "planted_outputs": "every",
    "waiver": {"auto": False, "owner_source": True},
    "noise_floor": {"repeats": 1},
    "comparability": {"dirty_tree": "refuse"},
    "last_runs": {"window": 1},
}


class Refused(RuntimeError):
    """One refusal; `code` is what the report and the seed read."""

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
                "named": list(self.named)}


def _lookup(document, dotted):
    """(present, value) for a dotted key, so an absent key is not a value."""
    node = document
    parts = dotted.split(".")
    for part in parts:
        if not isinstance(node, dict) or part not in node:
            return False, None
        node = node[part]
    return True, node


def _merge(document):
    """The shipped policy with the project's own changes applied over it."""
    merged = json.loads(json.dumps(DEFAULTS))
    for dotted in TIGHTEN:
        present, value = _lookup(document, dotted)
        if not present:
            continue
        node = merged
        parts = dotted.split(".")
        for part in parts[:-1]:
            node = node.setdefault(part, {})
        node[parts[-1]] = value
    return merged


def check_policy(document):
    """Every refusal a project's A/B policy earns; [] when it only tightens."""
    if not isinstance(document, dict):
        return [("ab_policy_shape", "the policy is not an object")]
    if document.get("schema") not in (None, POLICY_SCHEMA):
        return [("ab_policy_shape", "the policy is not a %s document"
                 % POLICY_SCHEMA)]
    tops = {key.split(".")[0] for key in TIGHTEN}
    unknown = sorted(set(document) - tops - set(META))
    if unknown:
        return [("ab_policy_unknown_key",
                 "the policy names %s, which no rule reads; an unknown key is "
                 "refused rather than ignored" % ", ".join(unknown))]
    refusals = []
    for dotted, (kind, shipped) in TIGHTEN.items():
        present, value = _lookup(document, dotted)
        if not present:
            continue
        if kind == "is":
            same = (value is shipped if isinstance(shipped, bool)
                    else type(value) is type(shipped) and value == shipped)
            if same:
                continue
            if dotted == "enabled" and value is False:
                refusals.append(("ab_policy_disabled",
                                 "the policy disables the A/B: AB-1 says the config "
                                 "may tighten and never disable"))
                continue
            refusals.append(("ab_policy_loosened",
                             "%s is %r; the shipped rule is %r and a config may "
                             "only tighten it" % (dotted, value, shipped)))
            continue
        if not isinstance(value, int) or isinstance(value, bool):
            refusals.append(("ab_policy_shape",
                             "%s must be a whole number, found %r"
                             % (dotted, value)))
            continue
        if value < shipped:
            refusals.append(("ab_policy_loosened",
                             "%s is %r; the shipped floor is %r and a config may "
                             "only raise it" % (dotted, value, shipped)))
    return refusals


def load_policy(path=None):
    """The policy in force: the shipped file, or the one named, merged and checked."""
    target = DEFAULT_POLICY if path is None else Path(path)
    document = gate_base.read_json_file(target, kind="json-object", name="policy")
    refusals = check_policy(document)
    if refusals:
        raise Refused(*refusals[0])
    return _merge(document)


def _pull_requests(spec):
    named = ((spec.get("host") or {}).get("pull_requests"))
    if not named:
        return []
    source = gate_base.Source("pull_requests", str(named), kind="json-array")
    return gate_base.read_required([source]).value("pull_requests")


def worktree_changes(repo_path):
    """Tracked changes in the working tree, as `git status --porcelain` words it."""
    try:
        done = subprocess.run(
            ["git", "-C", str(repo_path), "status", "--porcelain",
             "--untracked-files=no"],
            capture_output=True, text=True, timeout=120)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise Refused("ab_spec_invalid",
                      "the repository cannot be read: %s" % (type(exc).__name__,)) \
            from None
    if done.returncode != 0:
        raise Refused("ab_spec_invalid",
                      "git status refused %s: %s"
                      % (repo_path, (done.stderr or "").strip()[-200:]))
    return [line.strip() for line in (done.stdout or "").splitlines() if line.strip()]


def _good_ending(report):
    """Did this run end the way the project's config says a good run ends?"""
    if report.get("status") != GOOD_ENDING:
        return False
    return not any(result in RED for result in (report.get("tests") or {}).values())


def last_runs(project, paths, policy):
    """The named projects whose last runs never ended well, read before the sprint."""
    window = int((policy or DEFAULTS)["last_runs"]["window"])
    reports = [load_report(path, "history") for path in list(paths)[-window:]]
    if reports and all(_good_ending(report) for report in reports):
        return []
    return [project or "the project"]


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
        repo = spec.get("repo") if isinstance(spec.get("repo"), dict) else {}
        path = repo.get("path")
        if not isinstance(path, str) or not path or not os.path.isdir(path):
            raise Refused("ab_spec_invalid",
                          "repo.path is not a directory: %r" % (path,))
        admission = spec.get("admission")
        if not isinstance(admission, dict) or not (
                admission.get("main_ref") or admission.get("main_tree_sha")):
            raise Refused("ab_spec_invalid", "admission names no main")
        shared = spec.get("shared_state")
        if not isinstance(shared, dict) or "ok" not in shared:
            raise Refused("ab_spec_invalid", "shared_state.ok is missing")

        dirty = worktree_changes(path)
        if dirty:
            raise Refused("ab_not_comparable",
                          "the working tree is not the commit either arm ran on: %s"
                          % ", ".join(dirty[:6]))
        if shared.get("ok") is not True:
            raise Refused("ab_restore_failed",
                          "the shared state was not restored before B (%s); B does "
                          "not start" % (shared.get("detail") or "no check"))

        try:
            git = facts(path, repo.get("base_ref"), repo.get("head_ref"),
                        _pull_requests(spec), main_ref=admission.get("main_ref"),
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

        arms = ARMS if stage == "before_compare" else ARMS[:2]
        manifests = {}
        for arm in arms:
            named = ((spec.get("runs") or {}).get(arm) or {}).get("report")
            if not isinstance(named, str) or not named:
                raise Refused("ab_preregistration_missing",
                              "arm %r pre-registers no report" % arm)
            try:
                report = load_report(named, arm)
            except AbRefused as exc:
                raise Refused("ab_preregistration_missing",
                              "arm %r has no report this gate can read: %s: %s"
                              % (arm, exc.code, exc.detail)) from None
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
                          "the pre-registered manifest misses %s, so a verdict over "
                          "it measures less than the sprint" % "; ".join(legs))

        if history:
            named = last_runs(project, history, decision.policy)
            if named:
                decision.named = named
                raise Refused("ab_last_runs_bad",
                              "%s's last runs never ended well; that is reported "
                              "before the sprint starts, not at admission"
                              % (project or "the project"))
    except gate_base.InputRefused as exc:
        # an unreadable host or policy file is gate_base's counted refusal (CTL-2),
        # never an exception out of the gate: the CLI prints its code and counts
        decision.refusals.append((exc.code, str(exc)))
    except Refused as exc:
        decision.refusals.append((exc.code, exc.detail))
    return decision


def pre_sprint(project, paths, policy=None):
    """The pre-sprint naming: a project whose last runs never ended well."""
    decision = Decision(stage="pre_sprint", project=project)
    try:
        decision.policy = load_policy(policy) if policy else load_policy()
        if not project:
            raise Refused("ab_spec_invalid", "--pre-sprint needs --project")
        if not paths:
            raise Refused("ab_spec_invalid",
                          "--pre-sprint needs at least one --report")
        named = last_runs(project, paths, decision.policy)
        decision.named = named
        if named:
            raise Refused("ab_last_runs_bad",
                          "%s's last runs never ended well; that is reported before "
                          "the sprint starts, not at admission" % project)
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
                        help="a previous run report (--pre-sprint, --history)")
    parser.add_argument("--history", action="append", default=[],
                        help="previous run reports the compare stage must also read")
    args = parser.parse_args(sys.argv[1:] if argv is None else list(argv))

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
        answer = decision.as_dict()
        if decision.policy is not None:
            answer["policy"] = decision.policy
        print(json.dumps(answer, indent=2))
        return 0 if decision.ok else 1
    except gate_base.InputRefused as exc:
        print(json.dumps({"ok": False, "code": exc.code, "detail": str(exc),
                          "counts": exc.counts}, indent=2))
        return 1
    except Refused as exc:
        answer = Decision().as_dict()
        answer.update(ok=False, code=exc.code, codes=[exc.code],
                      detail=exc.detail,
                      refusals=[{"code": exc.code, "detail": exc.detail}])
        print(json.dumps(answer, indent=2))
        return 1


if __name__ == "__main__":
    sys.exit(main())
