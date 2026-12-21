"""Pre-dispatch and pre-acceptance checks, ported from argus-pilot's dispatch gate.

arguspilot source: dachent/argus-pilot@591a5e2873262a1f1e14dc4b31e4882d6aea9321
source path: src/dispatch_gate.py

The source module is a dispatch-loop gate for one ticket-backed delivery flow. This
port keeps the checks a merge bar can evaluate from tracker, receipt and worktree
evidence, and drops the machinery whose inputs the harness does not carry:

kept
  check_artifact_binding   the acceptance contract is immutable except through a
                           new dispatch
  check_task               the task declares an artifact contract, a concrete
                           verifier argv and a top-level seal
  check_worktree           a caller-supplied worktree manifest is non-synced, has
                           absolute paths confined to the allowed roots, and
                           carries no forbidden path marker
  check_collisions         stage-aware branch/worktree collision check
  check_plan               a published plan and its read-back digest
  check_intake             a full-ticket intake record and live change detection
  check_receipt            a delivery receipt that validates
  gate                     composes the checks above and fails closed

dropped, each with the input it read (see docs/steps/S-IMP.md)
  check_ledger, check_concurrency, _open_ledger, _lease_state, _suite_state
      the arguspilot_lite ledger, which becomes control.db in S2 and is not ported
  check_serial, check_production, load_stack, cluster_for, parent_landed,
  allowed_worktree_bases, check_venv, check_pod's stack/venv plumbing
      the pods/ and tasks/ source-project files, dropped by the plan
  check_seat, _glm_target, _delegate_model, _parse_iso8601
      the source project's derived-seat receipt; model routing is GOV-5/S7a here
  check_council, check_native_review
      the council and native-review modules, cut by the plan (COU-4)
  check_rebaseline_admission, _git_clean's rebaseline_core import
      the source project's rebaseline admission, not in the port list
  _runner_command
      the source project's runner CLI; the harness runner has its own argv

fidelity notes
  * reason(), load(), sha256_file(), _norm(), _under_roots(), _confined(),
    check_artifact_binding, check_collisions, check_plan's plan/readback calls,
    check_intake's sprint-set record demand and check_receipt keep the source bodies.
  * check_task takes the task dict instead of loading tasks/<KEY>.json; the checks
    that needed the source project's own test list (lane_not_glm,
    test_path_absent_on_main) are dropped, and the seal is compared against the
    verifier's own `.py` arguments (the source required a `tests/` prefix).
  * check_worktree takes the manifest dict instead of loading pods/<KEY>.json; its
    stack-cluster base rule is reduced to the unstacked base, origin/main.
  * check_intake and check_receipt gained an injectable reader/validator so their
    clean twins can run offline under the module's own selftest token.
  * the selftest is new: it covers the kept checks only, refusal and clean twin.

This module is a library for the bar evaluator (S5) and the transition wrapper
(S6). It writes nothing except through the modules it calls, and it never reads or
writes a council row.
"""
import argparse
import hashlib
import json
import os
import re
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).parent
sys.path.insert(0, str(ROOT))
import artifact_acceptance
import selftest_gate

# Caller-supplied worktree manifests are held to this repository root; the
# source project's checkout is replaced by a neutral placeholder.
REPO = Path("C:/Dev/workspaces/example-repo")
GIT_REPO = REPO
WORKSPACE_ROOTS = ("C:/Dev/workspaces",)
FORBIDDEN_MARKS = (
    "onedrive", "sharepoint", "example-org",
    "example-documents", "example-repo", "example-finance-share",
    "example-live-output", "example-backups", "c:/dev/worktrees", "c:/dev/gitdirs",
)
RECEIPT_MAX_AGE_S = 86400
HEX64 = re.compile(r"^[0-9a-f]{64}$")
SHA40 = re.compile(r"^[0-9a-f]{40}$")
DIFF_FILTER = "ACMRD"
PLACEHOLDER = re.compile(r"\{[a-zA-Z_]+\}")
PRE_STAGES = {"init"}
LIVE_STAGES = {"dispatch", "rebaseline", "verify", "accept", "record"}
EXTRA_STAGES = {"status", "journal", "lane", "timeouts"}
ALL_STAGES = PRE_STAGES | LIVE_STAGES | EXTRA_STAGES


