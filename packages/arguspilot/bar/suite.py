"""The refusal-test suite as data, driven through the shipped function.

A case is a scene — the host state a PR would have — and the reasons the bar must
give for it. The suite builds the scene, and every case goes through
`bar.decide` (which READS each input) and, where the case is about a write,
through `approval.approve_one`. No case hands the evaluator a made cfg: an input
a scene does not state is absent, which is how the absent-input codes are shown.

  * every case's own reason codes, exactly (one cause wearing another's code
    fails);
  * the twin of the red case, which differs in the **build alone** (the run's
    jobs) and must be approved — a bar that refuses everything cannot pass;
  * the bar's reason recorded apart from the host's answer;
  * injected trouble: an unreadable part, a call that raises, a repeat, foreign
    fields, a moved head, an unreadable re-read, a value drift, an offset time;
  * `random_cases(seed, count)`: one known fault per case, its own code, and a
    twin that passes, drawn from the same faults.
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
_PKG = os.path.dirname(_HERE)
_CORE = os.path.join(_REPO, "core")
for _path in (_CORE, _PKG, _HERE):
    if _path not in sys.path:
        sys.path.insert(0, _path)

import interfaces as ifc  # noqa: E402
import approval  # noqa: E402
import decision  # noqa: E402
import drift  # noqa: E402
import bar_evaluator as evaluator  # noqa: E402
import evidence  # noqa: E402
import inventory  # noqa: E402
import refs  # noqa: E402
import refusal  # noqa: E402

INTERFACE = "Suite"
#: The controls this module is the live implementation of (CTL-1).
CONTROLS = ()
BASE_REF = "integration/s1"
MAIN = "main"
WF_PATH = ".github/workflows/ci.yml"
WF_NAME = "CI"


def _fake_module():
    """The repository's fake host, loaded by path: test code, never on sys.path."""
    if not hasattr(_fake_module, "module"):
        path = os.path.join(_REPO, "core", "tests", "fakes", "fake_code_host.py")
        spec = importlib.util.spec_from_file_location("s5_suite_fake", path)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        _fake_module.module = module
    return _fake_module.module


def workflow_text(name=WF_NAME, jobs=("suites", "registry")):
    """One workflow file as the manifest's display name maps to its job ids."""
    lines = ["name: %s" % name, "on:", "  pull_request:", "jobs:"]
    for job in jobs:
        lines += ["  %s:" % job, "    runs-on: windows-latest", "    steps:",
                  "      - run: echo ok"]
    return "\n".join(lines) + "\n"


def files_for(jobs=("suites", "registry"), steps=None, python="3.10"):
    """The files a base carries: the manifest, the workflow, the pre-push map."""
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
        "manifest": list(jobs or ("suites", "registry")),
        "python": "3.10",
        "steps": [{"job": WF_NAME, "name": "registry", "cost_s": 8,
                   "command": ["python", "-c", "pass"]}],
        "settings": {"required_approvals": ["present", "required: 1"]},
        "checks": [],
        "approvals": ["gov-bot"],
        "run": {"status": "success",
                "jobs": [_stated(one) for one in (jobs or ("suites", "registry"))],
                "started_at": "2026-12-24T10:00:00Z"},
        "runs": [],
        "trees": {},
        "diff_paths": [],
        "declared_tier": "T2",
        "rulings": [],
        "texts": [],
        "check_authors": {},
        "accounts": {"agent": ["agent-bot"], "owner": ["owner-acct"],
                     "governor": ["gov-bot"]},
        "merge_sha": None,
        "mergeable": True,
        "commit_message": "a change",
        "pr_title": "a change",
        "pr_body": "",
        "contains": True,
        "absent": [],
    }
    if base_ref == MAIN:
        # MRG-5: an admission scene states its A/B verdict — the suite's own
        # cases state a PASS, and a scene that leaves it out is refused
        scene["ab_verdict"] = "PASS"
    scene.update(over)
    return scene


