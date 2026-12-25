"""The refusal-test suite as data: every refused case, its reason, and its twin.

A case is a scene — the host state a PR would have — and the reasons the bar must
give for it. The suite builds the scene, reads it, evaluates it and compares:

  * every case's own reason codes, exactly (so one cause wearing another's code
    fails);
  * the twin of the red case, which differs in the **build alone** (the run's
    jobs) and must be approved: a bar that refuses everything cannot pass, because
    the twin exists for that;
  * the bar's reason recorded apart from the host's answer;
  * injected trouble: an unreadable part, a call that raises, a repeated run, and
    foreign fields a scene carries that no rule reads.

`random_cases(seed, count)` applies one known fault per case, so the expectation
is the fault's own code and not a second rule written here.
"""
import dataclasses
import importlib.util
import json
import os
import random
import sys
from typing import NamedTuple

_HERE = os.path.dirname(os.path.abspath(__file__))
_REPO = os.path.dirname(os.path.dirname(os.path.dirname(_HERE)))
_CORE = os.path.join(_REPO, "core")
for _path in (_CORE,):
    if _path not in sys.path:
        sys.path.insert(0, _path)

import interfaces as ifc  # noqa: E402
import admission  # noqa: E402
import evaluator  # noqa: E402
import evidence  # noqa: E402
import inventory  # noqa: E402
import refusal  # noqa: E402

INTERFACE = "Suite"
BASE_REF = "integration/s1"
MAIN = "main"
STRIPPED = ("name", "expect", "twin_of", "inject", "extra")


def _fake_module():
    """The repository's fake host, loaded by path: test code, never on sys.path."""
    if not hasattr(_fake_module, "module"):
        path = os.path.join(_REPO, "core", "tests", "fakes", "fake_code_host.py")
        spec = importlib.util.spec_from_file_location("s5_suite_fake", path)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        _fake_module.module = module
    return _fake_module.module


WF_PATH = ".github/workflows/ci.yml"
WF_NAME = "CI"


def workflow_text(name=WF_NAME, jobs=("suites", "registry")):
    """One workflow file as the manifest's display name maps to its job ids."""
    lines = ["name: %s" % name, "on:", "  pull_request:", "jobs:"]
    for job in jobs:
        lines += ["  %s:" % job, "    runs-on: windows-latest", "    steps:",
                  "      - run: echo ok"]
    return chr(10).join(lines) + chr(10)


def files_for(jobs=("suites", "registry"), steps=None, python="3.10"):
    """The three files a base carries: the manifest, the workflow, the pre-push."""
    steps = steps if steps is not None else [
        {"job": WF_NAME, "name": "registry", "cost_s": 8,
         "command": ["python", "-c", "pass"]}]
    return {
        inventory.PATH: json.dumps({"schema": inventory.MANIFEST_SCHEMA,
                                    "workflows": [WF_NAME]}),
        WF_PATH: workflow_text(WF_NAME, jobs),
        inventory.PREPUSH_PATH: json.dumps(
            {"schema": inventory.SCHEMA, "python": python,
             "workflows": {WF_NAME: [WF_PATH]}, "jobs": steps}),
    }


def _stated(entry):
    """A green job entry: the name as given, with `:success` when it carries none."""
    text = str(entry)
    head, sep, tail = text.rpartition(":")
    if sep and tail.strip().lower() in evaluator.JOB_STATES:
        return text
    return "%s:success" % text


def clean(name="a clean head", base_ref=BASE_REF, jobs=None, **over):
    """The scene every case starts from: a green head the rule is met on."""
    scene = {
        "name": name,
        "base_ref": base_ref,
        "head_ref": "integration/s2" if base_ref == MAIN else "topic",
        "author": "agent-bot",
        "manifest": ["suites", "registry"],
        "python": "3.10",
        "steps": [{"job": WF_NAME, "name": "registry", "cost_s": 8,
                   "command": ["python", "-c", "pass"]}],
        "settings": {"required_approvals": ["present", "required: 1"]},
        "checks": [],
        "approvals": ["governor"],
        "run": {"status": "success",
                "jobs": [_stated(one) for one in
                         (jobs or ("suites", "registry"))],
                "started_at": "2026-12-24T10:00:00Z"},
        "runs": [],
        "trees": {},
        "diff_paths": [],
        "declared_tier": "T2",
        "rulings": [],
        "texts": [],
        "check_authors": {},
        "contains": True,
    }
    scene.update(over)
    return scene