def _git(wt, *args):
    """A plain git call in the given worktree; callers fail closed on nonzero."""
    return subprocess.run(["git", "-C", str(wt), *args],
                          capture_output=True, text=True, timeout=60)


def reason(errors, code, detail, limit=300):
    errors.append({"code": code, "detail": str(detail)[:limit]})


def load(p, errors, code):
    if not p.is_file():
        reason(errors, code, str(p))
        return None
    return json.loads(p.read_text(encoding="utf-8"))


def sha256_file(p):
    return hashlib.sha256(Path(p).read_bytes()).hexdigest()


def _norm(p):
    """Comparison form of a path: forward slashes, lowercase, no trailing /."""
    return str(p).replace("\\", "/").rstrip("/").lower()


def _under_roots(path, roots):
    n = _norm(path)
    for r in roots:
        rn = _norm(r)
        if n == rn or n.startswith(rn + "/"):
            return True
    return False


def _confined(path, roots):
    """Containment after Path.resolve(): BOTH sides resolved, so `..`
    segments are collapsed before comparison."""
    try:
        resolved = str(Path(path).resolve())
    except OSError:
        return False
    for r in roots:
        try:
            rr = str(Path(r).resolve())
        except OSError:
            continue
        if _under_roots(resolved, (rr,)):
            return True
    return False


def check_artifact_binding(t, state_dir, stage, errors):
    """The acceptance contract is immutable except through a new dispatch."""
    if stage not in PRE_STAGES | LIVE_STAGES or stage == "init":
        return None
    block = t.get("artifact_acceptance")
    if not isinstance(block, dict) or not state_dir:
        return None
    path = Path(state_dir) / "state.json"
    if not path.is_file():
        reason(errors, "artifact_acceptance_pin_missing", str(path))
        return None
    try:
        state = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError) as exc:
        reason(errors, "artifact_acceptance_pin_unreadable", exc)
        return None
    pinned = state.get("artifact_acceptance")
    pinned_jira = state.get("jira_acceptance")
    if pinned == block and pinned_jira == t.get("jira_acceptance"):
        return state
    if stage == "dispatch" and (state.get("dispatches") or []):
        return state
    if pinned != block:
        code = ("artifact_acceptance_changed_since_dispatch"
                if state.get("dispatches") else "artifact_acceptance_not_pinned")
    else:
        code = ("jira_acceptance_changed_since_dispatch"
                if state.get("dispatches") else "jira_acceptance_not_pinned")
    reason(errors, code, "re-enter dispatch to reconcile and pin the acceptance contract")
    return state


def check_task(t, errors):
    """The caller-supplied task dict declares an artifact contract, a concrete
    verifier argv and a top-level seal that matches the verifier's paths."""
    if "artifact_acceptance" not in t:
        reason(errors, "artifact_acceptance_missing",
               "declare a Jira-bound artifact contract or a ruled mode=none exemption")
    else:
        artifact_acceptance.validate_task_declaration(t, errors)
    argv = t.get("verifier", {}).get("argv", [])
    if not argv or argv[0] != "{python}":
        reason(errors, "bad_verifier_argv", argv[:2])
    for a in argv:
        if PLACEHOLDER.search(a) and a != "{python}":
            reason(errors, "unresolved_placeholder", a)
        if "*" in a or "?" in a:
            reason(errors, "glob_in_verifier", a)
    paths = [a for a in argv if a.endswith(".py")]
    seal = t.get("seal")
    if not isinstance(seal, list) or not seal:
        reason(errors, "top_level_seal_missing", "runner.py reads task['seal']")
    else:
        if sorted(seal) != sorted(paths):
            reason(errors, "seal_verifier_mismatch", f"{seal} != {paths}")
    if t.get("verifier", {}).get("seal"):
        reason(errors, "inert_verifier_seal", "move seal to top level")
    if t.get("preflight_receipts") is not None and not isinstance(t["preflight_receipts"], list):
        reason(errors, "bad_preflight_receipts", t["preflight_receipts"])
    return t