class SceneHost:
    """The fake host a scene describes, with the readers the bar actually uses."""

    def __init__(self, scene, *, injections=None, extra=None):
        fake = _fake_module()
        self.scene = dict(scene)
        self.injections = dict(injections or {})
        self.extra = dict(extra or {})
        self.host = fake.FakeCodeHost()
        self.base_ref = scene.get("base_ref") or BASE_REF
        self.base_sha = fake.BASE_SHA
        self.head_sha = fake.HEAD_SHA
        self.host.refs[self.base_ref] = self.base_sha
        self.host.refs.setdefault("main", self.base_sha)
        if scene.get("manifest") is not None:
            for path, text in files_for(tuple(scene.get("manifest") or ()),
                                        scene.get("steps"),
                                        scene.get("python") or "3.10").items():
                self.host.blobs[(self.base_sha, path)] = text.encode("utf-8")
        if scene.get("head_ref"):
            self.host.refs[scene["head_ref"]] = self.head_sha
        for sha, tree in (scene.get("trees") or {}).items():
            self.host.shas.add(sha)
            self.host.parents.setdefault(sha, (self.base_sha,))
            self.host.trees[sha] = tree
        self.host.trees[self.head_sha] = (scene.get("trees") or {}).get(
            self.head_sha, "tree-head")
        self.host.trees[self.base_sha] = (scene.get("trees") or {}).get(
            self.base_sha, "tree-base")
        self.host.settings[self.base_ref] = dict(
            (name, tuple(value)) for name, value in
            (scene.get("settings") or {}).items())
        self.host.settings.setdefault("main", {"owner_only_merge": ("present", "owner")})
        self.number = self.host.open_pr(scene["head_ref"], self.base_ref,
                                        scene.get("pr_title") or "a change",
                                        "body", "bvh:suite")
        run = scene.get("run") or {}
        self.host.runs = {"run-1": ifc.RunView(
            "run-1", self.head_sha, run.get("status", "success"),
            jobs=tuple(run.get("jobs") or ()), started_at=run.get("started_at"))}
        for index, listed in enumerate(scene.get("runs") or ()):
            key = "run-0%d" % index
            self.host.runs[key] = ifc.RunView(
                key, listed.get("sha") or self.head_sha,
                listed.get("status", "success"), jobs=tuple(listed.get("jobs") or ()),
                started_at=listed.get("started_at"))
        self._approved = {}
        for call in self.injections.get("unreadable") or ():
            self._break(call, None)
        for call in self.injections.get("crash") or ():
            self._break(call, RuntimeError)

    # -- what the bar reads ------------------------------------------------
    def pr_state(self, number):
        if self.injections.get("reread_unreadable") and self._rereads() > 1:
            raise ifc.InterfaceRefused("CodeHost", "pr_state",
                                       ifc.ADAPTER_UNKNOWN, "down")
        fake = _fake_module()
        scene = self.scene
        head = scene.get("moved_to") or self.head_sha
        view = ifc.PrView("example/repo", int(number),
                          scene.get("head_ref") or "topic", head,
                          scene.get("base_ref") or BASE_REF, self.base_sha,
                          scene.get("author") or "agent-bot", "open",
                          scene.get("mergeable", True),
                          (self.head_sha if scene.get("merge_sha") == "head"
                           else scene.get("merge_sha")),
                          tuple(account for account, _h in self._approved.values())
                          or tuple(scene.get("approvals") or ()),
                          tuple(scene.get("checks") or ()))
        return view

    def _rereads(self):
        self._count = getattr(self, "_count", 0) + 1
        return self._count

    def approvals_at(self, number, head):
        out = []
        for account, (number_one, approved_head) in self._approved.items():
            if number_one == int(number):
                out.append((type("A", (), {"id": account})(), approved_head))
        if not out and self.scene.get("approvals"):
            for account in self.scene["approvals"]:
                out.append((type("A", (), {"id": account})(),
                            self.scene.get("approved_at") or self.head_sha))
        return tuple(out)

    def compare(self, base, head):
        """The host's own answer: up to date, or behind, or unreadable."""
        if self.scene.get("contains") == "unread":
            raise ifc.InterfaceRefused("CodeHost", "compare",
                                       ifc.ADAPTER_UNKNOWN, "down")
        return ifc.Compare(base, head,
                           up_to_date=bool(self.scene.get("contains", True)),
                           ahead=0, behind=0 if self.scene.get("contains", True)
                           else 7)

    def runs_for_commit(self, repo, sha):
        return [one for one in self.host.runs.values() if one.sha == sha]

    def read_run(self, run_id):
        return self.host.runs[run_id]

    def read_settings(self, ref):
        return self.host.read_settings(ref)

    def required_checks(self, ref):
        return self.host.required_checks(ref)

    def read_pr_comments(self, number):
        return tuple(self.scene.get("comments") or ())

    def read_blob(self, rev, path):
        return self.host.read_blob(rev, path)

    def tree_of(self, rev):
        return self.host.tree_of(rev)

    def same_tree(self, left, right):
        one, two = self.host.tree_of(left), self.host.tree_of(right)
        return type("Same", (), {"same": one == two, "why": "", "known": True})()

    def lookup_by_key(self, key):
        if key in self._approved:
            return ifc.Found(key, "approval-%s" % key, "approval")
        raise ifc.InterfaceRefused("CodeHost", "lookup_by_key",
                                   ifc.KEY_LOOKUP_MISSING, key)

    def changed_paths(self, base, head):
        return tuple(self.scene.get("diff_paths") or ())

    def commit_message(self, sha):
        return str(self.scene.get("commit_message") or "")

    def pr_text(self, number):
        return (str(self.scene.get("pr_title") or ""),
                str(self.scene.get("pr_body") or ""))

    def list_prs(self, base_ref):
        return [self.pr_state(self.number)]

    def approve(self, number, expected_head, intent_key):
        self._approved[intent_key] = ("gov-bot", expected_head)
        return ifc.Delivery("read_back", key=intent_key,
                            remote_id="approval-%d" % int(number),
                            read_back=expected_head)

    def revoke_approval(self, number, intent_key):
        self._approved.pop(intent_key, None)
        return ifc.Delivery("read_back", key=intent_key,
                            remote_id="revoke-%d" % int(number))

    def post_check(self, sha, name, state, summary, intent_key):
        return ifc.Delivery("posted", key=intent_key, remote_id=name)

    def _break(self, call, kind):
        def refuse(*args, **kwargs):
            if kind is None:
                raise ifc.InterfaceRefused("CodeHost", call,
                                           ifc.ADAPTER_UNKNOWN, call)
            raise kind("the host fell over in %s" % call)
        setattr(self, call, refuse)