def build(scene, injections=None):
    """The fake host a scene describes, with any injected trouble on top."""
    fake = _fake_module()
    injections = dict(injections or {})
    host = fake.FakeCodeHost()
    base_ref = scene.get("base_ref") or BASE_REF
    base_sha = fake.BASE_SHA
    head_sha = fake.HEAD_SHA
    host.refs[base_ref] = base_sha
    host.refs.setdefault("main", base_sha)
    if scene.get("manifest") is not None:
        files = files_for(tuple(scene.get("manifest") or ()),
                          scene.get("steps"), scene.get("python") or "3.10")
        for path, text in files.items():
            host.blobs[(base_sha, path)] = text.encode("utf-8")
    if scene.get("head_ref"):
        host.refs[scene["head_ref"]] = head_sha
    for sha, tree in (scene.get("trees") or {}).items():
        host.shas.add(sha)
        host.parents.setdefault(sha, (base_sha,))
        host.trees[sha] = tree
    host.trees[head_sha] = (scene.get("trees") or {}).get(head_sha, "tree-head")
    host.trees[base_sha] = (scene.get("trees") or {}).get(base_sha, "tree-base")
    host.settings[base_ref] = dict(
        (name, tuple(value)) for name, value in
        (scene.get("settings") or {}).items())
    host.settings.setdefault("main", {"owner_only_merge": ("present", "owner")})
    number = host.open_pr(scene["head_ref"], base_ref, "a change", "body",
                          "bvh:suite")
    if scene.get("approvals"):
        host.approvals[number] = {head_sha: list(scene["approvals"])}
    run = scene.get("run") or {}
    host.runs = {"run-1": ifc.RunView(
        "run-1", head_sha, run.get("status", "success"),
        jobs=tuple(run.get("jobs") or ()), started_at=run.get("started_at"))}
    for index, extra in enumerate(scene.get("runs") or ()):
        key = "run-0%d" % index
        host.runs[key] = ifc.RunView(
            key, extra.get("sha") or head_sha, extra.get("status", "success"),
            jobs=tuple(extra.get("jobs") or ()),
            started_at=extra.get("started_at"))
    if scene.get("checks"):
        host.prs[number] = dataclasses.replace(host.prs[number],
                                               checks=tuple(scene["checks"]))
    for call in injections.get("unreadable") or ():
        _break(host, call, None)
    for call in injections.get("crash") or ():
        _break(host, call, RuntimeError)
    return host, number


def _break(host, call, kind):
    def refuse(*args, **kwargs):
        if kind is None:
            raise ifc.InterfaceRefused("CodeHost", call, ifc.ADAPTER_UNKNOWN, call)
        raise kind("the host fell over in %s" % call)
    setattr(host, call, refuse)


def evaluate_scene(scene, injections=None):
    """Read the scene's host and run the one evaluator (or the admission's)."""
    host, number = build(scene, injections)
    read = evidence.read(host, number)
    cfg = {"inventory": _stock(scene, host),
           "agent_accounts": ("agent-bot",),
           "owner_accounts": ("owner-acct",),
           "governor_accounts": ("governor",),
           "contains": scene.get("contains", True),
           "diff_paths": scene.get("diff_paths") or (),
           "declared_tier": scene.get("declared_tier"),
           "rulings": scene.get("rulings") or (),
           "texts": tuple(("a text", one) for one in scene.get("texts") or ()),
           "check_authors": scene.get("check_authors") or {},
           "registered_branch": "integration/s2",
           "sprint": "s2"}
    if scene.get("base_ref") == MAIN:
        verdict = admission.check(
            read, admission.judged(scene.get("ab_verdict", "PASS"),
                                   scene.get("tested_tree", "tree-head"),
                                   scene.get("tested_head", read.head)), cfg)
        return verdict, read
    return evaluator.evaluate(read, cfg), read


def _stock(scene, host):
    if scene.get("manifest") is None:
        return None
    try:
        return inventory.read(host, scene.get("base_ref") or BASE_REF)
    except inventory.InventoryRefused:
        return None


class Case(NamedTuple):
    name: str
    expect: tuple
    scene: dict
    twin_of: str = ""

    def as_dict(self):
        return {"name": self.name, "expect": list(self.expect),
                "twin_of": self.twin_of}


def red_case(name, expect, twin_of="", **over):
    """A refused case: its scene is the clean one with the named fault.

    `twin_of` is set only where the fault **is** the build: the plan's twin is the
    same PR with a green build, so a case whose fault is not the build has none.
    """
    scene = clean(name=name, **over)
    return Case(name, tuple(expect), scene, twin_of)