def check_worktree(key, p, errors):
    """A caller-supplied worktree manifest must declare non_synced=true and
    ABSOLUTE paths. The worktree must live under a workspace root; the
    state_dir under the module root or a workspace root. Forbidden markers
    (synced roots, the example checkout, the central-git roots) reject BOTH
    paths, case-insensitively and in both slash styles, on the DECLARED
    string AND on its resolved form, so `..` escapes refuse. The base is
    origin/main; the source project's stack-cluster conversion is not ported."""
    if p.get("worktree_base") != "origin/main":
        reason(errors, "bad_worktree_base", f"{p.get('worktree_base')!r} not in ['origin/main']")
    if p.get("non_synced") is not True:
        reason(errors, "pod_not_non_synced", p.get("non_synced"))
    for field in ("worktree", "state_dir"):
        v = p.get(field)
        if not isinstance(v, str) or not v.strip() or not Path(v).is_absolute():
            reason(errors, f"{field}_not_absolute", v)
            continue
        try:
            resolved = str(Path(v).resolve())
        except OSError:
            reason(errors, f"{field}_unresolvable", v)
            continue
        for cand in (v, resolved):
            hit = next((m for m in FORBIDDEN_MARKS if m in _norm(cand)), None)
            if hit:
                reason(errors, "forbidden_path_marker",
                       f"{field}={v} (marker: {hit})")
                break
        if field == "worktree":
            if not _confined(v, WORKSPACE_ROOTS):
                reason(errors, "worktree_outside_workspaces", v)
        elif not _confined(v, (str(ROOT),) + tuple(WORKSPACE_ROOTS)):
            reason(errors, "state_dir_outside_roots", v)
    return p


def _branch_checked_out_elsewhere(repo, branch, wt):
    """Path of another worktree with `branch` checked out, else None.
    Fails closed when the worktree list cannot be read."""
    r = subprocess.run(["git", "worktree", "list", "--porcelain"], cwd=repo,
                       capture_output=True, text=True)
    if r.returncode != 0:
        return "<worktree-list-unavailable>"
    cur, hit = None, None
    for line in r.stdout.splitlines():
        if line.startswith("worktree "):
            cur = line[len("worktree "):].strip()
        elif line.strip() == f"branch refs/heads/{branch}" and cur:
            if os.path.normcase(str(Path(cur).resolve())) != \
                    os.path.normcase(str(Path(wt).resolve())):
                hit = hit or cur
    return hit


def check_collisions(key, p, stage, errors, repo=None):
    """Stage-aware. init is IDEMPOTENT: a worktree already sitting on the
    manifest branch re-inits cleanly; only a genuinely foreign worktree (not a
    git worktree, a different HEAD, or the branch checked out elsewhere)
    refuses. A local branch of the same name with NO worktree refuses, and an
    unprovisioned init refuses on any pre-existing local/remote branch. After
    provisioning (live stages) the worktree must exist and belong to THIS pod."""
    repo = Path(repo) if repo else GIT_REPO
    branch = p["branch"]
    wt = Path(p["worktree"])
    if wt.is_dir():
        head = subprocess.run(["git", "-C", str(wt), "rev-parse", "--abbrev-ref", "HEAD"],
                              capture_output=True, text=True)
        if head.returncode != 0:
            reason(errors, "worktree_not_git", str(wt))
            return
        cur = head.stdout.strip()
        if cur != branch:
            reason(errors, "worktree_branch_mismatch",
                   f"{wt} on {cur!r}, expected {branch}")
            return
        other = _branch_checked_out_elsewhere(repo, branch, wt)
        if other:
            reason(errors, "branch_checked_out_elsewhere", other)
        return
    local = subprocess.run(["git", "show-ref", "--verify", "--quiet",
                            f"refs/heads/{branch}"], cwd=repo, capture_output=True)
    if local.returncode == 0:
        reason(errors, "branch_collision", f"refs/heads/{branch} exists but worktree absent")
    if stage in PRE_STAGES:
        r = subprocess.run(["git", "show-ref", "--verify", "--quiet",
                            f"refs/remotes/origin/{branch}"], cwd=repo, capture_output=True)
        if r.returncode == 0:
            reason(errors, "branch_collision", f"refs/remotes/origin/{branch}")
    if stage in LIVE_STAGES:
        reason(errors, "worktree_not_provisioned", str(wt))


def check_plan(key, errors, live=False, out_root=None):
    """A published plan and a read-back whose digest matches it. The source
    project's ledger digest binding and its MISSING_PLAN runbook gaps are not
    ported (no ledger); the refusal code is unchanged."""
    sys.path.insert(0, str(ROOT))
    import jira_plan
    r = jira_plan.plan_check(key, live=live)
    if r["verdict"] != "EXISTING_PLAN_CONSUMED_UNCHANGED":
        reason(errors, "plan_not_published", r["verdict"])
        return r
    rb = jira_plan.readback(key, r["digest"], r.get("comment_id"), live=live,
                            out_root=out_root)
    if not rb.get("ready"):
        reason(errors, "plan_readback_failed", rb.get("status"))
    return r