class Writer:
    """A stand-in for RemoteWriter: one write per head, the answer it returns."""

    def __init__(self, outcome="CONFIRMED"):
        self.outcome = outcome
        self.sent = []

    def send(self, adapter, call, *, kind, target, body="", key=None, **kwargs):
        self.sent.append((kind, target, key))
        try:
            call(adapter, key)
        except Exception:                          # noqa: BLE001 - after entry
            try:
                adapter.lookup_by_key(key)
            except Exception:                      # noqa: BLE001 - doubt
                return type("Out", (), {"result": type("R", (), {
                    "outcome": "OUTCOME_UNKNOWN"})(), "sent": True, "why": ""})()
        return type("Out", (), {"result": type("R", (), {
            "outcome": self.outcome})(), "sent": True, "why": ""})()


def _absent(scene, key):
    return key in (scene.get("absent") or ())


def stores_for(scene, host):
    absent = scene.get("absent") or ()
    accounts = scene.get("accounts") or {
        "agent": ("agent-bot",), "owner": ("owner-acct",),
        "governor": ("gov-bot",)}
    return decision.Stores(
        diff=None if "diff" in absent else host.changed_paths,
        tested_tree=None if "tested_tree" in absent else (
            (scene.get("trees") or {}).get(host.head_sha, "tree-head")),
        receipts=None if "receipts" in absent else (lambda pr: ()),
        rulings=None if "rulings" in absent else (lambda: ()),
        accounts=None if "accounts" in absent else (lambda: accounts),
        texts=None if "texts" in absent else (lambda pr: (
            ("commit", host.commit_message(pr.head_sha)),
            ("title", host.pr_text(pr.number)[0]),
            ("body", host.pr_text(pr.number)[1]))),
        check_authors=None if "check_authors" in absent
        else (lambda pr: dict(scene.get("check_authors") or {})),
        expected_contains=bool(scene.get("expect_contains")),
        sprint=str(scene.get("sprint") or ""))