def CASES():
    """The twelve refused cases and their twins, each with its own reason."""
    out = [Case("a clean head", (), clean())]
    # The plan's pair: both PRs carry the owner's approval, and the two differ
    # in the build alone (D-16).
    owned = ["owner-acct", "governor"]
    out.append(red_case("a job is missing", ("job_missing",),
                        twin_of="the passing twin",
                        jobs=("suites:success",), approvals=owned))
    out.append(red_case("a job is skipped", ("job_not_success",),
                        twin_of="the passing twin",
                        jobs=("suites:success", "registry:skipped"),
                        approvals=owned))
    out.append(red_case("the run failed", ("run_not_success",),
                        run={"status": "failure",
                             "jobs": ["suites:success", "registry:success"],
                             "started_at": "2026-12-24T10:00:00Z"}))
    out.append(red_case("an earlier run is red", ("run_earlier_red",),
                        runs=[{"status": "failure",
                               "jobs": ["suites:failure"],
                               "started_at": "2026-12-24T09:00:00Z"}]))
    out.append(red_case("the rule states no count", ("rule_unread",),
                        settings={}))
    out.append(red_case("the only approval is the agent's",
                        ("approval_agent",), approvals=["agent-bot"]))
    out.append(red_case("the base moved", ("base_moved",), contains=False))
    out.append(red_case("a T3 path with no ruling", ("paths_unruled",),
                        diff_paths=["core/paths.py"]))
    out.append(red_case("the head asks CI to skip", ("skip_ci",),
                        texts=["a fix [skip ci]"]))
    out.append(red_case("the head carries a done marker", ("done_marker",),
                        texts=["closing #done"]))
    out.append(red_case("a check from another app", ("forged_status",),
                        check_authors={"governor-bar": "impostor"}))
    out.append(red_case("the inventory is absent", ("inventory_missing",),
                        manifest=None))
    out.append(red_case("an admission without its pass",
                        ("verdict_failed",), base_ref=MAIN, ab_verdict="FAIL"))
    out.append(red_case("an admission on another tree", ("tree_not_tested",),
                        base_ref=MAIN, tested_tree="tree-other"))
    return tuple(out)


def run_case(case, injections=None):
    """One case: the verdict, its codes, and the host's answer beside it."""
    verdict, read = evaluate_scene(case.scene, injections)
    codes = list(getattr(verdict, "codes", ()))
    return {"name": case.name, "expect": list(case.expect), "codes": codes,
            "approved": bool(getattr(verdict, "approved", False)),
            "ok": codes == list(case.expect) and
            bool(getattr(verdict, "approved", False)) == (not case.expect),
            "host": {"head": getattr(read, "head", ""),
                     "approvals": list(getattr(getattr(read, "pr", None),
                                               "approvals", ()) or ())}}


def run_suite(cases=None):
    """Every case, then the twins: the red one refused, the same scene approved."""
    cases = tuple(cases or CASES())
    results = [run_case(case) for case in cases]
    twins = []
    for case in cases:
        if not case.twin_of:
            continue
        scene = dict(case.scene)
        twin = dict(scene)
        twin["name"] = "%s, its twin" % case.twin_of
        run = dict(scene.get("run") or {})
        run["jobs"] = ["suites:success", "registry:success"]
        twin["run"] = run
        twin["runs"] = []
        twin["contains"] = True
        twin["diff_paths"] = []
        twin["texts"] = []
        twin["check_authors"] = {}
        twin["settings"] = {"required_approvals": ["present", "required: 1"]}
        twins.append({"name": twin["name"], "for": case.name,
                      **{k: v for k, v in run_case(
                          Case(twin["name"], (), twin)).items()
                         if k in ("codes", "approved", "ok")}})
    ok = all(one["ok"] for one in results) and \
        all(not one["codes"] and one["approved"] for one in twins)
    return {"ok": ok, "cases": results, "twins": twins}


def _diff_only_the_build(left, right):
    """The two scenes differ in the build field alone (the run's jobs)."""
    a, b = dict(left), dict(right)
    a.pop("name", None)
    b.pop("name", None)
    a_run = dict(a.pop("run", {}) or {})
    b_run = dict(b.pop("run", {}) or {})
    a_jobs = list(a_run.pop("jobs", []) or [])
    b_jobs = list(b_run.pop("jobs", []) or [])
    return a == b and a_run == b_run and a_jobs != b_jobs