def _spine_sprint_keys(spine_file=None):
    """The derived sprint keys ("Selected for Development" tickets) from
    selected_set.json via the shared selected_set module, or None when the
    module/file is unreadable or invalid — callers fail closed on None. The
    live intake check demands a record for EVERY key in this derived set."""
    sys.path.insert(0, str(ROOT))
    try:
        import selected_set
    except ImportError:
        return None
    f = Path(spine_file) if spine_file else ROOT / selected_set.FILENAME
    try:
        keys = selected_set.keys(path=f)
    except Exception:
        return None
    if not isinstance(keys, list) or not keys \
            or not all(isinstance(k, str) and k.startswith("PROJ-")
                       for k in keys) \
            or len(set(keys)) != len(keys):
        return None
    return list(keys)


def check_intake(key, errors, live, intake_root=None, spine_file=None,
                 reader=None):
    """Full-ticket intake record. Offline (live=False) returns immediately: an
    offline gate is a wiring check only, the same convention as
    offline_dispatch_refused. Live: a record must first exist for EVERY key in
    the derived selected set (a partial sprint intake refuses with
    intake_incomplete naming the missing keys, BEFORE any live read), then the
    current ticket is re-read and its observed full-fields digest must match
    the record's. Any exception is a controlled refusal, never a crash."""
    if not live:
        return
    sys.path.insert(0, str(ROOT))
    try:
        import jira_intake
        sprint_keys = _spine_sprint_keys(spine_file)
        if sprint_keys is None:
            reason(errors, "intake_incomplete",
                   "selected_set.json unreadable or invalid: cannot "
                   "enumerate the selected sprint keys")
            return
        root = Path(intake_root) if intake_root else ROOT / "intake"
        missing = [k for k in sprint_keys
                   if jira_intake.verify_intake(
                       k, live=False, intake_root=root).get("reason")
                   != "live_required"]
        if missing:
            reason(errors, "intake_incomplete", ",".join(sorted(missing)),
                   limit=4000)
            return
        r = jira_intake.verify_intake(key, live=True, intake_root=root,
                                      reader=reader)
    except Exception as e:
        reason(errors, "intake_verification_error",
               f"{type(e).__name__}: {e}")
        return
    if not isinstance(r, dict) or not r.get("verified"):
        reason(errors, "intake_full_read_required",
               r.get("reason") if isinstance(r, dict) else r)


def check_receipt(key, errors, receipts_root=None, validator=None):
    """A delivery receipt that validates. The source demanded it at settle/DONE;
    the bar calls it for a head that claims a delivered receipt. `validator` is
    injectable so the clean twin can run offline; the default is the real
    ported validator."""
    sys.path.insert(0, str(ROOT / "receipts"))
    import validate_receipt
    f = (Path(receipts_root) if receipts_root else ROOT / "receipts") / f"{key}.json"
    r = load(f, errors, "delivery_receipt_missing")
    if not r:
        return
    v = (validator or validate_receipt.validate)(r)
    if v["status"] != "VALID":
        reason(errors, "delivery_receipt_invalid", v["errors"])


def gate(key, stage, live=False, task=None, pod=None, state_dir=None, repo=None,
         intake_root=None, receipts_root=None, out_root=None, reader=None,
         record_receipt=False, receipt_validator=None):
    """Compose the ported checks. Fails closed: every check appends a reason and
    any reason refuses. A live stage without --live refuses with
    offline_dispatch_refused, the source convention."""
    errors = []
    if stage not in ALL_STAGES:
        reason(errors, "stage_unknown", stage)
    if task is not None:
        check_task(task, errors)
    if pod is not None:
        check_artifact_binding(task or {}, state_dir or pod.get("state_dir"),
                               stage, errors)
        check_collisions(key, pod, stage, errors, repo=repo)
        check_worktree(key, pod, errors)
    if stage in PRE_STAGES | LIVE_STAGES:
        check_plan(key, errors, live, out_root=out_root)
        check_intake(key, errors, live, intake_root=intake_root, reader=reader)
        if record_receipt:
            check_receipt(key, errors, receipts_root, validator=receipt_validator)
    if not live and stage in LIVE_STAGES:
        reason(errors, "offline_dispatch_refused",
               "--live is required for dispatch/verify/accept/record")
    return {"ticket": key, "stage": stage,
            "status": "ADMITTED" if not errors else "REFUSED",
            "errors": errors}