def evaluate_scene(scene, injections=None):
    """Read the scene through the shipped decide; the answer is the bar's own."""
    import admission
    host = SceneHost(scene, injections=injections)
    domains = stores_for(scene, host)
    contains = scene.get("contains", True)
    cfg = {"contains": None if contains == "unread" else contains}
    read, bar, _unread, _stock = decision.read_all(host, host.number, domains,
                                                   cfg=cfg)
    base = scene.get("base_ref") or BASE_REF
    # MRG-5 (reviewer's rows 4 and r34): the base is compared with the names the
    # project declares -- `main` and the sprint branches -- after removing ONE
    # known prefix. A base that is no declared name refuses by name (an unknown
    # base is never "not main", which would let it pass as a step PR), and a
    # scene that does not state its A/B verdict is refused too: a missing
    # verdict is not a PASS.
    names = [MAIN, BASE_REF]
    sprint = str(scene.get("sprint") or "")
    if sprint:
        names.append("integration/%s" % sprint)
    try:
        admission_pr = refs.declared(base, names=names,
                                     call="evaluate_scene") == MAIN
    except Exception as exc:                       # noqa: BLE001 - named
        raise refusal.BarRefused(
            "evaluate_scene", getattr(exc, "code", None) or "ref_unknown",
            "the scene's base %r names no declared base" % (base,)) from None
    if admission_pr:
        if "ab_verdict" not in scene:
            raise refusal.BarRefused(
                "evaluate_scene", "ab_verdict_missing",
                "the scene %r is an admission and states no ab_verdict: a "
                "missing verdict is not a PASS"
                % (scene.get("name") or "",))
        tested = (scene.get("trees") or {}).get(host.head_sha, "tree-head")
        bar["expect_contains"] = True
        bar["tested_tree"] = tested
        bar["tested_head"] = host.head_sha
        one = admission.check(read, admission.judged(
            scene.get("ab_verdict"), tested, host.head_sha), bar)
        return one, host
    answer = decision.decide(host, host.number, domains, cfg=cfg)
    return answer, host


def build(scene, injections=None):
    """The fake host a scene describes, with any injected trouble on top."""
    host = SceneHost(scene, injections=injections)
    return host.host, host.number


def _stock(scene, host):
    if scene.get("manifest") is None:
        return None
    try:
        return inventory.read(host.host, scene.get("base_ref") or BASE_REF)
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
    """A refused case: its scene is the clean one with the named fault."""
    return Case(name, tuple(expect), clean(name=name, **over), twin_of)


def CASES():
    """The refused cases and their twins, each with its own reason."""
    out = [Case("a clean head", (), clean())]
    owned = ["owner-acct", "gov-bot"]
    out.append(red_case("a job is missing", ("job_missing",),
                        twin_of="the passing twin",
                        run={"status": "success", "jobs": ["suites:success"],
                             "started_at": "2026-12-24T10:00:00Z"},
                        approvals=owned))
    out.append(red_case("a job is skipped", ("job_not_success",),
                        twin_of="the passing twin",
                        run={"status": "success",
                             "jobs": ["suites:success", "registry:skipped"],
                             "started_at": "2026-12-24T10:00:00Z"}))
    out.append(red_case("the run failed", ("run_not_success",),
                        run={"status": "failure",
                             "jobs": ["suites:success", "registry:success"],
                             "started_at": "2026-12-24T10:00:00Z"}))
    out.append(red_case("an earlier run timed out", ("run_earlier_red",),
                        runs=[{"status": "timed_out",
                               "jobs": ["suites:failure"],
                               "started_at": "2026-12-24T09:00:00Z"}]))
    out.append(red_case("two runs at one moment", ("run_ambiguous",),
                        runs=[{"status": "failure",
                               "jobs": ["suites:success"],
                               "started_at": "2026-12-24T10:00:00Z"}],
                        run={"status": "success",
                             "jobs": ["suites:success", "registry:success"],
                             "started_at": "2026-12-24T10:00:00Z"}))
    out.append(red_case("a zone that reorders the runs", ("run_not_success",),
                        runs=[{"status": "in_progress",
                               "jobs": ["suites:success", "registry:success"],
                               "started_at": "2026-12-24T09:00:00-05:00"}],
                        run={"status": "success",
                             "jobs": ["suites:success", "registry:success"],
                             "started_at": "2026-12-24T10:00:00Z"}))
    out.append(red_case("a job with no state", ("job_state_unknown",),
                        run={"status": "success", "jobs": ["suites",
                                                           "registry:success"],
                             "started_at": "2026-12-24T10:00:00Z"}))
    out.append(red_case("the rule states no count", ("rule_unread",),
                        settings={}))
    out.append(red_case("the head's texts are absent", ("texts_unread",),
                        absent=["texts"]))
    out.append(red_case("no diff was read", ("diff_unread",), absent=["diff"]))
    out.append(red_case("no receipts were read", ("receipts_unread",),
                        absent=["receipts"]))
    out.append(red_case("no check authors were read", ("check_authors_unread",),
                        absent=["check_authors"]))
    out.append(red_case("no accounts were read", ("accounts_unread",),
                        absent=["accounts"]))
    out.append(red_case("an account stands in two lists", ("account_ambiguous",),
                        accounts={"agent": ["gov-bot"], "owner": ["gov-bot"],
                                  "governor": ["gov-bot"]}))
    out.append(red_case("the base is not read", ("contains_unread",),
                        contains="unread"))
    out.append(red_case("the base moved", ("base_moved",), contains=False))
    out.append(red_case("a T3 path with no ruling", ("paths_unruled",),
                        diff_paths=["core/paths.py"]))
    out.append(red_case("the head asks CI to skip", ("skip_ci",),
                        commit_message="a fix [skip ci]"))
    out.append(red_case("the title carries a done marker", ("done_marker",),
                        pr_title="closing #done"))
    out.append(red_case("the body carries smart syntax", ("smart_commit",),
                        pr_body="fixes #12"))
    out.append(red_case("a check from another app", ("forged_status",),
                        check_authors={"governor-bar": "impostor"}))
    out.append(red_case("the merge result is not computed", ("merge_pending",),
                        base_ref=MAIN, expect_contains=True, merge_sha=None,
                        mergeable=True))
    out.append(red_case("the merge conflicts", ("merge_conflict",),
                        base_ref=MAIN, expect_contains=True, merge_sha=None,
                        mergeable=False))
    out.append(red_case("a Jira smart commit", ("smart_commit",),
                        commit_message="WK-12 #resolve"))
    out.append(red_case("a skip mark in its other spelling", ("skip_ci",),
                        pr_body="***NO_CI***"))
    out.append(red_case("the inventory is absent", ("inventory_missing",),
                        manifest=None))

    return tuple(out)