def twin_diff(cases=None):
    """The red case and its twin, compared field by field."""
    cases = tuple(cases or CASES())
    out = []
    for case in cases:
        if not case.twin_of:
            continue
        scene = dict(case.scene)
        twin = dict(scene)
        run = dict(scene.get("run") or {})
        run["jobs"] = ["suites:success", "registry:success"]
        twin["run"] = run
        twin["runs"] = []
        twin["contains"] = True
        twin["diff_paths"] = []
        twin["texts"] = []
        twin["check_authors"] = {}
        twin["settings"] = {"required_approvals": ["present", "required: 1"]}
        out.append({"red": case.name, "differs_in_the_build_only":
                    _diff_only_the_build(scene, twin)})
    return out


FAULTS = (
    ("job_missing", {"jobs": ("suites:success",)}),
    ("job_not_success", {"jobs": ("suites:success", "registry:cancelled")}),
    ("base_moved", {"contains": False}),
    ("paths_unruled", {"diff_paths": ["core/state_schema.py"]}),
    ("skip_ci", {"texts": ["a fix [skip ci]"]}),
    ("forged_status", {"check_authors": {"governor-bar": "impostor"}}),
)


def random_cases(seed, count):
    """`count` cases from `seed`, one known fault each, and their twins."""
    rng = random.Random(seed)
    out = []
    for index in range(int(count)):
        code, over = rng.choice(FAULTS)
        scene = clean(name="random %d (%s)" % (index, code), **over)
        out.append(Case(scene["name"], (code,), scene, "a clean head"))
    return tuple(out)


def run_random(seed, count):
    """Every random case, then its twin: one fault is one reason, and the twin passes."""
    results = []
    for case in random_cases(seed, count):
        one = run_case(case)
        twin = dict(case.scene)
        twin["name"] = case.name + ", its twin"
        run = dict(twin.get("run") or {})
        run["jobs"] = ["suites:success", "registry:success"]
        twin["run"] = run
        twin["runs"] = []
        twin["contains"] = True
        twin["diff_paths"] = []
        twin["texts"] = []
        twin["check_authors"] = {}
        twin["settings"] = {"required_approvals": ["present", "required: 1"]}
        two = run_case(Case(twin["name"], (), twin))
        one["twin_approved"] = two["approved"] and not two["codes"]
        results.append(one)
    ok = all(one["ok"] and one["twin_approved"] for one in results)
    return {"ok": ok, "seed": int(seed), "count": int(count), "cases": results}


def trouble():
    """The injections the suite owes: unreadable parts, a crash, a repeat."""
    out = []
    scene = clean(name="an unreadable run")
    one = run_case(Case(scene["name"], (), scene),
                   {"unreadable": ("read_run",)})
    out.append({"name": "an unreadable run",
                "ok": one["codes"][:1] == ["run_unreadable"]
                and not one["approved"], "codes": one["codes"]})
    scene = clean(name="a host that falls over")
    one = run_case(Case(scene["name"], (), scene), {"crash": ("pr_state",)})
    out.append({"name": "a host that falls over",
                "ok": one["codes"] == ["adapter_unknown"], "codes": one["codes"]})
    scene = clean(name="a repeated read")
    first = run_case(Case(scene["name"], (), scene))
    second = run_case(Case(scene["name"], (), scene))
    out.append({"name": "a repeat is the same answer",
                "ok": first["codes"] == second["codes"] and
                first["approved"] == second["approved"],
                "codes": first["codes"]})
    foreign = clean(name="foreign fields", surprise={"an": "extra key"},
                    settings={"required_approvals": ["present", "required: 1"],
                              "an_unread_setting": ["present", "on"]})
    one = run_case(Case(foreign["name"], (), foreign))
    out.append({"name": "foreign fields are read past", "ok": one["ok"],
                "codes": one["codes"]})
    return out


def everything(seed=None, count=None):
    """The whole suite: fixed cases, twins, trouble, and the random cases."""
    base = run_suite()
    extra = dict(base)
    extra["trouble"] = trouble()
    extra["twin_diff"] = twin_diff()
    if seed is not None and count:
        extra["random"] = run_random(seed, count)
    extra["ok"] = (base["ok"]
                   and all(one["ok"] for one in extra["trouble"])
                   and all(one["differs_in_the_build_only"]
                           for one in extra["twin_diff"])
                   and (extra.get("random", {}).get("ok", True)))
    return extra