def _ticket_fixture_fields(key):
    """The fields of a ported ticket fixture, read the same way jira_plan.read
    reads it (the fixture is the tracker stub's offline record)."""
    import jira_plan
    p = ROOT / f"ticket_{key.split('-')[-1]}.json"
    d = json.loads(p.read_text(encoding="utf-8"))
    return jira_plan._bound_ticket(key, d)


def selftest():
    """Refusal and clean twin for every kept check. Runs under this module's own
    selftest token so the injected tracker reader and receipt validator are
    admitted; every fixture is synthetic and every write is under a temp root."""
    import shutil
    import tempfile
    sys.path.insert(0, str(ROOT))
    import jira_plan
    import selected_set
    tmp = Path(tempfile.mkdtemp(prefix="dispatch_gate_test_"))
    saved_env = {k: os.environ.get(k) for k in
                 ("ARGUS_SELFTEST", "DELEGATE_CONFIG", "ARGUS_SESSION_ID")}
    saved_worktree_roots = globals()["WORKSPACE_ROOTS"]
    saved_repo = globals()["GIT_REPO"]
    os.environ["ARGUS_SELFTEST"] = selftest_gate.token()
    try:
        # ---- check_artifact_binding: pinned contract is clean, a changed one refuses
        sd = tmp / "state"
        sd.mkdir()
        block = {"mode": "none", "reason": "selftest", "owner_ref": "comment:1"}
        task = {"artifact_acceptance": block, "ticket": "PROJ-771"}
        errs = []
        check_artifact_binding(task, sd, "verify", errs)
        assert [e["code"] for e in errs] == ["artifact_acceptance_pin_missing"], errs
        (sd / "state.json").write_text(json.dumps(
            {"artifact_acceptance": block, "dispatches": [{"id": 1}]}),
            encoding="utf-8")
        errs = []
        check_artifact_binding(task, sd, "verify", errs)
        assert errs == [], errs
        changed = dict(task, artifact_acceptance=dict(block, reason="changed"))
        errs = []
        check_artifact_binding(changed, sd, "verify", errs)
        assert [e["code"] for e in errs] == ["artifact_acceptance_changed_since_dispatch"], errs
        (sd / "state.json").write_text("{not json", encoding="utf-8")
        errs = []
        check_artifact_binding(task, sd, "verify", errs)
        assert [e["code"] for e in errs] == ["artifact_acceptance_pin_unreadable"], errs

        # ---- check_task: a sealed declaration is clean; each fault refuses
        artifact_acceptance.OWNER_REF_RESOLVER = lambda ticket, ref: {
            "resolved": True, "reason": "selftest"}
        try:
            good = {"ticket": "PROJ-771",
                    "artifact_acceptance": {"mode": "none", "reason": "selftest",
                                            "owner_ref": "comment:1"},
                    "verifier": {"argv": ["{python}", "tests/test_a.py"]},
                    "seal": ["tests/test_a.py"]}
            errs = []
            check_task(good, errs)
            assert errs == [], errs
            for bad, code in (
                    (dict(good, seal=[]), "top_level_seal_missing"),
                    (dict(good, verifier={"argv": ["{python}", "tests/test_*.py"]}),
                     "glob_in_verifier"),
                    (dict(good, verifier={"argv": ["{python}", "{workspace}/t.py"]}),
                     "unresolved_placeholder"),
                    (dict(good, verifier={"argv": [], "seal": ["x"]}),
                     "bad_verifier_argv"),
                    (dict(good, verifier={"argv": ["{python}", "tests/test_a.py"],
                                          "seal": ["tests/test_a.py"]}),
                     "inert_verifier_seal")):
                errs = []
                check_task(bad, errs)
                assert code in [e["code"] for e in errs], (code, errs)
            errs = []
            check_task({"verifier": {"argv": ["{python}", "tests/test_a.py"]},
                        "seal": ["tests/test_a.py"]}, errs)
            assert "artifact_acceptance_missing" in [e["code"] for e in errs], errs
        finally:
            artifact_acceptance.OWNER_REF_RESOLVER = None

        # ---- check_worktree: a confined manifest is clean; markers and escapes refuse
        ws = tmp / "ws"
        ws.mkdir()
        globals()["WORKSPACE_ROOTS"] = (str(ws),)
        ok_pod = {"worktree_base": "origin/main", "non_synced": True,
                  "worktree": str(ws / "wt-771"), "state_dir": str(ws / "st")}
        errs = []
        check_worktree("PROJ-771", ok_pod, errs)
        assert errs == [], errs
        for bad, code in (
                (dict(ok_pod, non_synced="yes"), "pod_not_non_synced"),
                (dict(ok_pod, worktree_base="PROJ-758-integration"), "bad_worktree_base"),
                (dict(ok_pod, worktree="c:/users/example-user/onedrive - example-org/documents/wt"),
                 "forbidden_path_marker"),
                (dict(ok_pod, worktree=str(ws) + "/../escape"), "worktree_outside_workspaces"),
                (dict(ok_pod, worktree="relative/wt"), "worktree_not_absolute"),
                (dict(ok_pod, state_dir=str(ws / "wt") + "/../../st"),
                 "state_dir_outside_roots")):
            errs = []
            check_worktree("PROJ-771", bad, errs)
            assert code in [e["code"] for e in errs], (code, [e["code"] for e in errs])

        # ---- check_collisions: a fresh branch in a fresh repo is clean at init
        repo = tmp / "repo"
        repo.mkdir()
        subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
        subprocess.run(["git", "-C", str(repo), "commit", "-q", "--allow-empty",
                        "-m", "x"], check=True,
                       env=dict(os.environ, GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@e",
                                GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t@e"))
        globals()["GIT_REPO"] = repo
        pod = dict(ok_pod, branch="PROJ-771", worktree=str(ws / "not-there"))
        errs = []
        check_collisions("PROJ-771", pod, "init", errs, repo=repo)
        assert errs == [], errs
        errs = []
        check_collisions("PROJ-771", pod, "verify", errs, repo=repo)
        assert [e["code"] for e in errs] == ["worktree_not_provisioned"], errs
        subprocess.run(["git", "-C", str(repo), "branch", "PROJ-771"], check=True)
        errs = []
        check_collisions("PROJ-771", pod, "init", errs, repo=repo)
        assert [e["code"] for e in errs] == ["branch_collision"], errs

        # ---- check_plan: a staged plan for the approved fixture is clean; the
        # fixture without a plan refuses
        out = tmp / "plans"
        out.mkdir()
        fields = _ticket_fixture_fields("PROJ-771")["fields"]
        text = jira_plan.text_of(fields.get("description") or {})
        (out / "PROJ-771.md").write_text(text, encoding="utf-8")
        errs = []
        r = check_plan("PROJ-771", errs, live=False, out_root=out)
        assert r["verdict"] == "EXISTING_PLAN_CONSUMED_UNCHANGED", r
        assert errs == [], errs
        (out / "PROJ-771.md").write_text(text + "tampered", encoding="utf-8")
        errs = []
        check_plan("PROJ-771", errs, live=False, out_root=out)
        assert [e["code"] for e in errs] == ["plan_readback_failed"], errs
        errs = []
        check_plan("PROJ-773", errs, live=False, out_root=out)
        assert [e["code"] for e in errs] == ["plan_not_published"], errs

        # ---- check_intake: no record refuses; complete records plus a matching
        # live read pass; a changed field refuses
        import jira_intake
        keys = selected_set.keys(path=ROOT / selected_set.FILENAME)
        intake_root = tmp / "intake"
        observed = {}

        def reader(k):
            return observed.get(k)

        for k in keys:
            observed[k] = {"key": k, "fields": {
                "summary": f"synthetic {k}",
                "status": {"name": selected_set.STATUS},
                "description": {"type": "doc", "version": 1, "content": []}}}
        errs = []
        check_intake("PROJ-771", errs, live=True, intake_root=intake_root,
                     reader=reader)
        assert [e["code"] for e in errs] == ["intake_incomplete"], errs
        assert "PROJ-9101" in errs[0]["detail"], errs
        written = jira_intake.intake_all(keys, live=True, intake_root=intake_root,
                                         reader=reader)
        assert written["count"] == len(keys), written
        errs = []
        check_intake(keys[0], errs, live=True, intake_root=intake_root,
                     reader=reader)
        assert errs == [], errs
        observed[keys[0]]["fields"]["summary"] = "changed"
        errs = []
        check_intake(keys[0], errs, live=True, intake_root=intake_root,
                     reader=reader)
        assert [e["code"] for e in errs] == ["intake_full_read_required"], errs
        assert errs[0]["detail"] == "digest_mismatch", errs
        errs = []
        check_intake("PROJ-771", errs, live=False)
        assert errs == [], errs

        # ---- check_receipt: missing and invalid refuse; a VALID verdict is clean
        receipts = tmp / "receipts"
        errs = []
        check_receipt("PROJ-771", errs, receipts_root=receipts)
        assert [e["code"] for e in errs] == ["delivery_receipt_missing"], errs
        receipts.mkdir()
        (receipts / "PROJ-771.json").write_text('{"ticket": "PROJ-771"}',
                                                encoding="utf-8")
        errs = []
        check_receipt("PROJ-771", errs, receipts_root=receipts,
                      validator=lambda r: {"status": "INVALID", "errors": ["x"]})
        assert [e["code"] for e in errs] == ["delivery_receipt_invalid"], errs
        errs = []
        check_receipt("PROJ-771", errs, receipts_root=receipts,
                      validator=lambda r: {"status": "VALID", "errors": []})
        assert errs == [], errs

        # ---- gate: a live stage without --live refuses; a clean offline init
        # is ADMITTED; a failing check refuses the whole gate
        (out / "PROJ-771.md").write_text(text, encoding="utf-8")
        r = gate("PROJ-771", "verify", live=False, out_root=out)
        assert r["status"] == "REFUSED", r
        assert "offline_dispatch_refused" in [e["code"] for e in r["errors"]], r
        r = gate("PROJ-771", "init", live=False, out_root=out)
        assert r["status"] == "ADMITTED", r
        r = gate("PROJ-773", "init", live=False, out_root=out)
        assert r["status"] == "REFUSED", r
        assert [e["code"] for e in r["errors"]] == ["plan_not_published"], r
        print("dispatch_gate selftest: PASS (artifact pin, task declaration, "
              "worktree path safety, branch collisions, published plan and "
              "read-back digest, full-ticket intake record with live change "
              "detection, delivery receipt, and the composing gate: refusal and "
              "clean twin for each; no council or native-review path)")
        return 0
    finally:
        for k, v in saved_env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        globals()["WORKSPACE_ROOTS"] = saved_worktree_roots
        globals()["GIT_REPO"] = saved_repo
        shutil.rmtree(tmp, ignore_errors=True)


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("command", choices=["check", "selftest"], nargs="?")
    ap.add_argument("--selftest", action="store_true",
                    help="alias for the positional selftest command")
    ap.add_argument("--ticket")
    ap.add_argument("--stage", default="dispatch", choices=sorted(ALL_STAGES))
    ap.add_argument("--live", action="store_true")
    ap.add_argument("--task", help="path to the task JSON (optional)")
    ap.add_argument("--pod", help="path to the worktree manifest JSON (optional)")
    ap.add_argument("--state-dir")
    ap.add_argument("--intake-root")
    ap.add_argument("--receipts-root")
    ap.add_argument("--out-root", help="staged plan root for the read-back")
    ap.add_argument("--receipt", action="store_true",
                    help="also validate the delivery receipt")
    a = ap.parse_args(argv)
    if a.command == "selftest" or a.selftest:
        return selftest()
    if a.command != "check" or not a.ticket:
        ap.error("check requires --ticket (or use: selftest / --selftest)")
    task = pod = None
    errors = []
    if a.task:
        task = load(Path(a.task), errors, "task_missing")
    if a.pod:
        pod = load(Path(a.pod), errors, "pod_missing")
    r = gate(a.ticket, a.stage, a.live, task=task, pod=pod,
             state_dir=a.state_dir, intake_root=a.intake_root,
             receipts_root=a.receipts_root, out_root=a.out_root,
             record_receipt=a.receipt)
    r["errors"] = errors + r["errors"]
    if errors:
        r["status"] = "REFUSED"
    print(json.dumps(r, indent=2))
    return 0 if r["status"] == "ADMITTED" else 2


if __name__ == "__main__":
    raise SystemExit(main())