def run_case(case, injections=None):
    """One case: the verdict, its codes, and the host's answer beside it."""
    answer = None
    try:
        answer, host = evaluate_scene(case.scene, injections)
        codes = answer.codes
        approved = answer.approved
    except refusal.BarRefused as exc:
        # a scene this module will not judge (no ab_verdict, an unreadable base)
        # is refused by its own code, never run as a crash and never a pass
        return {"name": case.name, "expect": list(case.expect),
                "codes": [exc.code], "approved": False, "ok": False,
                "host": {}}
    except Exception as exc:                       # noqa: BLE001 - a failure
        return {"name": case.name, "expect": list(case.expect),
                "codes": ["crash: %s" % type(exc).__name__], "approved": False,
                "ok": False, "host": {}}
    return {"name": case.name, "expect": list(case.expect), "codes": codes,
            "approved": approved,
            "ok": codes == list(case.expect) and approved == (not case.expect),
            "necessity": getattr(getattr(answer, "verdict", None), "necessity",
                                 "unknown"),
            "override": list(getattr(getattr(answer, "verdict", None),
                                     "override", ()) or ()),
            "host": {"head": getattr(answer.read, "head", ""),
                     "approvals": list(getattr(getattr(answer.read, "pr", None),
                                               "approvals", ()) or ())}}


def _twin(scene):
    """The same scene with every fault put right: the build and every input."""
    twin = clean(name=scene.get("name", "") + ", its twin",
                 base_ref=scene.get("base_ref") or BASE_REF)
    for key in ("head_ref", "author", "manifest", "python", "steps"):
        if key in scene:
            twin[key] = scene[key]
    twin["run"] = {"status": "success",
                   "jobs": ["suites:success", "registry:success"],
                   "started_at": "2026-12-24T10:00:00Z"}
    twin["settings"] = {"required_approvals": ["present", "required: 1"]}
    twin["approvals"] = ["gov-bot"]
    twin["absent"] = []
    twin["contains"] = True
    twin["diff_paths"] = []
    twin["check_authors"] = {}
    twin["trees"] = {}
    twin["merge_sha"] = "head" if (twin.get("base_ref") == MAIN) else None
    twin["mergeable"] = True
    twin["expect_contains"] = False
    if (twin.get("base_ref") or BASE_REF) == MAIN:
        # the twin of an admission scene states a PASS, like its clean builder:
        # the verdict is a fact the scene carries, never a default
        twin["ab_verdict"] = "PASS"
    else:
        twin.pop("ab_verdict", None)
    return twin


def run_suite(cases=None):
    """Every case, then the twins: the red one refused, the same scene approved."""
    cases = tuple(cases or CASES())
    results = [run_case(case) for case in cases]
    twins = []
    for case in cases:
        if not case.twin_of:
            continue
        twin = _twin(case.scene)
        one = run_case(Case(twin["name"], (), twin))
        twins.append({"name": twin["name"], "for": case.name,
                      "codes": one["codes"], "approved": one["approved"],
                      "ok": not one["codes"] and one["approved"]})
    ok = all(one["ok"] for one in results) and all(one["ok"] for one in twins)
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


BUILD_CODES = ("job_missing", "job_not_success")


def _build_twin(scene):
    """Only the build put right: the twin the plan names, one field changed."""
    twin = dict(scene)
    run = dict(scene.get("run") or {})
    run["jobs"] = ["suites:success", "registry:success"]
    run["status"] = "success"
    twin["run"] = run
    return twin


def twin_diff(cases=None):
    """The build cases and their twins, compared field by field."""
    cases = tuple(cases or CASES())
    out = []
    for case in cases:
        if not case.twin_of or (case.expect and case.expect[0] not in BUILD_CODES):
            continue
        out.append({"red": case.name,
                    "differs_in_the_build_only":
                    _diff_only_the_build(case.scene, _build_twin(case.scene))})
    return out


def trouble():
    """The injections the suite owes, each with the code it must give."""
    out = []
    scene = clean(name="an unreadable run")
    answer, _host = evaluate_scene(scene, {"unreadable": ("read_run",)})
    out.append({"name": "an unreadable run",
                "ok": answer.codes[:1] == ["run_unreadable"] or
                "run_unreadable" in answer.codes, "codes": answer.codes})
    scene = clean(name="a host that falls over")
    answer, _host = evaluate_scene(scene, {"crash": ("pr_state",)})
    out.append({"name": "a host that falls over",
                "ok": answer.codes == ["adapter_unknown"], "codes": answer.codes})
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
    out.append({"name": "foreign fields are read past",
                "ok": one["approved"], "codes": one["codes"]})
    other = clean(name="an approval on another head", approved_at="d" * 40)
    answer, _host = evaluate_scene(other)
    notes = [one.code for one in getattr(answer.verdict, "notes", ())]
    out.append({"name": "an approval of another head is a note, not a refusal",
                "ok": "approval_of_another_head" in notes and answer.approved,
                "codes": notes})
    return out


def approval_trouble():
    """The write path's own drills: a lost reply, an unreadable re-read, a revoke."""
    out = []
    scene = clean(name="a lost reply")
    host = SceneHost(scene)
    original = host.approve
    calls = []

    def lost(number, head, key):
        calls.append(head)
        original(number, head, key)
        raise ifc.InterfaceRefused("CodeHost", "approve", ifc.ADAPTER_UNKNOWN)

    host.approve = lost
    verdict = decision.decide(host, host.number, stores_for(scene, host))
    writer = Writer()
    first = approval.approve_one(host, verdict.read, verdict.verdict,
                                 writer=writer, settle=30, account="gov-bot")
    second = approval.approve_one(host, verdict.read, verdict.verdict,
                                  writer=writer, settle=30, account="gov-bot")
    out.append({"name": "a lost reply is settled by the look-up",
                "ok": first.state == "approved" and second.state == "already"
                and len(calls) == 1,
                "codes": first.codes})
    scene = clean(name="an unreadable re-read")
    host = SceneHost(scene, injections={"reread_unreadable": True})
    verdict = decision.decide(host, host.number, stores_for(scene, host))
    one = approval.approve_one(host, verdict.read, verdict.verdict,
                               writer=Writer(), settle=30, account="gov-bot")
    out.append({"name": "an unreadable re-read is unknown, tried again",
                "ok": one.state == "unknown" and one.codes == ["approval_unread"],
                "codes": one.codes})
    scene = clean(name="a failed revoke")
    host = SceneHost(scene)

    def broken(number, key):
        raise ifc.InterfaceRefused("CodeHost", "revoke_approval",
                                   ifc.ADAPTER_UNKNOWN)

    host.revoke_approval = broken
    one = approval.revoke(host, host.number, host.head_sha,
                          reason=refusal.make("base_moved", host.number, "x"),
                          writer=Writer(), settle=30)
    out.append({"name": "a failed revoke has its own state",
                "ok": one.state == "revoke_failed" and "revoke_failed" in one.codes,
                "codes": one.codes})
    return out


def drift_trouble():
    """The drift read's drills: a value changed, a ref nobody onboarded."""
    out = []
    reader = drift.Reader(
        read=lambda ref: [ifc.SettingView("required_approvals", "present", "0")],
        expected={"main": {"required_approvals": "present"}}, clock=lambda: 1000.0)
    one = reader.tick(now=1000.0, refs=("main",))
    out.append({"name": "a count that fell to zero is a change",
                "ok": one.codes == ["setting_changed"], "codes": one.codes})
    reader = drift.Reader(read=lambda ref: [ifc.SettingView("x", "present", None)],
                          expected={}, clock=lambda: 1000.0)
    one = reader.tick(now=1000.0, refs=("main",))
    out.append({"name": "a ref nobody onboarded is named",
                "ok": "setting_unonboarded" in one.codes, "codes": one.codes})
    return out


FAULTS = (
    ("job_missing", {"run": {"status": "success", "jobs": ["suites:success"],
                             "started_at": "2026-12-24T10:00:00Z"}}),
    ("job_not_success", {"run": {"status": "success",
                                 "jobs": ["suites:success", "registry:skipped"],
                                 "started_at": "2026-12-24T10:00:00Z"}}),
    ("run_not_success", {"run": {"status": "failure",
                                 "jobs": ["suites:success", "registry:success"],
                                 "started_at": "2026-12-24T10:00:00Z"}}),
    ("texts_unread", {"absent": ["texts"]}),
    ("diff_unread", {"absent": ["diff"]}),
    ("receipts_unread", {"absent": ["receipts"]}),
    ("check_authors_unread", {"absent": ["check_authors"]}),
    ("base_moved", {"contains": False}),
    ("paths_unruled", {"diff_paths": ["core/state_schema.py"]}),
    ("skip_ci", {"commit_message": "a fix [skip ci]"}),
    ("forged_status", {"check_authors": {"governor-bar": "impostor"}}),
    ("run_ambiguous", {"runs": [{"status": "failure",
                                 "jobs": ["suites:success"],
                                 "started_at": "2026-12-24T10:00:00Z"}],
                       "run": {"status": "success",
                               "jobs": ["suites:success", "registry:success"],
                               "started_at": "2026-12-24T10:00:00Z"}}),
    ("accounts_unread", {"absent": ["accounts"]}),
    ("account_ambiguous", {"accounts": {"agent": ["gov-bot"],
                                        "owner": ["gov-bot"],
                                        "governor": ["gov-bot"]}}),
    ("contains_unread", {"contains": "unread"}),
    ("merge_pending", {"base_ref": MAIN, "expect_contains": True,
                       "merge_sha": None, "mergeable": True}),
    ("merge_conflict", {"base_ref": MAIN, "expect_contains": True,
                        "merge_sha": None, "mergeable": False}),
    ("job_state_unknown", {"run": {"status": "success",
                                   "jobs": ["suites", "registry:success"],
                                   "started_at": "2026-12-24T10:00:00Z"}}),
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
        twin = _twin(case.scene)
        two = run_case(Case(twin["name"], (), twin))
        one["twin_approved"] = two["approved"] and not two["codes"]
        results.append(one)
    ok = all(one["ok"] and one["twin_approved"] for one in results)
    return {"ok": ok, "seed": int(seed), "count": int(count), "cases": results}


def everything(seed=None, count=None):
    """The whole suite: fixed cases, twins, the drills, and the random cases."""
    base = run_suite()
    extra = dict(base)
    extra["trouble"] = trouble()
    extra["approval_trouble"] = approval_trouble()
    extra["drift_trouble"] = drift_trouble()
    extra["twin_diff"] = twin_diff()
    if seed is not None and count:
        extra["random"] = run_random(seed, count)
    extra["ok"] = (base["ok"]
                   and all(one["ok"] for one in extra["trouble"])
                   and all(one["ok"] for one in extra["approval_trouble"])
                   and all(one["ok"] for one in extra["drift_trouble"])
                   and all(one["differs_in_the_build_only"]
                           for one in extra["twin_diff"])
                   and (extra.get("random", {}).get("ok", True)))
    return extra
