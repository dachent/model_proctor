"""Validate a DELIVERY receipt against origin/main:AGENTS.md:36 (C4 canonical shape).

arguspilot source: dachent/argus-pilot@591a5e2873262a1f1e14dc4b31e4882d6aea9321
source path: src/receipts/validate_receipt.py
adaptations: packages/arguspilot/README.md (the port record).

A receipt is valid only when its fields are bound to REAL brokered observations
(round-E defects 1-4; round-F re-execute-don't-trust; round-I C0 injection
gate; contracts C0/C2/C3/C4/C6/C11/C12/C13):
  - the FIVE `bb.ps1` reads (`pr-get <id>`, `pipeline-steps <id>`,
    `ci log -Pipeline <id> -Step <uuid>`, the round-F `pr_commits` read and
    the C6 `pipeline_target` read, both via the `bb.ps1 api` escape hatch)
    are performed by live_reads(), which
    records the exact argv, the raw output file and the subprocess exit, and
    NORMALIZES the raw output (a JSON object, a JSON array of steps, or plain
    log text) into the canonical structured JSON form parse_read_file accepts;
  - C2: the receipt's `source_sha`/`destination_main_sha` are OBSERVED, never
    caller-stamped. The `pr_commits` read runs
    `bb.ps1 api -Method GET -Path /repositories/<ws>/<repo>/pullrequests/<id>
    ?fields=id,source.commit.hash,destination.commit.hash,source.branch.name,
    destination.branch.name` and normalizes the PR's observed source/destination
    commit SHAs from that broker output. (The PR commits LIST endpoint
    `/pullrequests/<id>/commits` exposes only source-side commits and cannot
    observe the destination commit, so the read GETs the PR resource with its
    commit fields — the one api shape that observes BOTH commit SHAs.) The
    receipt's SHAs must EQUAL the observed ones; no normalizer stamps a
    caller-supplied SHA into a canonical file;
  - C6: the `pipeline_target` read GETs the pipeline resource itself
    (`bb.ps1 api -Method GET -Path /repositories/<ws>/<repo>/pipelines/<id>
    ?fields=build_number,uuid,target.type,target.ref_type,target.ref.name,
    target.pullrequest.id,target.destination_commit.hash`) and normalizes the
    pipeline's OBSERVED target. The pipeline must be PR-targeted (target type
    `pipeline_pullrequest_target`) with the OBSERVED target pullrequest id
    EQUAL to the receipt's `pr_id` — a branch build on the same source SHA
    refuses, so the receipt's `pipeline_kind: "PR"` claim is corroborated by
    observation, never self-attested;
  - C1: the pipeline_target read ALSO observes the destination commit the
    pipeline actually ran against — Bitbucket's `target.destination_commit.
    hash`, the tip commit of the PR's destination branch at pipeline time —
    and it must EQUAL the receipt's `destination_main_sha` (which C2 already
    binds to the PR's CURRENT observed destination commit). A stale green
    pipeline from an older `main` therefore refuses the moment the observed
    PR destination has advanced: the pipeline's observed destination commit no
    longer equals the receipt's destination_main_sha. It must equal BOTH the
    receipt's `destination_main_sha` AND the pr_commits read's OBSERVED
    destination SHA — when the two broker observations disagree,
    `pipeline_target_destination_sha_vs_pr_commits_mismatch` refuses. A
    PR-targeted observation with no usable destination commit hash cannot
    corroborate the binding and refuses (`pipeline_target_destination_sha_missing`);
    nothing is caller-stamped;
  - round-L: the pipeline_target read ALSO observes the PIPELINE-LEVEL
    state/result (`state.name` / `state.result.name`, both requested in the
    api fields query), and validate() requires the OBSERVED pipeline_state
    == COMPLETED and pipeline_result == SUCCESSFUL — fail-closed when the
    observation is absent or malformed (`pipeline_target_state_not_completed`
    / `pipeline_target_result_not_successful`), and refusing receipts whose
    `terminal_result`/`pipeline_result` disagree with the observation
    (`terminal_result_vs_pipeline_target_mismatch` /
    `pipeline_result_vs_pipeline_target_mismatch`). Green step rows alone
    are therefore never enough: an IN_PROGRESS/FAILED pipeline resource
    refuses even when every step row is COMPLETED/SUCCESSFUL. The `--live`
    CLI assembles the receipt's `terminal_result`/`pipeline_result` from
    the OBSERVED values (or refuses) instead of stamping literals;
  - every read entry carries {path, raw_path, sha256, exit, command,
    broker:"bb.ps1"} and the canonical file must be re-derivable from the raw
    file plus the receipt's own bindings, so hand-authored files labelled
    pr_status/pipeline_steps/ci_log/pr_commits with a caller-supplied exit:0
    refuse, as does a raw bb.ps1 output (e.g. its JSON array) passed
    unnormalized;
  - every canonical read file carries a `ticket` field equal to the receipt's
    ticket, pr_status.state == "OPEN" (DECLINED/MERGED refuse; round-Q:
    validate(..., allow_merged=True) — a predecessor's already-delivered
    receipt, whose PR the owner has MERGED, which is exactly when its
    delivered head becomes an ancestor of the integration parent — admits
    MERGED alongside OPEN; every other check, including the final
    integration PR's OPEN requirement, is unchanged),
    pr_status.source_branch == the receipt's branch, the receipt's `branch`
    must START WITH the receipt ticket key (C2: `PROJ-<n>` or
    `PROJ-<n>-...`), and destination_branch == "main" or a declared
    stack.json cluster parent — evidence is not reusable across tickets or
    branches;
  - C3 stack: for a stacked receipt the ticket must be listed in the cluster's
    `tickets`, and the final integration PR is evidence too — a recorded
    `final_pr` brokered read (`pr-get <final_integration_pr_id>`) whose
    OBSERVED state is OPEN, destination branch is `main` and source branch is
    the cluster's `parent_branch`; live mode RE-READS it through the broker
    and re-requires those conditions on the fresh observation;
  - PR<->pipeline linkage is proven across reads (pr_id, pipeline_id,
    step_uuid, reset_sha, destination main SHA), the build log contains
    `git reset --hard <source_sha>`, and destination_main_sha != source_sha;
  - validate(..., mode="live") re-executes ALL FIVE reads — including
    pr_commits and pipeline_target, and, for stacked receipts, the
    integration PR — and requires the
    normalized fields to equal the recorded ones. An offline VALID is a WIRING
    CHECK ONLY — settle/DONE requires evidence["evidence_mode"] == "live".
  - C0 (round-I): an injected `broker=` callable is permitted ONLY under
    ARGUS_SELFTEST=1. In production validate() and live_reads() refuse an
    injected callable with `injected_callback_not_permitted_in_production`
    BEFORE any read or re-execution runs, the real bb.ps1 subprocess is the
    only broker, and a live-mode result is never labelled live-brokered when
    only a local callback ran (the refusal note says so explicitly);
Out-dirs are confined to the scaffold root or an OS temp dir (C13); synced and
production locations refuse. `--live` performs the brokered reads itself
(read-only), assembles the receipt from the OBSERVED SHAs (optional
--source-sha/--destination-main-sha are claims that must match the observed
values or the receipt refuses) and exits 0 only if the assembled receipt is
VALID.

PERSISTENCE (WAVE 17): `--live --receipt-out PATH` writes the ASSEMBLED receipt
to PATH — and ONLY after validate() returns VALID. An INVALID receipt is never
persisted (not even its parent directory is created), and the write is atomic
(the JSON is serialized in memory, written to a sibling temp file, fsynced and
os.replace'd onto PATH), so PATH never holds partial bytes. When --receipt-out
is omitted the target defaults to <scaffold_root>/receipts/<ticket>.json — the
exact path scripts/derive_predecessor_shas.py reads for a predecessor's
delivery receipt. The target is confined by the same junction-aware C13
allowlist as out-dirs (the scaffold root or an OS temp dir; synced, production
and central-git locations refuse) and additionally refuses path traversal
components and any ticket component that is not the receipt's own
`PROJ-<n>` key. Every refusal is a controlled `receipt_out_refused:<reason>`
(exit 2, nothing written). The printed JSON carries `receipt_out` and
`receipt_written`.
"""
import argparse
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

REPO = Path("C:/Users/example-user/example-org/example-documents/workflows/example-repo")
BB = Path("C:/Dev/bin/bb.ps1")
ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
import selftest_gate
BASE_ARGV = ["pwsh", "-NoProfile", "-NonInteractive", "-File", str(BB)]
SHA40 = re.compile(r"^[0-9a-f]{40}$")
TICKET = re.compile(r"^PROJ-\d+$")
# A path COMPONENT that IS a ticket key (any project prefix). Used by the
# --receipt-out confinement: a component that reads as a ticket must be the
# receipt's own PROJ-<n> key, so ticket A's receipt can never be persisted
# onto ticket B's receipt path (which derive_predecessor_shas.py would consume).
TICKET_COMPONENT = re.compile(r"^[A-Za-z][A-Za-z0-9_]*-[0-9]+$")
FAIL = re.compile(r"\b(FAILED|FAILURE|ERROR|STOPPED|IN_PROGRESS|PENDING|RUNNING)\b", re.I)
PROGRESS = re.compile(r"\b\d{1,3}%|\bin progress\b", re.I)
INIT_EPOCH = re.compile(r"^[0-9a-f]{32}$")
HEX64 = re.compile(r"^[0-9a-f]{64}$")
TEST_REL = re.compile(r"^tests/test_[A-Za-z0-9_]+\.py$")


def _validate_rebaseline_section(data, errors):
    reb = data.get("rebaseline")
    if not isinstance(reb, dict) or reb.get("schema_version") != 8:
        errors.append("bad_rebaseline_schema")
        return
    required = ("init_epoch", "proposal_sha256", "declaration_sha256",
                "declaring_head_sha", "verified_head_sha", "plan_locator",
                "plan_digest", "summary", "files")
    for field in required:
        if reb.get(field) in (None, "", {}, []):
            errors.append(f"rebaseline_missing_field:{field}")
    if reb.get("init_epoch") != data.get("init_epoch"):
        errors.append("rebaseline_init_epoch_mismatch")
    for field in ("proposal_sha256", "declaration_sha256", "plan_digest"):
        if not HEX64.fullmatch(str(reb.get(field) or "")):
            errors.append(f"bad_rebaseline_hash:{field}")
    for field in ("declaring_head_sha", "verified_head_sha"):
        if not SHA40.fullmatch(str(reb.get(field) or "")):
            errors.append(f"bad_rebaseline_sha:{field}")
    if reb.get("verified_head_sha") != data.get("source_sha"):
        errors.append("rebaseline_verified_head_mismatch")
    for field in ("summary",):
        value = reb.get(field)
        if not isinstance(value, str) or FAIL.search(value) or PROGRESS.search(value):
            errors.append(f"rebaseline_prose_blocked:{field}")
    files = reb.get("files")
    if not isinstance(files, list) or not files:
        errors.append("rebaseline_files_invalid")
        return
    seen = set()
    for entry in files:
        if not isinstance(entry, dict):
            errors.append("rebaseline_file_entry_invalid")
            continue
        path = entry.get("path")
        if not isinstance(path, str) or not TEST_REL.fullmatch(path) or path in seen:
            errors.append("rebaseline_file_path_invalid")
            continue
        seen.add(path)
        for field in ("sealed_sha256", "proposed_sha256"):
            if not HEX64.fullmatch(str(entry.get(field) or "")):
                errors.append(f"rebaseline_bad_hash:{path}:{field}")
        if entry.get("sealed_sha256") == entry.get("proposed_sha256"):
            errors.append(f"rebaseline_noop:{path}")
        for field in ("plan_ref", "reason"):
            value = entry.get(field)
            if not isinstance(value, str) or not value or FAIL.search(value) or PROGRESS.search(value):
                errors.append(f"rebaseline_prose_blocked:{path}:{field}")


def _embed_rebaseline_section(path, verified_head_sha):
    try:
        proposal = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise ValueError("rebaseline_proposal_unreadable") from exc
    if not isinstance(proposal, dict) or proposal.get("schema_version") != 8:
        raise ValueError("rebaseline_proposal_schema_invalid")
    body = {k: v for k, v in proposal.items() if k != "proposal_sha256"}
    computed = hashlib.sha256(json.dumps(body, sort_keys=True).encode("utf-8")).hexdigest()
    if computed != proposal.get("proposal_sha256"):
        raise ValueError("rebaseline_proposal_hash_mismatch")
    files = [{"path": rel, "sealed_sha256": meta["sealed_sha256"],
              "proposed_sha256": meta["proposed_sha256"], "plan_ref": meta["plan_ref"],
              "reason": meta["reason"]}
             for rel, meta in sorted((proposal.get("files") or {}).items())]
    return {"schema_version": 8, "init_epoch": proposal.get("init_epoch"),
            "proposal_sha256": proposal.get("proposal_sha256"),
            "declaration_sha256": proposal.get("declaration_sha256"),
            "declaring_head_sha": proposal.get("declaring_head_sha"),
            "verified_head_sha": verified_head_sha,
            "plan_locator": proposal.get("plan_locator"),
            "plan_digest": proposal.get("plan_digest"),
            "summary": proposal.get("summary"), "files": files}

# C0 (round-I): injected broker callables are selftest-only. Production
# always runs the real bb.ps1 subprocess and refuses an injected callable.
SELFTEST_ENV = "ARGUS_SELFTEST"

# The five REQUIRED brokered reads (C2 adds pr_commits as the fourth; C6 adds
# pipeline_target as the fifth) plus the OPTIONAL stacked-receipt read of the
# final integration PR (C3).
READ_KINDS = ("pr_status", "pipeline_steps", "ci_log", "pr_commits",
              "pipeline_target")
OPTIONAL_READ_KINDS = ("final_pr",)
LINE_KEY = re.compile(r"^([A-Za-z_][A-Za-z0-9_]*)[ \t]*:[ \t]*(.*)$")
RESET_LINE = re.compile(r"git\s+reset\s+--hard\s+([0-9a-f]{40})", re.I)

# bb.ps1 defaults (workspace example-org, repo example-repo); the api
# escape hatch needs the full path (see `bb api -Method GET -Path ...`).
WORKSPACE = "example-org"
REPO_SLUG = "example-repo"
PR_COMMITS_FIELDS = ("id,source.commit.hash,destination.commit.hash,"
                     "source.branch.name,destination.branch.name")
# C6/C1/round-L: the pipeline resource's target fields — whether the pipeline
# targets a PULL REQUEST (and which one) or a branch/commit/other selector,
# the destination commit the pipeline actually ran against, and (round-L)
# the PIPELINE-LEVEL state/result. Bitbucket pipeline
# targets are polymorphic: a PR pipeline carries type
# "pipeline_pullrequest_target" with a "pullrequest.id" and a
# "destination_commit.hash" (the tip commit of the PR's destination branch at
# pipeline time — C1); a branch build carries "pipeline_ref_target" with
# "ref_type"/"ref.name" and no pullrequest/destination_commit. The pipeline
# resource's top-level "state" object carries {"name": <state>, "result":
# {"name": <result>}} — the pipeline-level COMPLETED/SUCCESSFUL the receipt
# must have OBSERVED (round-L), distinct from the per-step rows.
PIPELINE_TARGET_FIELDS = ("build_number,uuid,state.name,state.result.name,"
                          "target.type,target.ref_type,target.ref.name,"
                          "target.pullrequest.id,target.commit.hash,"
                          "target.destination_commit.hash")

# Required parsed fields per read kind (C4 linkage keys); `ticket` is enforced
# separately (C12) so its absence/mismatch gets its own error code. No SHA is
# stamped by a caller: the only SHA fields are OBSERVED ones — ci_log.reset_sha
# (parsed from the build log) and pr_commits.source_sha /
# pr_commits.destination_main_sha (parsed from the PR resource's commit
# fields). pr_status/pipeline_steps carry no SHA fields at all; C6/C1
# pipeline_target carries no caller-stamped SHA either — its
# target_type/target_pr_id/ref fields and its target_destination_sha
# (Bitbucket's target.destination_commit.hash, C1) are OBSERVED from the
# pipeline resource's target object.
READ_FIELDS = {
    "pr_status": ("kind", "pr_id", "state", "source_branch",
                  "destination_branch", "ticket"),
    "pipeline_steps": ("kind", "pipeline_id", "pr_id", "state", "result",
                       "steps", "ticket"),
    "ci_log": ("kind", "pipeline_id", "step_uuid", "reset_sha", "log", "ticket"),
    "pr_commits": ("kind", "pr_id", "source_branch", "destination_branch",
                   "source_sha", "destination_main_sha", "ticket"),
    "pipeline_target": ("kind", "pipeline_id", "build_number", "uuid",
                        "target_type", "target_ref_type", "target_ref_name",
                        "target_pr_id", "target_commit_sha",
                        "target_destination_sha",
                        "pipeline_state", "pipeline_result", "ticket"),
    "final_pr": ("kind", "pr_id", "state", "source_branch",
                 "destination_branch", "ticket"),
}

# C13: out-dirs never touch synced/production locations (checked
# case-insensitively, both slash styles).
_FORBIDDEN_OUT = ("onedrive", "sharepoint", "example-finance-share", "example-live-output",
                  "example-backups", "c:/dev/worktrees", "c:/dev/gitdirs",
                  str(REPO).lower().replace("\\", "/"))


def sha(p):
    return hashlib.sha256(Path(p).read_bytes()).hexdigest()


def _pr_commits_path(pr_id):
    """The bb.ps1 `api` -Path value for the pr_commits read: the PR resource
    with its commit-hash fields (C2)."""
    return (f"/repositories/{WORKSPACE}/{REPO_SLUG}/pullrequests/{pr_id}"
            f"?fields={PR_COMMITS_FIELDS}")


def _pipeline_target_path(pipeline_id):
    """The bb.ps1 `api` -Path value for the C6 pipeline_target read: the
    pipeline resource with its target fields. The identifier is the same one
    `pipeline-steps <build_number|uuid>` accepts."""
    return (f"/repositories/{WORKSPACE}/{REPO_SLUG}/pipelines/{pipeline_id}"
            f"?fields={PIPELINE_TARGET_FIELDS}")


def parse_read_file(path):
    """Structurally parse a brokered-read evidence file.

    Returns (fields_dict, raw_text); fields is None when the file is neither a
    JSON object nor line-anchored `KEY: value` form (e.g. a raw bb.ps1 JSON
    array passed unnormalized). A `log:` key with an empty value collects
    following non-`KEY:` lines as its multi-line value.
    """
    text = Path(path).read_text(encoding="utf-8", errors="ignore")
    try:
        obj = json.loads(text)
    except (json.JSONDecodeError, ValueError):
        obj = None
    if isinstance(obj, dict):
        return {str(k).lower(): v for k, v in obj.items()}, text
    fields, current = {}, None
    for line in text.splitlines():
        m = LINE_KEY.match(line)
        if m:
            key = m.group(1).lower()
            fields[key] = m.group(2).strip()
            current = key if not fields[key] else None
        elif current is not None and line.strip():
            fields[current] = (fields[current] + "\n" + line.strip()) if fields[current] else line.strip()
    if not fields:
        return None, text
    return fields, text


def _eq(a, b):
    return str(a).strip() == str(b).strip()


def _sha_eq(a, b):
    return (isinstance(a, str) and isinstance(b, str)
            and a.strip().lower() == b.strip().lower())


def _sha_obs_eq(observed, full):
    """A brokered SHA observation vs the receipt's full 40-hex SHA.

    Bitbucket's PR and pipeline resources expose some commit hashes only in
    the SHORT 12-hex form (PR source/destination commit.hash, pipeline
    target.destination_commit.hash), while target.commit.hash and the build
    log's `git reset --hard` carry the FULL 40-hex source. An observation
    therefore corroborates the receipt when it is the exact SHA or its
    12-hex prefix. The EXACT bindings that matter are enforced elsewhere
    and unchanged: the source is bound exactly by the build-log reset SHA
    and (C6) the pipeline's observed target.commit.hash; this prefix form
    is used only where the API offers nothing longer."""
    if not (isinstance(observed, str) and isinstance(full, str)):
        return False
    o, f = observed.strip().lower(), full.strip().lower()
    return o == f or (len(o) == 12 and f.startswith(o))


def _sha_obs_ok(v):
    """A usable brokered SHA observation: the exact 40-hex or the API's
    short 12-hex form. Anything else cannot corroborate a binding."""
    return isinstance(v, str) and (SHA40.match(v.strip().lower())
                                   or re.match(r"^[0-9a-f]{12}$", v.strip().lower()))


def _uuid_norm(v):
    return str(v).strip().strip("{}") if v is not None else None


def _uuid_eq(a, b):
    if a is None or b is None:
        return False
    return _uuid_norm(a) == _uuid_norm(b)


def _step_uuids(steps):
    """Accept steps as a list of {uuid,state,result} objects, or (line-anchored
    form) a string of whitespace/comma/semicolon-separated uuids. Bitbucket
    uuids may be {}-braced; braces are ignored for comparison."""
    if isinstance(steps, list) and steps:
        uuids = []
        for s in steps:
            if not isinstance(s, dict) or not all(k in s for k in ("uuid", "state", "result")):
                return None
            uuids.append(_uuid_norm(s.get("uuid")))
        return uuids
    if isinstance(steps, str) and steps.strip():
        return [_uuid_norm(t) for t in re.split(r"[\s,;]+", steps.strip()) if t]
    return None


def _log_brace_insensitive(d):
    """PROJ-499 (2026-11-14): normalize a parsed read whose ``log`` text
    embeds tool-version representation drift, none of which is a fabrication
    signal:

    - ``{<uuid>}`` -> ``<uuid>``: bb.ps1's echo of the step uuid changed
      between recording and re-read (unbraced -> braced);
    - unicode dashes -> ASCII ``-``: the pre-push hook's WARN line carries an
      em-dash that older bb.ps1 output rendered as a hyphen while the current
      capture decodes the CP1252 byte faithfully (measured: 498's ci_log,
      position 2147).

    Only these representations are normalized; every other byte of the log
    still compares exactly."""
    if not isinstance(d, dict) or "log" not in d:
        return d
    t = re.sub(r"\{([0-9a-fA-F-]{36})\}", r"\1", str(d.get("log") or ""))
    for dash in ("\u2014", "\u2013", "\u2212"):
        t = t.replace(dash, "-")
    return {**d, "log": t}


def _fields_equal(a, b):
    """Compare two parsed canonical field dicts field-by-field: scalars as
    strings, steps via their uuid lists, log via stripped text."""
    for k in set(a) | set(b):
        va, vb = a.get(k), b.get(k)
        if k == "steps":
            ua, ub = _step_uuids(va), _step_uuids(vb)
            if ua is None or ub is None or ua != ub:
                return False
        elif k == "log":
            if str(va or "").strip() != str(vb or "").strip():
                return False
        elif k in ("step_uuid", "uuid"):
            if not _uuid_eq(va, vb):
                return False
        elif not _eq(va, vb):
            return False
    return True


# ---------------------------------------------------------------------------
# C11 normalization: real bb.ps1 outputs -> canonical structured JSON.
# pr-get emits a JSON object; pipeline-steps a JSON array of step objects
# (PowerShell may unroll a single-step array to a bare object); ci log is
# plain text; the pr_commits read emits the PR resource JSON with its commit
# fields. The normalizers record ONLY what the raw output observes (state,
# branches, step uuids, the parsed reset SHA, the PR's commit SHAs) plus the
# caller's ticket/id bindings, which validate() cross-checks against the
# other reads. C2: NO normalizer stamps a caller-supplied SHA — the only SHA
# fields in canonical files are parsed out of broker output.
# ---------------------------------------------------------------------------

def _normalize_pr_get(raw_text, ticket, kind="pr_status"):
    try:
        obj = json.loads(raw_text)
    except (json.JSONDecodeError, ValueError):
        return None
    if not isinstance(obj, dict):
        return None

    def _branch(v):
        try:
            return ((v or {}).get("branch") or {}).get("name")
        except AttributeError:
            return None

    return {"kind": kind, "ticket": ticket, "pr_id": obj.get("id"),
            "state": obj.get("state"),
            "source_branch": _branch(obj.get("source")),
            "destination_branch": _branch(obj.get("destination"))}


def _normalize_pipeline_steps(raw_text, ticket, pipeline_id, pr_id):
    try:
        arr = json.loads(raw_text)
    except (json.JSONDecodeError, ValueError):
        return None
    if isinstance(arr, dict):
        arr = [arr]
    if not isinstance(arr, list) or not arr:
        return None
    steps = []
    for s in arr:
        if not isinstance(s, dict):
            return None
        st = s.get("state")
        state = st.get("name") if isinstance(st, dict) else None
        res = st.get("result") if isinstance(st, dict) else None
        result = res.get("name") if isinstance(res, dict) else None
        steps.append({"uuid": str(s.get("uuid")) if s.get("uuid") is not None else "",
                      "state": state, "result": result})

    def _agg(key, happy):
        vals = [s[key] for s in steps]
        if vals and all(v == happy for v in vals):
            return happy
        for v in vals:
            if v != happy:
                return v if isinstance(v, str) else "UNKNOWN"
        return "UNKNOWN"

    return {"kind": "pipeline_steps", "ticket": ticket, "pipeline_id": pipeline_id,
            "pr_id": pr_id, "state": _agg("state", "COMPLETED"),
            "result": _agg("result", "SUCCESSFUL"), "steps": steps}


def _normalize_ci_log(raw_text, ticket, pipeline_id, step_uuid):
    m = RESET_LINE.search(raw_text)
    return {"kind": "ci_log", "ticket": ticket, "pipeline_id": pipeline_id,
            "step_uuid": step_uuid,
            "reset_sha": m.group(1).lower() if m else None, "log": raw_text}


def _normalize_pr_commits(raw_text, ticket):
    """C2: the OBSERVED source/destination commit SHAs from the PR resource's
    commit fields (bb.ps1 api output). Takes NO sha arguments — nothing here
    is caller-stamped. A response without two 40-hex commit hashes is not a
    real pr_commits observation and fails normalization."""
    try:
        obj = json.loads(raw_text)
    except (json.JSONDecodeError, ValueError):
        return None
    if not isinstance(obj, dict):
        return None

    def _branch(v):
        try:
            return ((v or {}).get("branch") or {}).get("name")
        except AttributeError:
            return None

    def _commit(v):
        try:
            return ((v or {}).get("commit") or {}).get("hash")
        except AttributeError:
            return None

    out = {"kind": "pr_commits", "ticket": ticket, "pr_id": obj.get("id"),
           "source_branch": _branch(obj.get("source")),
           "destination_branch": _branch(obj.get("destination")),
           "source_sha": _commit(obj.get("source")),
           "destination_main_sha": _commit(obj.get("destination"))}
    # Bitbucket's PR resource exposes both commit hashes in the SHORT
    # 12-hex form (the full 40-hex source is observed exactly by the
    # pipeline_target read's target.commit.hash and the build log's reset
    # SHA). Accept the observed short form here -- it corroborates by
    # prefix in validate(); an exact full-hash observation still passes.
    for k in ("source_sha", "destination_main_sha"):
        v = out[k]
        if isinstance(v, str) and (SHA40.match(v.strip().lower())
                                   or re.match(r"^[0-9a-f]{12}$",
                                               v.strip().lower())):
            out[k] = v.strip().lower()
        else:
            out[k] = None
    if out["source_sha"] is None or out["destination_main_sha"] is None:
        return None
    return out


def _normalize_pipeline_target(raw_text, ticket, pipeline_id):
    """C6/C1/round-L: the OBSERVED pipeline target AND pipeline-level state
    from the pipeline resource (bb.ps1 api output): whether the pipeline
    targets a PULL REQUEST (and which one) or a branch/commit/other
    selector, the destination commit the pipeline actually ran against
    (Bitbucket's `target.destination_commit.hash`, the tip commit of the
    PR's destination branch at pipeline time; the equivalent of the
    contract's `target.destination.commit.hash`), and — round-L — the
    pipeline-level `state.name` / `state.result.name`. NO target or state
    argument exists — nothing here is caller-stamped; the observed
    target_type/target_pr_id/ref/destination/state fields come from the
    broker output alone (the caller's ticket/pipeline_id bindings are
    cross-checked by validate() against the other reads). A response
    without an identifier (build_number/uuid) and a target.type is not a
    real pipeline observation and fails normalization. A branch-targeted
    pipeline normalizes FINE — the refusal is validate()'s, so the refusal
    is on the observed evidence, not on a missing read; the same holds for
    a PR target whose destination commit hash is absent or not a 40-hex
    SHA (C1: observed as None, refused by validate() as
    pipeline_target_destination_sha_missing) and for an absent or
    malformed state object (round-L: pipeline_state/pipeline_result
    observed as None, refused fail-closed by validate() as
    pipeline_target_state_not_completed /
    pipeline_target_result_not_successful — the normalization succeeds so
    the refusal is on the
    observed evidence, never on a missing read)."""
    try:
        obj = json.loads(raw_text)
    except (json.JSONDecodeError, ValueError):
        return None
    if not isinstance(obj, dict):
        return None
    target = obj.get("target")
    if not isinstance(target, dict):
        return None

    def _pr_id(t):
        pr = t.get("pullrequest")
        return pr.get("id") if isinstance(pr, dict) else None

    def _ref_name(t):
        ref = t.get("ref")
        return ref.get("name") if isinstance(ref, dict) else None

    def _dst_sha(t):
        dc = t.get("destination_commit")
        h = dc.get("hash") if isinstance(dc, dict) else None
        # Bitbucket exposes the pipeline's destination commit ONLY in the
        # short 12-hex form; accept it (validate() corroborates by prefix)
        # alongside the full 40-hex form.
        if isinstance(h, str) and (SHA40.match(h.strip().lower())
                                   or re.match(r"^[0-9a-f]{12}$",
                                               h.strip().lower())):
            return h.strip().lower()
        return None

    def _commit_sha(t):
        # The pipeline's target.commit.hash IS the full 40-hex source SHA --
        # the exact source binding observed on the pipeline resource (C6).
        c = t.get("commit")
        h = c.get("hash") if isinstance(c, dict) else None
        if isinstance(h, str) and SHA40.match(h.strip().lower()):
            return h.strip().lower()
        return None

    def _state_name(o):
        st = o.get("state")
        name = st.get("name") if isinstance(st, dict) else None
        return name if isinstance(name, str) else None

    def _state_result(o):
        st = o.get("state")
        res = st.get("result") if isinstance(st, dict) else None
        name = res.get("name") if isinstance(res, dict) else None
        return name if isinstance(name, str) else None

    out = {"kind": "pipeline_target", "ticket": ticket,
           "pipeline_id": pipeline_id,
           "build_number": obj.get("build_number"),
           "uuid": str(obj.get("uuid")) if obj.get("uuid") is not None else None,
           "target_type": target.get("type"),
           "target_ref_type": target.get("ref_type"),
           "target_ref_name": _ref_name(target),
           "target_pr_id": _pr_id(target),
           "target_commit_sha": _commit_sha(target),
           "target_destination_sha": _dst_sha(target),
           "pipeline_state": _state_name(obj),
           "pipeline_result": _state_result(obj)}
    if out["build_number"] is None and out["uuid"] is None:
        return None
    if out["target_type"] is None:
        return None
    return out


def _derive_from_raw(raw_path, kind, data):
    """Re-derive the canonical fields for `kind` from the raw broker output at
    raw_path plus the receipt's own bindings. Returns None when the raw file is
    not the expected real bb.ps1 shape for that kind."""
    text = Path(raw_path).read_text(encoding="utf-8", errors="ignore")
    if kind == "pr_status":
        return _normalize_pr_get(text, data.get("ticket"))
    if kind == "final_pr":
        return _normalize_pr_get(text, data.get("ticket"), kind="final_pr")
    if kind == "pipeline_steps":
        return _normalize_pipeline_steps(text, data.get("ticket"),
                                         data.get("pipeline_id"), data.get("pr_id"))
    if kind == "ci_log":
        return _normalize_ci_log(text, data.get("ticket"), data.get("pipeline_id"),
                                 data.get("step_uuid"))
    if kind == "pr_commits":
        return _normalize_pr_commits(text, data.get("ticket"))
    if kind == "pipeline_target":
        return _normalize_pipeline_target(text, data.get("ticket"),
                                          data.get("pipeline_id"))
    return None


def _selftest_mode():
    """C0: injected callables are permitted only in component selftests."""
    return selftest_gate.active()


def _decode_broker_output(raw):
    """PROJ-499 (2026-11-14): bb.ps1's console output can carry CP1252
    bytes (e.g. 0x97 for an em-dash) on some runs while other runs emit the
    same text as UTF-8; decode tolerantly so a representation change never
    crashes the read (a strict UTF-8 decode raised inside the capture's reader
    thread) or mangles the text the comparison sees. Accepts str (a stubbed
    subprocess.run in the selftest) and bytes (the real capture)."""
    if raw is None:
        return ""
    if isinstance(raw, str):
        return raw
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        return raw.decode("cp1252", errors="replace")


def _real_broker(argv):
    """The default broker: run bb.ps1 exactly as recorded. Returns
    (exit_code, output_text); timeouts/launch failures are nonzero exits.
    Output is captured as BYTES and decoded tolerantly (_decode_broker_output)
    so a CP1252 byte in bb.ps1's console text cannot crash the read."""
    try:
        p = subprocess.run(list(argv), cwd=REPO, capture_output=True, timeout=120)
        body = _decode_broker_output(p.stdout)
        if p.stderr:
            body += "\nSTDERR:\n" + _decode_broker_output(p.stderr)
        return p.returncode, body
    except subprocess.TimeoutExpired as e:
        return 124, f"TIMEOUT: {e}"
    except OSError as e:
        return 127, f"EXEC_FAILED: {e}"


def _path_forbidden(p):
    n = str(p).lower()
    variants = {n, n.replace("\\", "/"), n.replace("/", "\\")}
    for tok in _FORBIDDEN_OUT:
        if any(tok in v for v in variants):
            return tok
    return None


def _check_out_dir(out_dir):
    """C13: evidence out-dirs live under the scaffold root or an OS temp dir,
    never in synced/production locations."""
    bad = _path_forbidden(out_dir)
    if bad:
        raise ValueError(f"out_dir_forbidden:{bad}")
    r = Path(out_dir).resolve()
    for base in (ROOT.resolve(), Path(tempfile.gettempdir()).resolve()):
        try:
            r.relative_to(base)
            return
        except ValueError:
            continue
    raise ValueError("out_dir_outside_scaffold_root")


def _default_receipt_out(ticket):
    """The default --receipt-out target: <scaffold_root>/receipts/<ticket>.json
    — the exact path scripts/derive_predecessor_shas.py reads for a
    predecessor's delivery receipt. ROOT is read at CALL time so a selftest can
    point the scaffold root at a temp copy."""
    return ROOT / "receipts" / f"{ticket}.json"


def _check_receipt_out(path, ticket):
    """Confine a --receipt-out target and return it as a Path.

    Refusals are controlled `receipt_out_refused:<reason>` ValueErrors (the CLI
    maps them to structured JSON + exit 2, writing nothing):
      - `path_traversal`: any `..` component, before resolution, so a traversal
        is refused outright instead of being silently resolved away;
      - `ticket_invalid`: the receipt's own ticket is not `PROJ-<n>`, so no
        lawful receipt file name exists;
      - `filename_not_ticket`: the target file name is not `<PROJ-<n>>.json`;
      - `ticket_component_mismatch:<part>`: the file name or any directory
        component IS a ticket key but not this receipt's own key (ticket A's
        evidence can never be persisted onto ticket B's receipt path);
      - `ticket_component_invalid:<part>`: a directory component reads as a
        ticket key but not in the `PROJ-<n>` form;
      - `out_dir_forbidden:<token>` / `out_dir_outside_scaffold_root`: the
        existing junction-aware C13 allowlist — the target's directory must
        resolve under the scaffold root or an OS temp dir (the same allowlist
        live_reads uses; resolve() follows junctions and symlinks, so a junction
        planted inside an allowed root cannot smuggle the write outside)."""
    raw = str(path)
    if not (isinstance(ticket, str) and TICKET.match(ticket)):
        raise ValueError("receipt_out_refused:ticket_invalid")
    parts = Path(raw).parts
    if ".." in parts:
        raise ValueError("receipt_out_refused:path_traversal")
    name = Path(raw).name
    stem = Path(raw).stem
    if not TICKET.match(stem):
        raise ValueError("receipt_out_refused:filename_not_ticket")
    if stem != ticket:
        raise ValueError(f"receipt_out_refused:ticket_component_mismatch:{stem}")
    for part in parts[:-1]:
        if not TICKET_COMPONENT.match(part):
            continue
        if not TICKET.match(part):
            raise ValueError(f"receipt_out_refused:ticket_component_invalid:{part}")
        if part != ticket:
            raise ValueError(f"receipt_out_refused:ticket_component_mismatch:{part}")
    try:
        _check_out_dir(Path(raw).parent)
    except ValueError as e:
        raise ValueError(f"receipt_out_refused:{e}") from e
    return Path(raw)


def _write_receipt_atomic(receipt, path):
    """Persist an ALREADY-VALID receipt atomically and return the Path.

    The JSON is serialized in memory FIRST (a serialization failure writes
    nothing), then written to a sibling temp file, flushed and fsynced, and
    os.replace'd onto the target — so the target never holds partial bytes and
    a failed write leaves the previous target untouched. The caller is
    responsible for having validated the receipt and for the allowlist check
    (_check_receipt_out); this function only performs the durable write, and
    raises OSError upward (the CLI maps it to a controlled refusal)."""
    body = (json.dumps(receipt, indent=2) + "\n").encode("utf-8")
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=target.name + ".", suffix=".tmp",
                                    dir=str(target.parent))
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(body)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_name, target)
    except BaseException:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise
    return target


def _load_clusters(stack_path=None):
    """C3/C4 stack.json: {clusters: {name: {parent_branch, tickets,
    final_integration_pr_destination}}}. Returns parent_branch -> cluster dict
    {"name", "parent_branch", "tickets"}. A missing or malformed stack.json
    yields no clusters (main-only)."""
    p = Path(stack_path) if stack_path else ROOT / "stack.json"
    try:
        obj = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    clusters = obj.get("clusters") if isinstance(obj, dict) else None
    if not isinstance(clusters, dict):
        return {}
    out = {}
    for name, c in clusters.items():
        if isinstance(c, dict) and isinstance(c.get("parent_branch"), str) \
                and c["parent_branch"]:
            out[c["parent_branch"]] = {
                "name": str(name),
                "parent_branch": c["parent_branch"],
                "tickets": [str(t) for t in (c.get("tickets") or [])],
            }
    return out


def _required_command_tokens(kind, data):
    if kind == "pr_status":
        return ("bb.ps1", "pr-get", str(data.get("pr_id")))
    if kind == "final_pr":
        return ("bb.ps1", "pr-get", str(data.get("final_integration_pr_id")))
    if kind == "pipeline_steps":
        return ("bb.ps1", "pipeline-steps", str(data.get("pipeline_id")))
    if kind == "pr_commits":
        return ("bb.ps1", "api", "-Method", "GET", "-Path")
    if kind == "pipeline_target":
        return ("bb.ps1", "api", "-Method", "GET", "-Path")
    return ("bb.ps1", "ci", "log", "-Pipeline", str(data.get("pipeline_id")),
            "-Step", str(data.get("step_uuid")))


def _cmd_ok(command, want):
    c = str(command or "")
    tokens = [_uuid_norm(t) for t in c.split()]
    for t in want:
        if t == "bb.ps1":
            if "bb.ps1" not in c.lower():
                return False
        elif _uuid_norm(t) not in tokens:
            return False
    return True


def _pr_commits_cmd_ok(command, data):
    """The pr_commits command must hit the PR resource for THIS pr_id via the
    bb.ps1 api escape hatch (the -Path token starts with the canonical
    pullrequests/<pr_id> path; the fields query follows it)."""
    want = f"/repositories/{WORKSPACE}/{REPO_SLUG}/pullrequests/{data.get('pr_id')}"
    return any(t.startswith(want) for t in str(command or "").split())


def _pipeline_target_cmd_ok(command, data):
    """The C6 pipeline_target command must hit the pipeline resource for THIS
    pipeline_id via the bb.ps1 api escape hatch (the -Path token starts with
    the canonical pipelines/<pipeline_id> path)."""
    want = (f"/repositories/{WORKSPACE}/{REPO_SLUG}/pipelines/"
            f"{data.get('pipeline_id')}")
    return any(t.startswith(want) for t in str(command or "").split())


def validate(data, expected_ticket=None, expected_branch=None, mode="offline",
             broker=None, stack_path=None, allow_merged=False, expected_init_epoch=None,
             expected_rebaseline=None):
    """Validate a delivery receipt. mode="offline" (default) checks the wiring:
    recorded reads, hashes, re-derivation from raw, linkage, C12 bindings.
    mode="live" ADDITIONALLY re-executes all five brokered reads plus (for
    stacked receipts) the final integration PR (via `broker`, default the real
    bb.ps1; an injected `broker` callable is permitted ONLY under
    ARGUS_SELFTEST=1 — C0 — and in production refuses with
    `injected_callback_not_permitted_in_production` before anything runs) and
    requires the normalized fields to equal the recorded ones, and
    re-requires the C3 integration-PR conditions on the FRESH observation. An
    offline VALID is a wiring check only; settle/DONE requires
    evidence["evidence_mode"] == "live".
    allow_merged=True (round-Q) admits pr_status.state MERGED alongside OPEN —
    for a predecessor's already-delivered receipt, whose PR the owner has
    MERGED (the stacked-successor ancestry check is satisfiable only after
    that merge). Every other check is unchanged: DECLINED still refuses, and
    the final integration PR must still be OPEN."""
    if mode not in ("offline", "live"):
        raise ValueError("mode must be 'offline' or 'live'")
    if broker is not None and not _selftest_mode():
        # C0 (round-I): an injected broker callable is permitted ONLY under
        # ARGUS_SELFTEST=1. Refuse BEFORE any check or re-execution runs:
        # production must use the real bb.ps1 subprocess, and a live-mode
        # result can never be labelled live-brokered when only a local
        # callback ran.
        return {"status": "INVALID",
                "errors": ["injected_callback_not_permitted_in_production"],
                "note": "C0 refusal: an injected broker callable is permitted "
                        "only under ARGUS_SELFTEST=1; production must use "
                        "the real bb.ps1 subprocess. No brokered read or "
                        "re-execution was performed and this result is NOT "
                        "live-brokered evidence."}
    if not isinstance(data, dict):
        return {"status": "INVALID", "errors": ["prose_or_unparseable_receipt"]}
    errors, missing = [], []
    required = ("ticket", "branch", "init_epoch", "pipeline_kind", "pipeline_id", "pr_id",
                "step_uuid", "source_sha", "destination_main_sha", "build_log_sha",
                "tested_head_sha", "terminal_result", "pipeline_result",
                "build_log_ref", "brokered_reads")
    for k in required:
        if data.get(k) in (None, "", {}, []):
            missing.append(k)
    if missing:
        errors.append("missing_fields:" + ",".join(missing))
    epoch = data.get("init_epoch")
    if not (isinstance(epoch, str) and INIT_EPOCH.fullmatch(epoch)):
        errors.append("bad_init_epoch")
    elif expected_init_epoch and epoch != expected_init_epoch:
        errors.append("init_epoch_binding_mismatch")
    if data.get("rebaseline") is not None:
        _validate_rebaseline_section(data, errors)
    if expected_rebaseline is not None and data.get("rebaseline") != expected_rebaseline:
        errors.append("rebaseline_section_mismatch")
    # Ticket + branch: present, well-formed, and bound to the expected values so
    # ticket A's evidence can never settle ticket B.
    ticket = data.get("ticket")
    if not (isinstance(ticket, str) and TICKET.match(ticket)):
        errors.append("ticket_invalid_format")
    elif expected_ticket and ticket != expected_ticket:
        errors.append("ticket_binding_mismatch")
    branch = data.get("branch")
    if not (isinstance(branch, str) and branch.strip()):
        errors.append("branch_missing")
    elif expected_branch and branch != expected_branch:
        errors.append("branch_binding_mismatch")
    # C2: the branch must be keyed by the receipt's own ticket — a branch name
    # borrowed from another ticket can never carry this ticket's evidence.
    if isinstance(branch, str) and branch.strip() and isinstance(ticket, str) \
            and TICKET.match(ticket):
        if not (branch == ticket or branch.startswith(ticket + "-")):
            errors.append("branch_not_ticket_keyed")
    if data.get("pipeline_kind") != "PR":
        errors.append("pipeline_not_pr_targeted")
    if str(data.get("terminal_result", "")).upper() != "COMPLETED":
        errors.append("terminal_result_not_COMPLETED")
    if str(data.get("pipeline_result", "")).upper() != "SUCCESSFUL":
        errors.append("pipeline_result_not_SUCCESSFUL")
    # OWNER RULING 2026-11-12 (trial harness): the code-review council is off
    # the accept path, so a delivery receipt carries NO council disposition --
    # the council_disposition field is neither required nor consulted (an
    # extra field is ignored). Every CI binding above and below is unchanged.
    if FAIL.search(json.dumps(data)) or PROGRESS.search(json.dumps(data)):
        errors.append("failure_or_progress_marker_present")

    for k in ("source_sha", "destination_main_sha", "build_log_sha", "tested_head_sha"):
        v = data.get(k)
        if not isinstance(v, str) or not SHA40.match(v.lower()):
            errors.append(f"bad_sha:{k}")
    if all(isinstance(data.get(k), str) for k in
           ("source_sha", "build_log_sha", "tested_head_sha", "destination_main_sha")):
        s = data["source_sha"].lower()
        if s != data["build_log_sha"].lower() or s != data["tested_head_sha"].lower():
            errors.append("sha_mismatch")
        if s == data["destination_main_sha"].lower():
            errors.append("stale_receipt_destination_equals_source")

    reads = data.get("brokered_reads")
    reads_map = reads if isinstance(reads, dict) else {}
    parsed, entries = {}, []
    cluster_parent = None
    if not isinstance(reads, dict):
        errors.append("brokered_reads_missing")
    else:
        # The four required kinds, plus any optional final_pr entry actually
        # present (its REQUIRED presence for stacked receipts is checked below).
        extra_kinds = [k for k in OPTIONAL_READ_KINDS
                       if isinstance(reads_map.get(k), dict) and reads_map[k].get("path")]
        for kind in list(READ_KINDS) + extra_kinds:
            r = reads_map.get(kind)
            if not isinstance(r, dict) or not r.get("path"):
                errors.append(f"brokered_read_missing:{kind}")
                continue
            # Round-E defect 3: a brokered read is the FULL entry shape
            # {path, raw_path, sha256, exit, command, broker} produced by
            # live_reads(); a bare hand-authored {path, sha256, exit:0} refuses.
            for req in ("path", "raw_path", "sha256", "exit", "command", "broker"):
                if req not in r:
                    errors.append(f"brokered_read_entry_incomplete:{kind}:{req}")
            # The subprocess exit must be RECORDED and zero; a missing or nonzero
            # exit is a failed brokered read, never acceptable evidence.
            if str(r.get("exit")).strip() != "0":
                errors.append(f"brokered_read_subprocess_failed:{kind}")
                continue
            if r.get("broker") != "bb.ps1":
                errors.append(f"brokered_read_broker_invalid:{kind}")
            if not _cmd_ok(r.get("command"), _required_command_tokens(kind, data)):
                errors.append(f"brokered_read_command_mismatch:{kind}")
            if kind == "pr_commits" and not _pr_commits_cmd_ok(r.get("command"), data):
                errors.append(f"brokered_read_command_mismatch:{kind}")
            if kind == "pipeline_target" and \
                    not _pipeline_target_cmd_ok(r.get("command"), data):
                errors.append(f"brokered_read_command_mismatch:{kind}")
            p = Path(r["path"])
            rp = Path(str(r.get("raw_path", "")))
            if not p.is_file():
                errors.append(f"brokered_read_absent:{kind}")
                continue
            if not rp.is_file():
                errors.append(f"brokered_read_raw_absent:{kind}")
                continue
            if str(p) == str(rp):
                errors.append(f"brokered_read_unnormalized:{kind}")
            entries.append((kind, r))
            if sha(p) != r.get("sha256"):
                errors.append(f"brokered_read_hash_mismatch:{kind}")
                continue
            # 2026-11-15: the age bound is an OFFLINE-mode freshness guard.
            # In live mode the reads are RE-EXECUTED and the normalized fields
            # must match -- freshness is proven by the re-read, so the age of
            # the recorded files must not refuse a predecessor whose receipt is
            # historical by definition (measured: PROJ-499's serial
            # predecessor 498; every predecessor receipt expired after a day
            # and every serial successor was blocked).
            if mode != "live" and time.time() - p.stat().st_mtime > 86400:
                errors.append(f"brokered_read_stale:{kind}")
            fields, text = parse_read_file(p)
            if fields is None:
                # e.g. a raw bb.ps1 JSON array passed unnormalized (round-E
                # defect 2): neither a JSON object nor KEY: value form.
                errors.append(f"brokered_read_unparseable:{kind}")
                continue
            parsed[kind] = fields
            if kind != "ci_log" and FAIL.search(text):
                # The ci_log read is EXEMPT from the bare-word FAIL scan:
                # a real build log is command/prose text and Bitbucket's
                # standard pip-as-root warning ("Running pip as the 'root'
                # user ...") false-positives the RUNNING token in every
                # build. The pipeline's terminal state is observed
                # AUTHORITATIVELY by the pipeline_steps and pipeline_target
                # reads, which validate() requires to be COMPLETED /
                # SUCCESSFUL -- a failed build cannot produce those, so no
                # real gate is lost by scoping the prose scan to the
                # structured reads.
                errors.append(f"brokered_read_reports_failure:{kind}")
            if fields.get("kind") != kind:
                code = ("brokered_read_kind_missing" if "kind" not in fields
                        else "brokered_read_kind_mismatch")
                errors.append(f"{code}:{kind}")
                continue
            for f in READ_FIELDS[kind]:
                if f not in fields:
                    errors.append(f"brokered_read_field_missing:{kind}:{f}")
            # C12: every canonical read file is bound to the receipt's ticket.
            if "ticket" not in fields:
                errors.append(f"brokered_read_ticket_missing:{kind}")
            elif not _eq(fields.get("ticket"), data.get("ticket")):
                errors.append(f"brokered_read_ticket_mismatch:{kind}")
            # The canonical file must be the normalization of its own raw file
            # under the receipt's bindings (round-E defect 3).
            derived = _derive_from_raw(rp, kind, data)
            if derived is None:
                errors.append(f"brokered_read_not_derivable_from_raw:{kind}")
            elif not _fields_equal(derived, fields):
                errors.append(f"brokered_read_raw_derivation_mismatch:{kind}")
        # Distinct canonical files, raw files and contents — one file reused as
        # several reads (round-D defect) refuses here.
        if len(entries) >= 2:
            paths = [str(r["path"]) for _, r in entries]
            raws = [str(r.get("raw_path")) for _, r in entries]
            hashes = [str(r["sha256"]) for _, r in entries]
            if len(set(paths)) != len(paths):
                errors.append("brokered_read_paths_not_distinct")
            if len(set(raws)) != len(raws):
                errors.append("brokered_read_raw_paths_not_distinct")
            if len(set(hashes)) != len(hashes):
                errors.append("brokered_read_hashes_not_distinct")

        # PR<->pipeline linkage, proven from PARSED fields only, plus the C12
        # bound-read checks on pr_status and the C2 OBSERVED-SHA checks on
        # pr_commits.
        pr, st, lg = (parsed.get("pr_status") or {}, parsed.get("pipeline_steps") or {},
                      parsed.get("ci_log") or {})
        pc = parsed.get("pr_commits") or {}
        pt = parsed.get("pipeline_target") or {}
        d_pr, d_pid = data.get("pr_id"), data.get("pipeline_id")
        d_step, src = data.get("step_uuid"), data.get("source_sha")
        if pr:
            # C12: only an OPEN PR is delivery evidence; DECLINED/MERGED refuse
            # even when every other field is consistent (round-E defect 1).
            # Round-Q: allow_merged=True — a predecessor's already-delivered
            # receipt, whose PR the owner has MERGED (which is exactly when
            # its delivered head becomes an ancestor of the integration
            # parent) — admits MERGED alongside OPEN; nothing else relaxes.
            allowed_states = ("OPEN", "MERGED") if allow_merged else ("OPEN",)
            if str(pr.get("state", "")).upper() not in allowed_states:
                errors.append("pr_status_state_not_open:%s"
                              % str(pr.get("state") or "MISSING").upper())
            # C12: the read's source branch must be the receipt's branch, so a
            # DECLINED PR from another ticket cannot be relabelled (defects 1/4).
            if not _eq(pr.get("source_branch"), data.get("branch")):
                errors.append("pr_status_source_branch_mismatch")
            dest = pr.get("destination_branch")
            if dest != "main":
                # C4: a declared stack cluster parent is allowed only with the
                # cluster binding fields; anything else refuses.
                cluster = _load_clusters(stack_path).get(dest)
                if cluster is None:
                    errors.append("destination_branch_not_main")
                else:
                    cluster_parent = cluster["parent_branch"]
                    if data.get("stack_cluster") != cluster["name"]:
                        errors.append("stack_cluster_mismatch")
                    if not data.get("final_integration_pr_id"):
                        errors.append("final_integration_pr_id_missing")
                    if data.get("final_integration_pr_destination") != "main":
                        errors.append("final_integration_pr_destination_not_main")
                    # C3: the receipt's ticket must be IN the cluster's ticket
                    # list — a ticket from outside the stack cannot ride it.
                    if data.get("ticket") not in cluster["tickets"]:
                        errors.append("stack_ticket_not_in_cluster")
        if pr and d_pr is not None:
            if not _eq(pr.get("pr_id"), d_pr):
                errors.append("pr_id_link_mismatch:pr_status")
        if pc and d_pr is not None:
            # C2: the receipt's SHAs must EQUAL the OBSERVED commit SHAs — a
            # caller-forged source/destination SHA refuses here even when every
            # recorded read is internally consistent (round-F defect).
            if not _eq(pc.get("pr_id"), d_pr):
                errors.append("pr_id_link_mismatch:pr_commits")
            if not _eq(pc.get("source_branch"), data.get("branch")):
                errors.append("pr_commits_source_branch_mismatch")
            if not _sha_obs_eq(pc.get("source_sha"), src):
                errors.append("source_sha_link_mismatch:pr_commits")
            if not _sha_obs_eq(pc.get("destination_main_sha"),
                               data.get("destination_main_sha")):
                errors.append("destination_main_sha_link_mismatch:pr_commits")
        if pr and pc:
            # Two independent observations of the same PR must agree.
            if not _eq(pc.get("destination_branch"), pr.get("destination_branch")):
                errors.append("pr_commits_destination_branch_mismatch")
        if pt and d_pid is not None:
            # C6: the observed pipeline must BE this pipeline — the read's api
            # path binds it (command check above) and its OBSERVED identifiers
            # (build_number or uuid) must match the receipt's pipeline_id.
            if not _eq(pt.get("pipeline_id"), d_pid):
                errors.append("pipeline_id_link_mismatch:pipeline_target")
            if not (_eq(pt.get("build_number"), d_pid)
                    or _uuid_eq(pt.get("uuid"), d_pid)):
                errors.append("pipeline_id_not_observed:pipeline_target")
            # Round-L: the pipeline-LEVEL state/result are OBSERVED by this
            # read (state.name / state.result.name) and must be COMPLETED /
            # SUCCESSFUL — green step rows alone are never enough. An
            # absent or malformed observation fails CLOSED (MISSING), and
            # the receipt's terminal_result/pipeline_result claims must
            # AGREE with the observation.
            obs_state = pt.get("pipeline_state")
            obs_result = pt.get("pipeline_result")
            if str(obs_state or "").upper() != "COMPLETED":
                errors.append("pipeline_target_state_not_completed:%s"
                              % str(obs_state or "MISSING").upper())
            if str(obs_result or "").upper() != "SUCCESSFUL":
                errors.append("pipeline_target_result_not_successful:%s"
                              % str(obs_result or "MISSING").upper())
            if str(data.get("terminal_result") or "").upper() \
                    != str(obs_state or "").upper():
                errors.append("terminal_result_vs_pipeline_target_mismatch")
            if str(data.get("pipeline_result") or "").upper() \
                    != str(obs_result or "").upper():
                errors.append("pipeline_result_vs_pipeline_target_mismatch")
            # C6: the pipeline must be PR-targeted with the OBSERVED target
            # pullrequest id equal to the receipt's pr_id — a branch build on
            # the same source SHA refuses (the receipt's pipeline_kind:"PR"
            # claim is corroborated here by observation, never self-attested).
            ttype = pt.get("target_type")
            if str(ttype or "") != "pipeline_pullrequest_target":
                errors.append("pipeline_target_not_pr_targeted:%s"
                              % str(ttype or "MISSING").upper())
            else:
                if d_pr is not None and not _eq(pt.get("target_pr_id"), d_pr):
                    errors.append("pipeline_target_pr_id_mismatch")
                # C6 exact source binding: the pipeline's OBSERVED
                # target.commit.hash is the FULL 40-hex source SHA the
                # pipeline ran against; when the API provides it, it must
                # EQUAL the receipt's source_sha exactly (the build-log
                # reset SHA binds the source exactly as well). The guard is
                # a real 40-hex observation -- a None/absent value (or the
                # line-anchored rendering of one) simply leaves the exact
                # binding to the reset SHA.
                obs_src = pt.get("target_commit_sha")
                if isinstance(obs_src, str) and SHA40.match(obs_src.lower()) \
                        and not _sha_eq(obs_src, src):
                    errors.append("pipeline_target_source_sha_mismatch")
                # C1: the pipeline's OBSERVED destination commit (the tip
                # commit of the PR's destination branch at pipeline time,
                # target.destination_commit.hash — which Bitbucket exposes
                # ONLY in the short 12-hex form) must corroborate the
                # receipt's destination_main_sha — which C2 already binds
                # to the PR's CURRENT observed destination commit — AND the
                # pr_commits read's OBSERVED destination SHA. A stale green
                # pipeline from an older main refuses the moment the
                # observed PR destination has advanced. A PR-targeted
                # observation with no usable destination commit hash
                # cannot corroborate the binding and refuses as missing.
                obs_dst = pt.get("target_destination_sha")
                if not _sha_obs_ok(obs_dst):
                    errors.append("pipeline_target_destination_sha_missing")
                else:
                    if not _sha_obs_eq(obs_dst, data.get("destination_main_sha")):
                        errors.append("pipeline_target_destination_sha_mismatch")
                    # C1 "BOTH": the pipeline's observed destination commit
                    # must corroborate the pr_commits OBSERVED destination
                    # SHA directly, so two broker observations that
                    # disagree can never both corroborate a receipt.
                    if pc and not _sha_obs_eq(obs_dst,
                                              pc.get("destination_main_sha")):
                        errors.append(
                            "pipeline_target_destination_sha_vs_pr_commits_"
                            "mismatch")
        if st and d_pid is not None and d_pr is not None:
            if not _eq(st.get("pipeline_id"), d_pid):
                errors.append("pipeline_id_link_mismatch:pipeline_steps")
            if not _eq(st.get("pr_id"), d_pr):
                errors.append("pr_id_link_mismatch:pipeline_steps")
            if str(st.get("state", "")).upper() != "COMPLETED":
                errors.append("pipeline_steps_state_not_completed")
            if str(st.get("result", "")).upper() != "SUCCESSFUL":
                errors.append("pipeline_steps_result_not_successful")
            uuids = _step_uuids(st.get("steps"))
            if uuids is None:
                errors.append("pipeline_steps_malformed_steps")
            elif d_step is not None and _uuid_norm(d_step) not in uuids:
                errors.append("step_uuid_not_in_pipeline_steps")
        if lg and d_pid is not None:
            if not _eq(lg.get("pipeline_id"), d_pid):
                errors.append("pipeline_id_link_mismatch:ci_log")
            if d_step is not None and not _uuid_eq(lg.get("step_uuid"), d_step):
                errors.append("step_uuid_link_mismatch:ci_log")
            if not _sha_eq(lg.get("reset_sha"), src):
                errors.append("reset_sha_link_mismatch:ci_log")
            logv = lg.get("log")
            if not isinstance(logv, str) or not src or \
                    f"git reset --hard {src.lower()}" not in logv.lower():
                errors.append("build_log_missing_full_reset_sha")

        # C3: the final integration PR is evidence — a stacked receipt must
        # carry a brokered final_pr read whose OBSERVED state is OPEN,
        # destination is main, source is the cluster parent branch.
        fpr_id = data.get("final_integration_pr_id")
        fp = parsed.get("final_pr") or {}
        if fpr_id:
            if not (isinstance(reads_map.get("final_pr"), dict)
                    and reads_map["final_pr"].get("path")):
                errors.append("stacked_receipt_final_pr_read_missing")
            if fp:
                if not _eq(fp.get("pr_id"), fpr_id):
                    errors.append("final_pr_id_link_mismatch")
                if str(fp.get("state", "")).upper() != "OPEN":
                    errors.append("final_pr_state_not_open")
                if fp.get("destination_branch") != "main":
                    errors.append("final_pr_destination_branch_not_main")
                if cluster_parent and not _eq(fp.get("source_branch"), cluster_parent):
                    errors.append("final_pr_source_branch_not_cluster_parent")

    if mode == "live":
        # C2/C6/C11: settle/DONE-grade validation re-executes the brokered reads
        # (all five, plus the integration PR for stacked receipts) and requires
        # the normalized fields to equal the recorded ones; the C3
        # integration-PR conditions are re-required on the FRESH observation.
        if data.get("evidence_mode") != "live":
            errors.append("evidence_mode_not_live")
        re_dir = Path(tempfile.mkdtemp(prefix="receipt_live_"))
        try:
            fpr_live = data.get("final_integration_pr_id") or None
            lr = live_reads(d_pr, d_pid, d_step, re_dir, broker=broker,
                            ticket=data.get("ticket"), final_pr_id=fpr_live)
            if not lr["ok"]:
                errors.append("live_reexecution_failed:" + ",".join(lr["failed_kinds"]))
            else:
                for kind in list(READ_KINDS) + \
                        [k for k in OPTIONAL_READ_KINDS
                         if isinstance(reads_map.get(k), dict) and reads_map[k].get("path")]:
                    rec = reads_map.get(kind) or {}
                    fresh = lr["reads"].get(kind) or {}
                    if rec.get("command") != fresh.get("command"):
                        errors.append(f"live_command_mismatch:{kind}")
                    ff, _ = parse_read_file(fresh.get("path"))
                    # Round-Q completion (PROJ-499, 2026-11-14): a
                    # predecessor's receipt is RECORDED while its PR is OPEN,
                    # and the owner merges it LATER -- the fresh re-execution
                    # then observes MERGED. That lawful OPEN->MERGED
                    # progression admits on the predecessor path
                    # (allow_merged=True); every other divergence still
                    # refuses. The recorded receipt itself is untouched.
                    if kind == "pr_status" and allow_merged and ff is not None \
                            and str((parsed.get(kind) or {}).get("state", "")
                                    ).upper() == "OPEN" \
                            and str(ff.get("state", "")).upper() == "MERGED":
                        ff = {**ff, "state": "OPEN"}
                    if kind == "ci_log":
                        # PROJ-499 (2026-11-14): the ci_log read echoes the
                        # step uuid, and bb.ps1's echo changed between
                        # recording and re-read (unbraced -> braced) -- a
                        # representation drift of the recording tool, not a
                        # fabrication signal. Compare the uuid brace-
                        # insensitively; every other byte still compares.
                        ff = _log_brace_insensitive(ff)
                        recorded_kind = _log_brace_insensitive(parsed.get(kind))
                    else:
                        recorded_kind = parsed.get(kind)
                    if ff is None or kind not in parsed \
                            or not _fields_equal(ff, recorded_kind):
                        # PROJ-499 (2026-11-14): the refusal names only the
                        # read kind; print the diverging field to stderr so the
                        # dispatch log carries the actual difference (stderr
                        # only -- the error strings stay stable).
                        try:
                            if isinstance(ff, dict) and isinstance(recorded_kind, dict):
                                for kk in sorted(set(ff) | set(recorded_kind)):
                                    x = str(ff.get(kk))
                                    y = str(recorded_kind.get(kk))
                                    if x != y:
                                        i = next((i for i, (p, q)
                                                  in enumerate(zip(x, y)) if p != q),
                                                 min(len(x), len(y)))
                                        print("[live-diff] " + kind + "." + kk
                                              + " lens=" + str(len(x)) + "/" + str(len(y))
                                              + " @" + str(i) + ": "
                                              + repr(x[max(0, i-40):i+60]) + " != "
                                              + repr(y[max(0, i-40):i+60]),
                                              file=sys.stderr)
                                        break
                        except Exception:
                            pass
                        errors.append(f"live_reexecution_mismatch:{kind}")
                if fpr_live:
                    ff, _ = parse_read_file(lr["reads"]["final_pr"]["path"])
                    if ff is None:
                        errors.append("live_final_pr_unparseable")
                    else:
                        if not _eq(ff.get("pr_id"), fpr_live):
                            errors.append("live_final_pr_id_mismatch")
                        if str(ff.get("state", "")).upper() != "OPEN":
                            errors.append("live_final_pr_state_not_open")
                        if ff.get("destination_branch") != "main":
                            errors.append("live_final_pr_destination_branch_not_main")
                        if cluster_parent and not _eq(ff.get("source_branch"), cluster_parent):
                            errors.append("live_final_pr_source_branch_not_cluster_parent")
        finally:
            shutil.rmtree(re_dir, ignore_errors=True)

    note = ("ticket/branch bound and branch ticket-keyed; ticket-bound reads, "
            "state OPEN, destination per C4; five distinct brokered reads "
            "re-derived from raw bb.ps1 output, exit==0, PR<->pipeline linkage "
            "proven, source/destination SHAs OBSERVED by the pr_commits read "
            "(C2), pipeline PR-targeting OBSERVED by the pipeline_target read "
            "with target pr_id == receipt pr_id (C6), the pipeline's "
            "OBSERVED destination commit == destination_main_sha (C1) and the "
            "pipeline-LEVEL state/result OBSERVED COMPLETED/SUCCESSFUL with "
            "the receipt's terminal claims in agreement (round-L); "
            "stacked receipts bound "
            "to their stack.json cluster with a "
            "broker-read OPEN main-targeted integration PR (C3)")
    if mode == "live":
        note += "; all brokered reads re-executed live and matched"
    else:
        note += ("; OFFLINE VALID IS A WIRING CHECK ONLY - settle/DONE requires "
                 "evidence_mode=='live'")
    return {"status": "VALID" if not errors else "INVALID",
            "errors": errors,
            "note": note}


def live_reads(pr_id, pipeline_id, step_uuid, out_dir, broker=None, ticket=None,
               final_pr_id=None):
    """Perform the real brokered reads (C11/C2/C6) and normalize them.

    Runs `bb.ps1 pr-get <id>`, `bb.ps1 pipeline-steps <id>`,
    `bb.ps1 ci log -Pipeline <id> -Step <uuid>`, the C2 pr_commits read
    `bb.ps1 api -Method GET -Path /repositories/<ws>/<repo>/pullrequests/<id>
    ?fields=...commit.hash...` and the C6 pipeline_target read
    `bb.ps1 api -Method GET -Path /repositories/<ws>/<repo>/pipelines/<id>
    ?fields=...target...` (all read-only), plus — when `final_pr_id` is given
    (C3 stacked receipts) — `bb.ps1 pr-get <final_pr_id>` for the integration
    PR. Records the exact argv and exit (any nonzero marks the kind failed),
    writes each RAW output to <out_dir>/<kind>.raw and its NORMALIZED
    canonical JSON to <out_dir>/<kind>.json. Returns
    {"ok": bool, "failed_kinds": [...],
     "reads": {kind: {path, raw_path, sha256, exit, command, broker:"bb.ps1"}}}.
    `broker` (callable argv -> (exit, output_text)) is injectable ONLY under
    ARGUS_SELFTEST=1 (C0); in production an injected callable refuses with
    `injected_callback_not_permitted_in_production` before any read or write,
    and the real bb.ps1 subprocess is used. out_dir is confined
    per C13, and an out-dir that cannot be created (an existing FILE,
    permissions, any OSError) returns a controlled
    {"ok": False, "reason": "out_dir_not_created:..."} instead of raising
    (round-Q). `ticket` (C12) is stamped into every canonical read file; omitting
    it produces reads that validate() refuses. NO sha arguments exist (C2):
    the canonical pr_commits file carries only OBSERVED SHAs, parsed from the
    broker output, and the canonical pipeline_target file carries only the
    OBSERVED target fields, including the pipeline's destination commit
    (target.destination_commit.hash, C1; C6 for the rest of the target) and
    the pipeline-level state/result (state.name/state.result.name, round-L;
    observed as None when absent or malformed, refused fail-closed by
    validate())."""
    if broker is not None and not _selftest_mode():
        # C0 (round-I): refuse the injected callable before any read or
        # write; production always runs the real bb.ps1 subprocess.
        kinds = list(READ_KINDS) + (["final_pr"] if final_pr_id is not None
                                    else [])
        return {"ok": False, "failed_kinds": kinds, "reads": {},
                "reason": "injected_callback_not_permitted_in_production"}
    _check_out_dir(out_dir)
    run = broker if broker is not None else _real_broker
    out = Path(out_dir)
    try:
        out.mkdir(parents=True, exist_ok=True)
    except OSError as e:
        # Round-Q defect 1: an out-dir that cannot be created (an existing
        # FILE, permissions, any OSError) is a controlled refusal in the C0
        # refusal shape — never an unhandled exception out of live_reads().
        kinds = list(READ_KINDS) + (["final_pr"] if final_pr_id is not None
                                    else [])
        return {"ok": False, "failed_kinds": kinds, "reads": {},
                "reason": f"out_dir_not_created:{e}"}
    reads, failed = {}, []
    specs = {
        "pr_status": BASE_ARGV + ["pr-get", str(pr_id)],
        "pipeline_steps": BASE_ARGV + ["pipeline-steps", str(pipeline_id)],
        "ci_log": BASE_ARGV + ["ci", "log", "-Pipeline", str(pipeline_id),
                               "-Step", "{" + str(step_uuid).strip("{}") + "}"],
        "pr_commits": BASE_ARGV + ["api", "-Method", "GET", "-Path",
                                   _pr_commits_path(pr_id)],
        "pipeline_target": BASE_ARGV + ["api", "-Method", "GET", "-Path",
                                        _pipeline_target_path(pipeline_id)],
    }
    if final_pr_id is not None:
        specs["final_pr"] = BASE_ARGV + ["pr-get", str(final_pr_id)]
    for kind, argv in specs.items():
        raw_f = out / f"{kind}.raw"
        can_f = out / f"{kind}.json"
        exit_code, body = run(list(argv))
        try:
            raw_f.write_text(body, encoding="utf-8")
        except OSError as exc:
            return {"ok": False, "failed_kinds": list(specs), "reads": {},
                    "reason": f"raw_read_write_failed:{kind}:{exc}"}
        command = " ".join(argv)
        normalized = None
        if exit_code == 0:
            if kind == "pr_status":
                normalized = _normalize_pr_get(body, ticket)
            elif kind == "pipeline_steps":
                normalized = _normalize_pipeline_steps(body, ticket, pipeline_id,
                                                       pr_id)
            elif kind == "ci_log":
                normalized = _normalize_ci_log(body, ticket, pipeline_id, step_uuid)
            elif kind == "pr_commits":
                normalized = _normalize_pr_commits(body, ticket)
            elif kind == "pipeline_target":
                normalized = _normalize_pipeline_target(body, ticket,
                                                        pipeline_id)
            else:
                normalized = _normalize_pr_get(body, ticket, kind="final_pr")
        if normalized is not None:
            try:
                can_f.write_text(json.dumps(normalized, indent=1, sort_keys=True),
                                 encoding="utf-8")
            except OSError as exc:
                return {"ok": False, "failed_kinds": list(specs), "reads": {},
                        "reason": f"canonical_read_write_failed:{kind}:{exc}"}
            path, digest = str(can_f), sha(can_f)
        else:
            failed.append(kind)
            path, digest = str(raw_f), sha(raw_f)
        reads[kind] = {"path": path, "raw_path": str(raw_f), "sha256": digest,
                       "exit": exit_code, "command": command, "broker": "bb.ps1"}
    return {"ok": not failed, "failed_kinds": failed, "reads": reads}


# ---------------------------------------------------------------------------
# Selftest
# ---------------------------------------------------------------------------

DST_SHA = "a7af6ca" + "1" * 33


def _selftest_broker_shapes():
    """Return factories producing REAL bb.ps1 output shapes for selftests."""
    PR_ID, PIPE_ID, FINAL_PR_ID = 639, 2103, 640
    src = "730264c" + "0" * 33
    step = "9f1c2a34-1111-4222-8333-444455556666"

    def pr_get_raw(state="OPEN", src_branch="PROJ-758-spine-fix",
                   dst_branch="main", pr_id=PR_ID):
        # the real pr-get field set (bb.ps1 filters: no commit hashes)
        return json.dumps({
            "id": pr_id, "title": "PROJ-758 spine", "state": state,
            "description": "round E",
            "source": {"branch": {"name": src_branch}},
            "destination": {"branch": {"name": dst_branch}},
            "created_on": "2026-11-10T00:00:00Z",
            "updated_on": "2026-11-10T01:00:00Z",
            "author": {"display_name": "fix pod"},
            "links": {"html": {"href": "https://example/x"}},
        })

    def pr_commits_raw(src_branch="PROJ-758-spine-fix", dst_branch="main",
                       src_sha=None, dst_sha=None, pr_id=PR_ID):
        # the real bb.ps1 api output for the PR resource with commit fields
        return json.dumps({
            "id": pr_id,
            "source": {"branch": {"name": src_branch},
                       "commit": {"hash": src_sha or src}},
            "destination": {"branch": {"name": dst_branch},
                            "commit": {"hash": dst_sha or DST_SHA}},
        })

    def final_pr_raw(state="OPEN", src_branch="PROJ-494-integration",
                     dst_branch="main", pr_id=FINAL_PR_ID):
        return json.dumps({
            "id": pr_id, "title": "integration", "state": state,
            "source": {"branch": {"name": src_branch}},
            "destination": {"branch": {"name": dst_branch}},
        })

    def steps_raw(state="COMPLETED", result="SUCCESSFUL"):
        return json.dumps([
            {"uuid": "{%s}" % step, "name": "hermetic",
             "state": {"name": state, "result": {"name": result}},
             "started_on": "2026-11-10T00:00:00Z",
             "completed_on": "2026-11-10T00:05:00Z"},
            {"uuid": "{11111111-2222-3333-4444-555555555555}", "name": "sonar",
             "state": {"name": state, "result": {"name": result}},
             "started_on": "2026-11-10T00:05:00Z",
             "completed_on": "2026-11-10T00:09:00Z"},
        ])

    def pipeline_target_raw(target_type="pipeline_pullrequest_target",
                            pr_id=PR_ID, ref_type=None, ref_name=None,
                            build_number=PIPE_ID, uuid=None, dst_sha=None,
                            state="COMPLETED", result="SUCCESSFUL"):
        # the real bb.ps1 api output for the pipeline resource with its C6
        # target fields and its round-L pipeline-level state: a PR pipeline
        # is "pipeline_pullrequest_target" with a "pullrequest.id" and — C1 —
        # a destination_commit.hash (the tip commit of the PR's destination
        # branch at pipeline time); a branch build is "pipeline_ref_target"
        # with ref_type/ref.name and no pullrequest and no
        # destination_commit. dst_sha=None auto-selects (DST_SHA for a PR
        # target, absent otherwise); dst_sha=False forces the destination
        # commit to be unobservable even on a PR target. The pipeline-level
        # "state" object carries {"name": state, "result": {"name": result}}
        # (round-L); state/result falsy (None/False) omits that piece so the
        # observation is absent/malformed and validate() refuses fail-closed.
        target = {"type": target_type}
        if ref_type is not None:
            target["ref_type"] = ref_type
        if ref_name is not None:
            target["ref"] = {"name": ref_name}
        if pr_id is not None:
            target["pullrequest"] = {"id": pr_id}
        if dst_sha is None:
            dst_sha = DST_SHA if target_type == "pipeline_pullrequest_target" \
                else None
        if dst_sha:
            target["destination_commit"] = {"hash": dst_sha}
        out = {
            "build_number": build_number,
            "uuid": uuid or "{d2a0e6a0-1111-4222-8333-444455556666}",
            "target": target,
        }
        st = {}
        if state:
            st["name"] = state
        if result:
            st["result"] = {"name": result}
        if st:
            out["state"] = st
        return json.dumps(out)

    def ci_log_raw(reset=None):
        r = reset or src
        return f"[00:01] git reset --hard {r}\n[00:02] hermetic suite green\n"

    def make_broker(pr_state="OPEN", src_branch="PROJ-758-spine-fix",
                    dst_branch="main", steps_state="COMPLETED",
                    steps_result="SUCCESSFUL", reset=None, fail_kind=None,
                    pc_src_sha=None, pc_dst_sha=None, final_state="OPEN",
                    final_src="PROJ-494-integration", final_dst="main",
                    final_fail=False, pt_type="pipeline_pullrequest_target",
                    pt_pr_id=PR_ID, pt_ref_type=None, pt_ref_name=None,
                    pt_dst_sha=None, pt_state="COMPLETED",
                    pt_result="SUCCESSFUL"):
        def b(argv):
            joined = " ".join(str(a) for a in argv)
            if fail_kind and fail_kind in joined:
                return 1, "boom"
            if "pr-get" in argv:
                prid = argv[argv.index("pr-get") + 1]
                if str(prid) == str(FINAL_PR_ID):
                    if final_fail:
                        return 1, "no such pull request"
                    return 0, final_pr_raw(final_state, final_src, final_dst)
                return 0, pr_get_raw(pr_state, src_branch, dst_branch)
            if "pipeline-steps" in argv:
                return 0, steps_raw(steps_state, steps_result)
            if "api" in argv:
                if "/pipelines/" in joined:
                    return 0, pipeline_target_raw(pt_type, pt_pr_id,
                                                  pt_ref_type, pt_ref_name,
                                                  dst_sha=pt_dst_sha,
                                                  state=pt_state,
                                                  result=pt_result)
                return 0, pr_commits_raw(src_branch, dst_branch,
                                         pc_src_sha, pc_dst_sha)
            return 0, ci_log_raw(reset)
        return b

    return PR_ID, PIPE_ID, FINAL_PR_ID, src, step, make_broker


def selftest():
    import io
    from contextlib import redirect_stdout
    tmp = Path(tempfile.mkdtemp(prefix="receipt_test_"))
    real_run, real_argv = subprocess.run, sys.argv
    # C0 (round-I): every injected broker in this selftest runs under the
    # ARGUS_SELFTEST=1 marker; the marker is a session-local selftest
    # convenience, never a production authority.
    saved_marker = os.environ.get("ARGUS_SELFTEST", None)
    os.environ["ARGUS_SELFTEST"] = selftest_gate.BASE
    PR_ID, PIPE_ID, FINAL_PR_ID, src, step, make_broker = _selftest_broker_shapes()
    dst = DST_SHA
    ticket, branch = "PROJ-758", "PROJ-758-spine-fix"
    parent = "PROJ-494-integration"
    try:
        # Canonical fixture: live_reads over real-shape broker outputs produces
        # raw + normalized canonical files and full C11 entries for the FIVE
        # reads; every read carries the ticket and pr_status state OPEN (C12),
        # and the pr_commits canonical file carries the OBSERVED SHAs (C2).
        ev = live_reads(PR_ID, PIPE_ID, step, tmp / "ev",
                        broker=make_broker(), ticket=ticket)
        assert ev["ok"] is True and ev["failed_kinds"] == [], ev
        reads = ev["reads"]
        assert sorted(reads) == sorted(READ_KINDS), reads
        assert all(v["exit"] == 0 and v["broker"] == "bb.ps1"
                   for v in reads.values()), reads
        for k, v in reads.items():
            assert Path(v["path"]).is_file() and Path(v["raw_path"]).is_file(), v
            assert v["path"] != v["raw_path"], v
            assert v["sha256"] == sha(v["path"]), v
            assert "bb.ps1" in v["command"] and v["command"].startswith("pwsh"), v
            fields, _ = parse_read_file(v["path"])
            assert fields and fields.get("ticket") == ticket, (k, fields)
        pc_fields, _ = parse_read_file(reads["pr_commits"]["path"])
        assert pc_fields["source_sha"] == src, pc_fields
        assert pc_fields["destination_main_sha"] == dst, pc_fields
        assert f"pullrequests/{PR_ID}" in reads["pr_commits"]["command"], reads
        assert " api -Method GET -Path " in reads["pr_commits"]["command"], reads
        # C6: the fifth read observes the pipeline's target.
        pt_fields, _ = parse_read_file(reads["pipeline_target"]["path"])
        assert pt_fields["target_type"] == "pipeline_pullrequest_target", pt_fields
        assert str(pt_fields["target_pr_id"]) == str(PR_ID), pt_fields
        assert str(pt_fields["build_number"]) == str(PIPE_ID), pt_fields
        assert pt_fields["target_ref_type"] is None, pt_fields
        assert pt_fields["target_ref_name"] is None, pt_fields
        # C1: the fifth read also observes the pipeline's destination commit.
        assert pt_fields["target_destination_sha"] == dst, pt_fields
        # Round-L: the fifth read also observes the pipeline-LEVEL
        # state/result (requested in the api fields query).
        assert pt_fields["pipeline_state"] == "COMPLETED", pt_fields
        assert pt_fields["pipeline_result"] == "SUCCESSFUL", pt_fields
        assert "state.name,state.result.name" \
            in reads["pipeline_target"]["command"], reads
        assert f"/pipelines/{PIPE_ID}" in reads["pipeline_target"]["command"], reads
        assert " api -Method GET -Path " in reads["pipeline_target"]["command"], reads
        # no sha arguments exist on live_reads (C2: nothing caller-stamped)
        import inspect
        assert not [p for p in inspect.signature(live_reads).parameters
                    if "sha" in p], inspect.signature(live_reads)
        base = {"ticket": ticket, "branch": branch,
                "init_epoch": hashlib.sha256(
                    f"legacy-init-epoch:{ticket}:{src}".encode("utf-8")).hexdigest()[:32],
                "pipeline_kind": "PR",
                "pipeline_id": PIPE_ID, "pr_id": PR_ID, "step_uuid": step,
                "source_sha": src, "destination_main_sha": dst,
                "build_log_sha": src, "tested_head_sha": src,
                "terminal_result": "COMPLETED", "pipeline_result": "SUCCESSFUL",
                "build_log_ref": f"bb.ps1 ci log -Pipeline {PIPE_ID} -Step {step}",
                "brokered_reads": reads, "council_disposition": "PROCEED"}

        # Positive: canonical C4 receipt with five DISTINCT normalized reads,
        # whose SHAs EQUAL the observed pr_commits SHAs and whose pipeline
        # PR-targeting is OBSERVED by the pipeline_target read (C6).
        r = validate(base)
        assert r["status"] == "VALID", r
        assert validate(base, expected_ticket=ticket,
                        expected_branch=branch)["status"] == "VALID"
        # Positive: live mode with a matching broker re-execution (all five
        # reads re-executed and matched).
        r = validate({**base, "evidence_mode": "live"}, mode="live",
                     broker=make_broker())
        assert r["status"] == "VALID", r
        # The LIVE Bitbucket shape: the PR resource and the pipeline's
        # destination_commit expose 12-hex short hashes. Recorded reads and
        # re-executed reads must come from the SAME broker shape (C4), so
        # each case rebuilds its reads before validating live.
        short_b = make_broker(pc_src_sha=src[:12], pc_dst_sha=dst[:12],
                              pt_dst_sha=dst[:12])
        ev_s = live_reads(PR_ID, PIPE_ID, step, tmp / "ev_short",
                          broker=short_b, ticket=ticket)
        assert ev_s["ok"] is True, ev_s
        r = validate({**base, "evidence_mode": "live",
                      "brokered_reads": ev_s["reads"]}, mode="live",
                     broker=short_b)
        assert r["status"] == "VALID", r
        bad_b = make_broker(pc_dst_sha="f" * 12, pt_dst_sha="f" * 12)
        ev_b = live_reads(PR_ID, PIPE_ID, step, tmp / "ev_bad",
                          broker=bad_b, ticket=ticket)
        assert ev_b["ok"] is True, ev_b
        r = validate({**base, "evidence_mode": "live",
                      "brokered_reads": ev_b["reads"]}, mode="live",
                     broker=bad_b)
        assert "destination_main_sha_link_mismatch:pr_commits" in r["errors"], r
        assert "pipeline_target_destination_sha_mismatch" in r["errors"], r

        # Line-anchored (non-JSON) evidence parses structurally too, as long as
        # it is the honest normalization of the same raw file.
        def render_la(fields):
            lines = []
            for k, v in fields.items():
                if k == "steps":
                    lines.append("steps: " + " ".join(
                        str(s.get("uuid", "")).strip("{}") for s in v))
                elif k == "log":
                    lines.append("log:")
                    lines.extend(str(v).splitlines())
                else:
                    lines.append(f"{k}: {v}")
            return "\n".join(lines) + "\n"

        la_reads = {}
        for kind in READ_KINDS:
            fields, _ = parse_read_file(reads[kind]["path"])
            f = tmp / f"{kind}.la"
            f.write_text(render_la(fields), encoding="utf-8")
            la_reads[kind] = {**reads[kind], "path": str(f), "sha256": sha(f)}
        r = validate({**base, "brokered_reads": la_reads})
        assert r["status"] == "VALID", r

        # Pre-existing refusals stay refused.
        for mut, code in (
            ({"pipeline_result": "FAILED"}, "pipeline_result_not_SUCCESSFUL"),
            ({"pipeline_kind": "branch"}, "pipeline_not_pr_targeted"),
            ({"source_sha": "730264c"}, "bad_sha:source_sha"),
            ({"terminal_result": "IN_PROGRESS"}, "terminal_result_not_COMPLETED"),
            ({"build_log_sha": "b" * 40}, "sha_mismatch"),
            ({"destination_main_sha": src}, "stale_receipt_destination_equals_source"),
        ):
            d = {**base, **mut}
            assert any(code in e for e in validate(d)["errors"]), (mut, validate(d))
        # OWNER RULING 2026-11-12: council_disposition is neither required nor
        # consulted -- a receipt without it, and one carrying a non-PROCEED
        # value, are both VALID (the council layer is off the accept path; the
        # CI bindings are the receipt's whole job).
        nb = {k: v for k, v in base.items() if k != "council_disposition"}
        assert validate(nb)["status"] == "VALID", validate(nb)
        assert validate({**base, "council_disposition": "BLOCK"})["status"] \
            == "VALID"
        assert validate("PR pipeline 2103 COMPLETED SUCCESSFUL")["errors"] == \
            ["prose_or_unparseable_receipt"]
        d = dict(base)
        d.pop("brokered_reads")
        assert validate(d)["status"] == "INVALID"

        # Tampered brokered file refuses (recorded hash no longer matches disk).
        prf = Path(reads["pr_status"]["path"])
        original = prf.read_text(encoding="utf-8")
        prf.write_text(original + "\ntampered\n", encoding="utf-8")
        rt = validate(base)
        assert rt["status"] == "INVALID" and \
            "brokered_read_hash_mismatch:pr_status" in rt["errors"], rt
        prf.write_text(original, encoding="utf-8")

        # One hand-written file reused as all four reads (round-D exploit)
        # must refuse — distinct paths/raws/hashes, kind mismatch.
        union = tmp / "union.json"
        union.write_text(json.dumps({"kind": "pr_status", "ticket": ticket,
                                     "pr_id": PR_ID, "pipeline_id": PIPE_ID,
                                     "step_uuid": step, "state": "COMPLETED",
                                     "result": "SUCCESSFUL", "target_sha": src,
                                     "reset_sha": src, "destination_branch": "main",
                                     "destination_main_sha": dst, "source_sha": src,
                                     "source_branch": branch,
                                     "log": f"git reset --hard {src}",
                                     "steps": [{"uuid": step, "state": "COMPLETED",
                                                "result": "SUCCESSFUL"}]}),
                         encoding="utf-8")
        d = {**base, "brokered_reads": {k: {"path": str(union),
                                            "raw_path": str(union),
                                            "sha256": sha(union), "exit": 0,
                                            "command": reads[k]["command"],
                                            "broker": "bb.ps1"} for k in READ_KINDS}}
        r = validate(d)
        assert r["status"] == "INVALID", r
        assert "brokered_read_paths_not_distinct" in r["errors"], r
        assert "brokered_read_raw_paths_not_distinct" in r["errors"], r
        assert "brokered_read_hashes_not_distinct" in r["errors"], r
        assert any("kind_mismatch" in e for e in r["errors"]), r

        # Mutated-canonical helper: rewrites one canonical file (same raw).
        _n = [0]

        def with_read(rd_kind, **fields):
            _n[0] += 1
            f = tmp / f"bad_{rd_kind}_{_n[0]}.json"
            base_fields = json.loads(Path(reads[rd_kind]["path"]).read_text(encoding="utf-8"))
            for k, v in fields.items():
                if v is None and k in ("ticket", "kind"):
                    base_fields.pop(k, None)
                else:
                    base_fields[k] = v
            f.write_text(json.dumps(base_fields), encoding="utf-8")
            return {**base, "brokered_reads": {**reads, rd_kind: {
                "path": str(f), "raw_path": reads[rd_kind]["raw_path"],
                "sha256": sha(f), "exit": 0, "command": reads[rd_kind]["command"],
                "broker": "bb.ps1"}}}

        # Mismatched pr_id across reads breaks linkage.
        r = validate(with_read("pipeline_steps", pr_id=640))
        assert "pr_id_link_mismatch:pipeline_steps" in r["errors"], r
        r = validate(with_read("pr_commits", pr_id=640))
        assert "pr_id_link_mismatch:pr_commits" in r["errors"], r

        # C2 round-F exploit: a FORGED source/destination SHA refuses — the
        # receipt claim must equal the OBSERVED pr_commits SHA, and a canonical
        # pr_commits file whose SHA differs from its raw observation refuses.
        r = validate({**base, "source_sha": "f" * 40, "build_log_sha": "f" * 40,
                      "tested_head_sha": "f" * 40})
        assert "source_sha_link_mismatch:pr_commits" in r["errors"], r
        r = validate(with_read("pr_commits", source_sha="f" * 40))
        assert "source_sha_link_mismatch:pr_commits" in r["errors"], r
        r = validate(with_read("pr_commits", destination_main_sha="c" * 40))
        assert "destination_main_sha_link_mismatch:pr_commits" in r["errors"], r
        r = validate(with_read("pr_commits", source_branch="PROJ-999-other"))
        assert "pr_commits_source_branch_mismatch" in r["errors"], r

        # C2: a branch not keyed by the receipt ticket refuses.
        r = validate({**base, "branch": "spine-fix-758"})
        assert "branch_not_ticket_keyed" in r["errors"], r
        r = validate({**base, "branch": "PROJ-75-spine-fix"})
        assert "branch_not_ticket_keyed" in r["errors"], r

        # Nonzero or unrecorded subprocess exit refuses.
        d = {**base, "brokered_reads": {**reads, "ci_log": {**reads["ci_log"], "exit": 1}}}
        r = validate(d)
        assert "brokered_read_subprocess_failed:ci_log" in r["errors"], r
        noexit = {k: {kk: vv for kk, vv in v.items() if kk != "exit"}
                  for k, v in reads.items()}
        r = validate({**base, "brokered_reads": noexit})
        assert all(f"brokered_read_subprocess_failed:{k}" in r["errors"]
                   for k in READ_KINDS), r

        # Ticket/branch binding — ticket A's evidence cannot settle ticket B.
        r = validate(base, expected_ticket="PROJ-999")
        assert "ticket_binding_mismatch" in r["errors"], r
        r = validate(base, expected_branch="PROJ-999-other")
        assert "branch_binding_mismatch" in r["errors"], r
        r = validate({**base, "ticket": "EXAMPLE-758"})
        assert "ticket_invalid_format" in r["errors"], r
        for pop, code in (("ticket", "missing_fields:ticket"), ("branch", "branch_missing")):
            d = dict(base)
            d.pop(pop)
            assert any(code in e for e in validate(d)["errors"]), (pop, validate(d))

        # Round-E defect 4: relabelling only the OUTER ticket/branch refuses —
        # the reads themselves are bound to the original ticket/branch (C12).
        r = validate({**base, "ticket": "PROJ-999"})
        assert any(e.startswith("brokered_read_ticket_mismatch") for e in r["errors"]), r
        r = validate({**base, "branch": "PROJ-999-other"})
        assert "pr_status_source_branch_mismatch" in r["errors"], r

        # Read file without a `kind` field refuses.
        r = validate(with_read("pr_status", kind=None))
        assert "brokered_read_kind_missing:pr_status" in r["errors"], r

        # Remaining linkage negatives (mutated canonical vs same raw). The
        # pr_status/pipeline_steps SHA echoes fields are GONE (C2: no
        # caller-stamped SHAs), so SHA mutations there now refuse as
        # raw-derivation mismatches; the SHA linkage itself lives on the
        # OBSERVED pr_commits fields (checked above).
        cases = (
            (with_read("pr_status", destination_branch="develop"), "destination_branch_not_main"),
            (with_read("pr_status", destination_main_sha="c" * 40),
             "brokered_read_raw_derivation_mismatch:pr_status"),
            (with_read("pipeline_steps", target_sha="d" * 40),
             "brokered_read_raw_derivation_mismatch:pipeline_steps"),
            (with_read("pipeline_steps", state="IN_PROGRESS"), "pipeline_steps_state_not_completed"),
            (with_read("ci_log", reset_sha="e" * 40), "reset_sha_link_mismatch:ci_log"),
            (with_read("ci_log", step_uuid="00000000-0000-0000-0000-000000000000"), "step_uuid_link_mismatch:ci_log"),
            (with_read("ci_log", pipeline_id=9999), "pipeline_id_link_mismatch:ci_log"),
            (with_read("ci_log", log="nothing here"), "build_log_missing_full_reset_sha"),
        )
        for d, code in cases:
            r = validate(d)
            assert code in r["errors"], (code, r)

        # Round-E defect 3: hand-authored entries with a caller-supplied exit:0
        # and NO brokered shape (raw_path/command/broker) refuse.
        oldshape = {k: {"path": v["path"], "sha256": v["sha256"], "exit": 0}
                    for k, v in reads.items()}
        r = validate({**base, "brokered_reads": oldshape})
        assert r["status"] == "INVALID", r
        assert all(any(e.startswith(f"brokered_read_entry_incomplete:{k}")
                       for e in r["errors"]) for k in READ_KINDS), r

        # Round-E defect 2: a raw bb.ps1 JSON array passed unnormalized as the
        # canonical file is unparseable.
        arrf = tmp / "raw_array.json"
        arrf.write_text(Path(reads["pipeline_steps"]["raw_path"])
                        .read_text(encoding="utf-8"), encoding="utf-8")
        d = {**base, "brokered_reads": {**reads, "pipeline_steps": {
            "path": str(arrf), "raw_path": reads["pipeline_steps"]["raw_path"],
            "sha256": sha(arrf), "exit": 0,
            "command": reads["pipeline_steps"]["command"], "broker": "bb.ps1"}}}
        r = validate(d)
        assert r["status"] == "INVALID" and \
            "brokered_read_unparseable:pipeline_steps" in r["errors"], r

        # Round-E defect 1: DECLINED / MERGED PRs refuse (state must be OPEN).
        for st in ("DECLINED", "MERGED"):
            evx = live_reads(PR_ID, PIPE_ID, step, tmp / f"ev_{st}",
                             broker=make_broker(pr_state=st), ticket=ticket)
            r = validate({**base, "brokered_reads": evx["reads"]})
            assert r["status"] == "INVALID", (st, r)
            assert any(e.startswith("pr_status_state_not_open") for e in r["errors"]), (st, r)

        # Round-Q defect 2: allow_merged=True admits a MERGED pr_status — a
        # predecessor's already-delivered receipt, whose PR the owner has
        # MERGED (exactly when its delivered head becomes an ancestor of the
        # integration parent). The same MERGED receipt refuses without the
        # flag (a current PR's receipt still requires OPEN), DECLINED never
        # rides the flag, and live mode validates a MERGED receipt whose
        # fresh re-execution matches — and refuses it without the flag.
        evmg = live_reads(PR_ID, PIPE_ID, step, tmp / "ev_merged_pred",
                          broker=make_broker(pr_state="MERGED"), ticket=ticket)
        assert evmg["ok"] is True, evmg
        r = validate({**base, "brokered_reads": evmg["reads"]})
        assert r["status"] == "INVALID", r
        assert "pr_status_state_not_open:MERGED" in r["errors"], r
        assert validate({**base, "brokered_reads": evmg["reads"]},
                        allow_merged=True)["status"] == "VALID"
        r = validate({**base, "evidence_mode": "live",
                      "brokered_reads": evmg["reads"]}, mode="live",
                     broker=make_broker(pr_state="MERGED"), allow_merged=True)
        assert r["status"] == "VALID", r
        r = validate({**base, "evidence_mode": "live",
                      "brokered_reads": evmg["reads"]}, mode="live",
                     broker=make_broker(pr_state="MERGED"))
        assert r["status"] == "INVALID", r
        assert "pr_status_state_not_open:MERGED" in r["errors"], r
        evdc = live_reads(PR_ID, PIPE_ID, step, tmp / "ev_declined_pred",
                          broker=make_broker(pr_state="DECLINED"), ticket=ticket)
        assert validate({**base, "brokered_reads": evdc["reads"]},
                        allow_merged=True)["status"] == "INVALID"

        # Round-E defect 1: a PR whose source_branch belongs to another ticket
        # refuses even though every other field is consistent (both the
        # pr_status and the pr_commits observations see the foreign branch).
        evx = live_reads(PR_ID, PIPE_ID, step, tmp / "ev_otherbranch",
                         broker=make_broker(src_branch="PROJ-999-other"),
                         ticket=ticket)
        r = validate({**base, "brokered_reads": evx["reads"]})
        assert "pr_status_source_branch_mismatch" in r["errors"], r
        assert "pr_commits_source_branch_mismatch" in r["errors"], r

        # Round-E defect 4: cross-ticket and missing-ticket reads refuse.
        r = validate(with_read("ci_log", ticket="PROJ-999"))
        assert "brokered_read_ticket_mismatch:ci_log" in r["errors"], r
        r = validate(with_read("pipeline_steps", ticket=None))
        assert "brokered_read_ticket_missing:pipeline_steps" in r["errors"], r

        # Nonzero broker exit at live_reads level is recorded and refused
        # (including the pr_commits api read and the C6 pipeline_target read).
        for fk, fkind in (("pipeline-steps", "pipeline_steps"),
                          ("pullrequests", "pr_commits"),
                          ("pipelines", "pipeline_target")):
            evb = live_reads(PR_ID, PIPE_ID, step, tmp / f"ev_bad_{fkind}",
                             broker=make_broker(fail_kind=fk), ticket=ticket)
            assert evb["ok"] is False and fkind in evb["failed_kinds"], evb
            r = validate({**base, "brokered_reads": evb["reads"]})
            assert f"brokered_read_subprocess_failed:{fkind}" in r["errors"], (fk, r)

        # An api response without two 40-hex commit hashes is not a real
        # pr_commits observation and fails normalization.
        def bad_api_broker(argv):
            if "api" in argv:
                return 0, json.dumps({"id": PR_ID, "note": "no commit hashes"})
            return make_broker()(argv)
        evb = live_reads(PR_ID, PIPE_ID, step, tmp / "ev_bad_api_shape",
                         broker=bad_api_broker, ticket=ticket)
        assert evb["ok"] is False and "pr_commits" in evb["failed_kinds"], evb

        # A pr_commits command aimed at a different PR's path refuses.
        d = {**base, "brokered_reads": {**reads, "pr_commits": {
            **reads["pr_commits"],
            "command": reads["pr_commits"]["command"].replace(
                f"pullrequests/{PR_ID}", "pullrequests/640")}}}
        r = validate(d)
        assert "brokered_read_command_mismatch:pr_commits" in r["errors"], r

        # C6: a branch-targeted pipeline on the SAME source SHA refuses — the
        # pipeline_target read OBSERVES target.type/ref_type/ref.name instead
        # of a pullrequest, refuting the receipt's PR-pipeline claim while
        # every other observation stays consistent.
        evb = live_reads(PR_ID, PIPE_ID, step, tmp / "ev_branch_pipe",
                         broker=make_broker(pt_type="pipeline_ref_target",
                                            pt_ref_type="branch",
                                            pt_ref_name=branch), ticket=ticket)
        assert evb["ok"] is True, evb
        r = validate({**base, "brokered_reads": evb["reads"]})
        assert r["status"] == "INVALID", r
        assert r["errors"] == ["pipeline_target_not_pr_targeted:"
                               "PIPELINE_REF_TARGET"], r
        # C6: a mismatched target pullrequest id refuses.
        evm = live_reads(PR_ID, PIPE_ID, step, tmp / "ev_pt_pr_mismatch",
                         broker=make_broker(pt_pr_id=640), ticket=ticket)
        assert evm["ok"] is True, evm
        r = validate({**base, "brokered_reads": evm["reads"]})
        assert r["status"] == "INVALID", r
        assert r["errors"] == ["pipeline_target_pr_id_mismatch"], r
        # C1: a PR-targeted pipeline whose response exposes NO destination
        # commit cannot corroborate the binding and refuses fail-closed
        # (unobservable, never caller-stamped).
        evd = live_reads(PR_ID, PIPE_ID, step, tmp / "ev_pt_no_dst",
                         broker=make_broker(pt_dst_sha=False), ticket=ticket)
        assert evd["ok"] is True, evd
        r = validate({**base, "brokered_reads": evd["reads"]})
        assert r["status"] == "INVALID", r
        assert r["errors"] == ["pipeline_target_destination_sha_missing"], r
        # C1 (the contract's required case): ONLY the PR's observed
        # destination commit advances (the pr_commits read sees a NEW main
        # tip) while the pipeline_target bytes stay IDENTICAL (the green
        # pipeline ran against the OLDER main tip). The honest receipt
        # carries the NEW observed PR destination SHA — and the stale green
        # pipeline refuses it.
        adv = "b" * 40
        ev_adv = live_reads(PR_ID, PIPE_ID, step, tmp / "ev_pr_dst_advanced",
                            broker=make_broker(pc_dst_sha=adv), ticket=ticket)
        assert ev_adv["ok"] is True, ev_adv
        assert (Path(ev_adv["reads"]["pipeline_target"]["raw_path"]).read_bytes()
                == Path(reads["pipeline_target"]["raw_path"]).read_bytes()), \
            "pipeline_target bytes must be unchanged"
        r = validate({**base, "destination_main_sha": adv,
                      "brokered_reads": ev_adv["reads"]})
        assert r["status"] == "INVALID", r
        assert "pipeline_target_destination_sha_mismatch" in r["errors"], r
        # The mirror: a receipt still claiming the OLD destination while the
        # PR has advanced refuses on the pr_commits observation (C2).
        r = validate({**base, "brokered_reads": ev_adv["reads"]})
        assert r["status"] == "INVALID", r
        assert "destination_main_sha_link_mismatch:pr_commits" in r["errors"], r
        # C1 "BOTH": a pipeline whose observed destination commit disagrees
        # with the pr_commits observation refuses even though the receipt
        # claim matches the pr_commits side exactly.
        ev_both = live_reads(PR_ID, PIPE_ID, step, tmp / "ev_pt_vs_pc",
                             broker=make_broker(pt_dst_sha="c" * 40),
                             ticket=ticket)
        assert ev_both["ok"] is True, ev_both
        r = validate({**base, "brokered_reads": ev_both["reads"]})
        assert r["status"] == "INVALID", r
        assert "pipeline_target_destination_sha_mismatch" in r["errors"], r
        assert "pipeline_target_destination_sha_vs_pr_commits_mismatch" \
            in r["errors"], r
        # Round-L: green STEP rows alone are never enough — the pipeline-
        # LEVEL state/result are OBSERVED by the pipeline_target read and
        # must be COMPLETED/SUCCESSFUL. A pipeline resource that is
        # IN_PROGRESS refuses even when every step row is green, and the
        # receipt's stamped terminal claims disagree with the observation.
        evl = live_reads(PR_ID, PIPE_ID, step, tmp / "ev_pt_in_progress",
                         broker=make_broker(pt_state="IN_PROGRESS"),
                         ticket=ticket)
        assert evl["ok"] is True, evl
        st_fields, _ = parse_read_file(evl["reads"]["pipeline_steps"]["path"])
        assert st_fields["state"] == "COMPLETED" \
            and st_fields["result"] == "SUCCESSFUL", st_fields
        ptl_fields, _ = parse_read_file(evl["reads"]["pipeline_target"]["path"])
        assert ptl_fields["pipeline_state"] == "IN_PROGRESS", ptl_fields
        r = validate({**base, "brokered_reads": evl["reads"]})
        assert r["status"] == "INVALID", r
        assert "pipeline_target_state_not_completed:IN_PROGRESS" \
            in r["errors"], r
        assert "terminal_result_vs_pipeline_target_mismatch" in r["errors"], r
        # A COMPLETED pipeline whose RESULT is FAILED refuses too.
        evf = live_reads(PR_ID, PIPE_ID, step, tmp / "ev_pt_failed",
                         broker=make_broker(pt_result="FAILED"), ticket=ticket)
        assert evf["ok"] is True, evf
        r = validate({**base, "brokered_reads": evf["reads"]})
        assert r["status"] == "INVALID", r
        assert "pipeline_target_result_not_successful:FAILED" \
            in r["errors"], r
        assert "pipeline_result_vs_pipeline_target_mismatch" in r["errors"], r
        # An ABSENT state observation fails CLOSED (unobservable, never
        # caller-stamped), and a MALFORMED one (state.name present, result
        # absent) refuses on the missing half.
        evm = live_reads(PR_ID, PIPE_ID, step, tmp / "ev_pt_no_state",
                         broker=make_broker(pt_state=False, pt_result=False),
                         ticket=ticket)
        assert evm["ok"] is True, evm
        r = validate({**base, "brokered_reads": evm["reads"]})
        assert r["status"] == "INVALID", r
        assert "pipeline_target_state_not_completed:MISSING" in r["errors"], r
        assert "pipeline_target_result_not_successful:MISSING" \
            in r["errors"], r
        evh = live_reads(PR_ID, PIPE_ID, step, tmp / "ev_pt_half_state",
                         broker=make_broker(pt_result=False), ticket=ticket)
        assert evh["ok"] is True, evh
        r = validate({**base, "brokered_reads": evh["reads"]})
        assert r["status"] == "INVALID", r
        assert "pipeline_target_result_not_successful:MISSING" \
            in r["errors"], r
        assert "pipeline_target_state_not_completed" not in r["errors"], r
        # A GREEN observation with a DISAGREEING receipt claim refuses on
        # the claim-vs-observation binding as well as the top-level check.
        r = validate({**base, "terminal_result": "SUCCESSFUL"})
        assert "terminal_result_not_COMPLETED" in r["errors"], r
        assert "terminal_result_vs_pipeline_target_mismatch" in r["errors"], r
        r = validate({**base, "pipeline_result": "COMPLETED"})
        assert "pipeline_result_not_SUCCESSFUL" in r["errors"], r
        assert "pipeline_result_vs_pipeline_target_mismatch" in r["errors"], r
        # C1 live: a fresh observation whose pipeline ran against a different
        # destination commit than the recorded one refuses on re-execution.
        r = validate({**base, "evidence_mode": "live"}, mode="live",
                     broker=make_broker(pt_dst_sha="c" * 40))
        assert "live_reexecution_mismatch:pipeline_target" in r["errors"], r
        # C6: a missing pipeline_target read refuses (four reads are no longer
        # enough).
        r = validate({**base, "brokered_reads": {
            k: v for k, v in reads.items() if k != "pipeline_target"}})
        assert r["status"] == "INVALID", r
        assert "brokered_read_missing:pipeline_target" in r["errors"], r
        # C6: a hand-authored pipeline_target entry refuses — a canonical file
        # that is not the normalization of any real broker output (itself as
        # raw => unnormalized; a real raw of the wrong shape => not derivable
        # from raw).
        hand_pt = tmp / "hand_pipeline_target.json"
        hand_pt.write_text(json.dumps({
            "kind": "pipeline_target", "ticket": ticket,
            "pipeline_id": PIPE_ID, "build_number": PIPE_ID,
            "uuid": "{d2a0e6a0-1111-4222-8333-444455556666}",
            "target_type": "pipeline_pullrequest_target",
            "target_ref_type": None, "target_ref_name": None,
            "target_pr_id": PR_ID}), encoding="utf-8")
        for raw_path, code in (
            (str(hand_pt), "brokered_read_unnormalized:pipeline_target"),
            (reads["pr_commits"]["raw_path"],
             "brokered_read_not_derivable_from_raw:pipeline_target"),
        ):
            d = {**base, "brokered_reads": {**reads, "pipeline_target": {
                "path": str(hand_pt), "raw_path": raw_path,
                "sha256": sha(hand_pt), "exit": 0,
                "command": reads["pipeline_target"]["command"],
                "broker": "bb.ps1"}}}
            r = validate(d)
            assert r["status"] == "INVALID", (code, r)
            assert code in r["errors"], (code, r)
        # C6: a pipeline_target command aimed at a different pipeline refuses.
        d = {**base, "brokered_reads": {**reads, "pipeline_target": {
            **reads["pipeline_target"],
            "command": reads["pipeline_target"]["command"].replace(
                f"pipelines/{PIPE_ID}", "pipelines/9999")}}}
        r = validate(d)
        assert "brokered_read_command_mismatch:pipeline_target" in r["errors"], r

        # C4/C3 stack.json: destination may be a declared cluster parent only
        # with the cluster binding fields, the ticket IN the cluster's ticket
        # list, and a brokered final_pr read of an OPEN main-targeted
        # integration PR whose source is the cluster parent.
        stackf = tmp / "stack.json"
        stackf.write_text(json.dumps({"clusters": {
            "490-family": {"parent_branch": parent,
                           "tickets": ["PROJ-491", "PROJ-758"],
                           "final_integration_pr_destination": "main"}}}),
            encoding="utf-8")
        evp = live_reads(PR_ID, PIPE_ID, step, tmp / "ev_parent",
                         broker=make_broker(dst_branch=parent), ticket=ticket,
                         final_pr_id=FINAL_PR_ID)
        assert evp["ok"] is True and "final_pr" in evp["reads"], evp
        stacked = {**base, "brokered_reads": evp["reads"],
                   "stack_cluster": "490-family", "final_integration_pr_id": FINAL_PR_ID,
                   "final_integration_pr_destination": "main"}
        r = validate(stacked, stack_path=stackf)
        assert r["status"] == "VALID", r
        for mut, code in (
            ({"stack_cluster": "wrong-family"}, "stack_cluster_mismatch"),
            ({"final_integration_pr_id": ""}, "final_integration_pr_id_missing"),
            ({"final_integration_pr_destination": "develop"},
             "final_integration_pr_destination_not_main"),
        ):
            r = validate({**stacked, **mut}, stack_path=stackf)
            assert code in r["errors"], (mut, r)
        d = dict(stacked)
        d.pop("stack_cluster")
        r = validate(d, stack_path=stackf)
        assert "stack_cluster_mismatch" in r["errors"], r

        # C3: a ticket OUTSIDE the cluster's ticket list refuses.
        stackf2 = tmp / "stack_no_ticket.json"
        stackf2.write_text(json.dumps({"clusters": {
            "490-family": {"parent_branch": parent,
                           "tickets": ["PROJ-491", "PROJ-493"],
                           "final_integration_pr_destination": "main"}}}),
            encoding="utf-8")
        r = validate(stacked, stack_path=stackf2)
        assert "stack_ticket_not_in_cluster" in r["errors"], r

        # C3: a stacked receipt WITHOUT the final_pr brokered read refuses
        # (bare claims are not evidence).
        r = validate({**stacked, "brokered_reads": reads}, stack_path=stackf)
        assert "stacked_receipt_final_pr_read_missing" in r["errors"], r

        # C3: the integration PR must be OBSERVED OPEN, main-targeted, and cut
        # from the cluster parent branch.
        for kw, code in (
            ({"final_state": "MERGED"}, "final_pr_state_not_open"),
            ({"final_dst": "develop"}, "final_pr_destination_branch_not_main"),
            ({"final_src": "PROJ-999-other"},
             "final_pr_source_branch_not_cluster_parent"),
        ):
            evx = live_reads(PR_ID, PIPE_ID, step, tmp / f"ev_fp_{code}",
                             broker=make_broker(dst_branch=parent, **kw),
                             ticket=ticket, final_pr_id=FINAL_PR_ID)
            r = validate({**stacked, "brokered_reads": evx["reads"]},
                         stack_path=stackf)
            assert code in r["errors"], (kw, r)

        # Round-Q: the final integration PR still requires OPEN even under
        # allow_merged=True — only the receipt's own pr_status may be MERGED.
        evfm = live_reads(PR_ID, PIPE_ID, step, tmp / "ev_fp_open_merged_final",
                          broker=make_broker(dst_branch=parent,
                                             final_state="MERGED"),
                          ticket=ticket, final_pr_id=FINAL_PR_ID)
        r = validate({**stacked, "brokered_reads": evfm["reads"]},
                     stack_path=stackf, allow_merged=True)
        assert "final_pr_state_not_open" in r["errors"], r

        # C3: a final_pr read bound to a different integration PR id refuses.
        evx = live_reads(PR_ID, PIPE_ID, step, tmp / "ev_fp_id",
                         broker=make_broker(dst_branch=parent), ticket=ticket,
                         final_pr_id=FINAL_PR_ID)
        r = validate({**stacked, "final_integration_pr_id": 641,
                      "brokered_reads": evx["reads"]}, stack_path=stackf)
        assert "final_pr_id_link_mismatch" in r["errors"], r

        # "main" remains allowed when stack.json exists.
        assert validate(base, stack_path=stackf)["status"] == "VALID"

        # C11 live mode: re-execution must match the recorded reads.
        r = validate(base, mode="live", broker=make_broker())
        assert "evidence_mode_not_live" in r["errors"], r
        r = validate({**base, "evidence_mode": "live"}, mode="live",
                     broker=make_broker(pr_state="MERGED"))
        assert any(e.startswith("live_reexecution_mismatch") for e in r["errors"]), r
        r = validate({**base, "evidence_mode": "live"}, mode="live",
                     broker=make_broker(fail_kind="ci"))
        assert any(e.startswith("live_reexecution_failed") for e in r["errors"]), r
        r = validate({**base, "evidence_mode": "live"}, mode="live",
                     broker=make_broker(reset="f" * 40))
        assert any(e.startswith("live_reexecution_mismatch") for e in r["errors"]), r

        # C6 live: a fresh branch-targeted observation diverges from the
        # recorded PR-targeted one; a recorded branch target with a MATCHING
        # live broker still refuses on the observed target type (the re-read
        # agrees, so the refusal is the observed branch target itself).
        r = validate({**base, "evidence_mode": "live"}, mode="live",
                     broker=make_broker(pt_type="pipeline_ref_target",
                                        pt_ref_type="branch",
                                        pt_ref_name=branch))
        assert "live_reexecution_mismatch:pipeline_target" in r["errors"], r
        r = validate({**base, "evidence_mode": "live",
                      "brokered_reads": evb["reads"]}, mode="live",
                     broker=make_broker(pt_type="pipeline_ref_target",
                                        pt_ref_type="branch",
                                        pt_ref_name=branch))
        assert r["status"] == "INVALID", r
        assert r["errors"] == ["pipeline_target_not_pr_targeted:"
                               "PIPELINE_REF_TARGET"], r
        r = validate({**base, "evidence_mode": "live"}, mode="live",
                     broker=make_broker(pt_pr_id=640))
        assert "live_reexecution_mismatch:pipeline_target" in r["errors"], r
        # Round-L live: a fresh IN_PROGRESS/FAILED observation diverges from
        # the recorded green one; a recorded IN_PROGRESS observation with a
        # MATCHING live broker still refuses on the OBSERVED state itself.
        r = validate({**base, "evidence_mode": "live"}, mode="live",
                     broker=make_broker(pt_state="IN_PROGRESS"))
        assert "live_reexecution_mismatch:pipeline_target" in r["errors"], r
        r = validate({**base, "evidence_mode": "live"}, mode="live",
                     broker=make_broker(pt_result="FAILED"))
        assert "live_reexecution_mismatch:pipeline_target" in r["errors"], r
        r = validate({**base, "evidence_mode": "live",
                      "brokered_reads": evl["reads"]}, mode="live",
                     broker=make_broker(pt_state="IN_PROGRESS"))
        assert r["status"] == "INVALID", r
        assert "pipeline_target_state_not_completed:IN_PROGRESS" \
            in r["errors"], r
        assert "terminal_result_vs_pipeline_target_mismatch" in r["errors"], r

        # C2 live: a forged receipt SHA (claim != broker observation) refuses —
        # the recorded OBSERVED sha exposes the forged claim immediately (the
        # fresh re-execution agrees with the recorded reads, so the refusal is
        # the observed-vs-claim mismatch, plus the reset/log linkage errors).
        r = validate({**base, "evidence_mode": "live", "source_sha": "f" * 40,
                      "build_log_sha": "f" * 40, "tested_head_sha": "f" * 40},
                     mode="live", broker=make_broker())
        assert r["status"] == "INVALID", r
        assert "source_sha_link_mismatch:pr_commits" in r["errors"], r
        # A diverging live pr_commits observation refuses.
        r = validate({**base, "evidence_mode": "live"}, mode="live",
                     broker=make_broker(pc_src_sha="f" * 40))
        assert "live_reexecution_mismatch:pr_commits" in r["errors"], r
        r = validate({**base, "evidence_mode": "live"}, mode="live",
                     broker=make_broker(pc_dst_sha="c" * 40))
        assert "live_reexecution_mismatch:pr_commits" in r["errors"], r

        # C3 live: the stacked receipt re-reads the integration PR; a
        # nonexistent/unreadable integration PR, or one that is not OPEN /
        # not main-targeted / not cut from the parent, refuses.
        r = validate({**stacked, "evidence_mode": "live"}, mode="live",
                     broker=make_broker(dst_branch=parent), stack_path=stackf)
        assert r["status"] == "VALID", r
        r = validate({**stacked, "evidence_mode": "live"}, mode="live",
                     broker=make_broker(dst_branch=parent, final_fail=True),
                     stack_path=stackf)
        assert any(e.startswith("live_reexecution_failed") for e in r["errors"]), r
        for kw, code in (
            ({"final_state": "DECLINED"}, "live_final_pr_state_not_open"),
            ({"final_dst": "develop"}, "live_final_pr_destination_branch_not_main"),
            ({"final_src": "PROJ-999-other"},
             "live_final_pr_source_branch_not_cluster_parent"),
        ):
            r = validate({**stacked, "evidence_mode": "live"}, mode="live",
                         broker=make_broker(dst_branch=parent, **kw),
                         stack_path=stackf)
            assert code in r["errors"], (kw, r)
            assert any(e.startswith("live_reexecution_mismatch") for e in r["errors"]), (kw, r)

        # C0 (round-I): an injected broker is SELFTEST-ONLY. With the marker
        # removed (production mode), live_reads and validate must refuse an
        # injected callable BEFORE it is ever invoked, and a live result is
        # never labelled live-brokered (nothing ran). With the marker set the
        # same injection is permitted again.
        os.environ.pop("ARGUS_SELFTEST", None)
        try:
            spy_calls = []

            def spy_broker(argv):
                spy_calls.append(list(argv))
                return 0, "{}"

            prod_dir = tmp / "prod_gate"
            lrp = live_reads(PR_ID, PIPE_ID, step, prod_dir,
                             broker=spy_broker, ticket=ticket)
            assert lrp["ok"] is False, lrp
            assert lrp.get("reason") == \
                "injected_callback_not_permitted_in_production", lrp
            assert sorted(lrp["failed_kinds"]) == sorted(READ_KINDS), lrp
            assert lrp["reads"] == {}, lrp
            assert spy_calls == [], spy_calls
            assert not prod_dir.exists(), prod_dir
            rp = validate({**base, "evidence_mode": "live"}, mode="live",
                          broker=spy_broker)
            assert rp["status"] == "INVALID", rp
            assert rp["errors"] == \
                ["injected_callback_not_permitted_in_production"], rp
            assert spy_calls == [], spy_calls
            assert "NOT live-brokered" in rp["note"], rp
            assert "re-executed live and matched" not in rp["note"], rp
            # Offline mode refuses the injected callable the same way: a
            # callable broker is never permitted in production, even one
            # that offline mode would not use.
            ro = validate(base, broker=spy_broker)
            assert ro["status"] == "INVALID", ro
            assert ro["errors"] == \
                ["injected_callback_not_permitted_in_production"], ro
            assert spy_calls == [], spy_calls
        finally:
            os.environ["ARGUS_SELFTEST"] = selftest_gate.BASE
        # Marker restored: the same injected broker shape is permitted again.
        evg = live_reads(PR_ID, PIPE_ID, step, tmp / "ev_marker_back",
                         broker=make_broker(), ticket=ticket)
        assert evg["ok"] is True and evg["failed_kinds"] == [], evg

        # C13: out-dirs outside the scaffold root / OS temp, or in synced or
        # production locations, refuse before any write.
        for bad_dir in ("C:/Dev/worktrees/evil", "C:/Dev/gitdirs/x",
                        str(REPO / "receipts" / "evil"),
                        "C:/Users/x/OneDrive - example-org/Documents/evil",
                        "\\\\share\\example-finance-share\\evil",
                        "C:/Dev/scratch/not-the-spine-root/ev"):
            try:
                live_reads(PR_ID, PIPE_ID, step, bad_dir,
                           broker=make_broker(), ticket=ticket)
                raise AssertionError(f"out-dir not refused: {bad_dir}")
            except ValueError:
                pass

        # Round-Q defect 1: an out-dir that CANNOT be created (here: an
        # existing FILE) is a controlled {"ok": False} refusal — never an
        # unhandled FileExistsError/OSError out of live_reads().
        blocker = tmp / "out_dir_blocker.txt"
        blocker.write_text("not a directory", encoding="utf-8")
        lrb = live_reads(PR_ID, PIPE_ID, step, blocker,
                         broker=make_broker(), ticket=ticket)
        assert lrb["ok"] is False and lrb["reads"] == {}, lrb
        assert sorted(lrb["failed_kinds"]) == sorted(READ_KINDS), lrb
        assert str(lrb.get("reason", "")).startswith("out_dir_not_created"), lrb

        # CLI: --live assembles a receipt from real (normalized) brokered reads
        # via the default subprocess broker; SHAs are OBSERVED (optional claims
        # must match), and exit 0 only if VALID.
        def make_fake_run(dest="main", branch_name=branch, src_sha=src,
                          dst_sha=dst, pt_type="pipeline_pullrequest_target",
                          pt_pr_id=PR_ID, pt_ref_type=None, pt_ref_name=None,
                          pt_dst_sha=None, pt_state="COMPLETED",
                          pt_result="SUCCESSFUL"):
            def fake_run(cmd, **kw):
                class R:
                    pass
                r = R()
                if "api" in cmd:
                    if any("/pipelines/" in str(t) for t in cmd):
                        # C6: the pipeline resource with its target fields;
                        # C1: a PR target carries destination_commit.hash (the
                        # tip commit of the PR's destination branch at
                        # pipeline time); round-L: the pipeline-level state
                        # object (state.name/state.result.name). pt_dst_sha=None
                        # follows the PR's observed destination (dst_sha);
                        # pt_dst_sha=False makes it unobservable; a branch
                        # target carries none. pt_state/pt_result falsy omits
                        # the state piece (unobservable, fail-closed).
                        tgt = {"type": pt_type}
                        if pt_ref_type is not None:
                            tgt["ref_type"] = pt_ref_type
                        if pt_ref_name is not None:
                            tgt["ref"] = {"name": pt_ref_name}
                        if pt_pr_id is not None:
                            tgt["pullrequest"] = {"id": pt_pr_id}
                        if pt_type == "pipeline_pullrequest_target" \
                                and pt_dst_sha is not False:
                            tgt["destination_commit"] = {
                                "hash": pt_dst_sha if pt_dst_sha is not None
                                else dst_sha}
                        body = {
                            "build_number": PIPE_ID,
                            "uuid": "{d2a0e6a0-1111-4222-8333-444455556666}",
                            "target": tgt}
                        st = {}
                        if pt_state:
                            st["name"] = pt_state
                        if pt_result:
                            st["result"] = {"name": pt_result}
                        if st:
                            body["state"] = st
                        r.returncode, r.stderr = 0, ""
                        r.stdout = json.dumps(body)
                    else:
                        r.returncode, r.stderr = 0, ""
                        r.stdout = json.dumps({
                            "id": PR_ID,
                            "source": {"branch": {"name": branch_name},
                                       "commit": {"hash": src_sha}},
                            "destination": {"branch": {"name": dest},
                                            "commit": {"hash": dst_sha}}})
                elif "pr-get" in cmd:
                    prid = cmd[cmd.index("pr-get") + 1]
                    if str(prid) == str(FINAL_PR_ID):
                        r.returncode, r.stderr = 0, ""
                        r.stdout = json.dumps({
                            "id": FINAL_PR_ID, "title": "integration",
                            "state": "OPEN",
                            "source": {"branch": {"name": "PROJ-490-integration"}},
                            "destination": {"branch": {"name": "main"}}})
                    else:
                        r.returncode, r.stderr = 0, ""
                        r.stdout = json.dumps({
                            "id": PR_ID, "title": "PROJ-758 spine",
                            "state": "OPEN", "description": "round E",
                            "source": {"branch": {"name": branch_name}},
                            "destination": {"branch": {"name": dest}},
                            "created_on": "2026-11-10T00:00:00Z",
                            "updated_on": "2026-11-10T01:00:00Z",
                            "author": {"display_name": "fix pod"},
                            "links": {"html": {"href": "https://example/x"}}})
                elif "pipeline-steps" in cmd:
                    r.returncode, r.stderr = 0, ""
                    r.stdout = json.dumps([
                        {"uuid": "{%s}" % step, "name": "hermetic",
                         "state": {"name": "COMPLETED",
                                   "result": {"name": "SUCCESSFUL"}},
                         "started_on": "2026-11-10T00:00:00Z",
                         "completed_on": "2026-11-10T00:05:00Z"}])
                else:
                    r.returncode, r.stderr = 0, ""
                    r.stdout = f"[00:01] git reset --hard {src_sha}\n[00:02] green\n"
                return r
            return fake_run

        def bad_run(cmd, **kw):
            r = make_fake_run()(cmd, **kw)
            if "pipeline-steps" in cmd:
                r.returncode, r.stderr = 1, "boom"
            return r

        cli_cmds = []

        def recording_run(cmd, **kw):
            cli_cmds.append(list(cmd))
            return make_fake_run()(cmd, **kw)

        subprocess.run = recording_run
        try:
            # PERSISTENCE (WAVE 17): every exit-0 --live invocation below names
            # an explicit temp --receipt-out, so this selftest never writes into
            # the real scaffold's receipts/ directory. The default target is
            # exercised separately against a temp scaffold copy.
            live_base = ["validate_receipt.py", "--live", "--pr-id", str(PR_ID),
                         "--pipeline-id", str(PIPE_ID), "--step-uuid", step,
                         "--out-dir", str(tmp / "live4"), "--ticket", ticket,
                         "--branch", branch, "--init-epoch", base["init_epoch"]]
            live_args = live_base + ["--receipt-out",
                                     str(tmp / "cli_receipts" /
                                         f"{ticket}.json")]
            sys.argv = live_args + ["--expected-ticket", ticket,
                                    "--expected-branch", branch]
            with redirect_stdout(io.StringIO()):
                assert main() == 0
            # C0: --live uses the REAL broker path — main() passes no broker=
            # callback, so every read goes through the bb.ps1 subprocess argv
            # (_real_broker -> subprocess.run).
            assert cli_cmds and all(
                any("bb.ps1" in str(t) for t in c) for c in cli_cmds), cli_cmds
            assert any("pr-get" in c for c in cli_cmds), cli_cmds
            assert any("pipeline-steps" in c for c in cli_cmds), cli_cmds
            # Correct explicit SHA claims are accepted (they match observation).
            sys.argv = live_args + ["--source-sha", src,
                                    "--destination-main-sha", dst,
                                    "--expected-ticket", ticket]
            with redirect_stdout(io.StringIO()):
                assert main() == 0
            # A FORGED source SHA claim refuses even though the broker
            # observation is consistent.
            sys.argv = live_args + ["--source-sha", "f" * 40]
            with redirect_stdout(io.StringIO()):
                assert main() == 2
            sys.argv = live_args + ["--expected-ticket", "PROJ-999"]
            with redirect_stdout(io.StringIO()):
                assert main() == 2
            sys.argv = ["validate_receipt.py", "--live"]
            with redirect_stdout(io.StringIO()):
                assert main() == 2
            # --final-pr-id and --stack-cluster must be given together.
            sys.argv = live_args + ["--final-pr-id", str(FINAL_PR_ID)]
            with redirect_stdout(io.StringIO()):
                assert main() == 2
            # A nonzero broker subprocess exit makes --live exit 2.
            subprocess.run = bad_run
            sys.argv = live_args
            with redirect_stdout(io.StringIO()):
                assert main() == 2
            # A forbidden out-dir makes --live exit 2 before any write.
            subprocess.run = make_fake_run()
            sys.argv = ["validate_receipt.py", "--live", "--pr-id", str(PR_ID),
                        "--pipeline-id", str(PIPE_ID), "--step-uuid", step,
                        "--out-dir", "C:/Dev/worktrees/evil", "--ticket", ticket,
                        "--branch", branch]
            with redirect_stdout(io.StringIO()):
                assert main() == 2
            # C6: --live with a branch-targeted pipeline exits 2 even though
            # every other observation (SHAs, PR, steps, log) is consistent.
            subprocess.run = make_fake_run(pt_type="pipeline_ref_target",
                                           pt_ref_type="branch",
                                           pt_ref_name=branch, pt_pr_id=None)
            sys.argv = live_args
            with redirect_stdout(io.StringIO()):
                assert main() == 2
            # C6: --live with a mismatched target pr_id exits 2.
            subprocess.run = make_fake_run(pt_pr_id=640)
            with redirect_stdout(io.StringIO()):
                assert main() == 2
            # C1: --live where ONLY the PR's observed destination commit
            # advances while the pipeline_target response bytes stay
            # unchanged (the green pipeline ran against the older main tip)
            # exits 2 — the assembled receipt carries the NEW observed PR
            # destination SHA, which the stale pipeline cannot corroborate.
            subprocess.run = make_fake_run(dst_sha="b" * 40, pt_dst_sha=dst)
            sys.argv = live_args
            with redirect_stdout(io.StringIO()):
                assert main() == 2
            # C1: --live with a PR-targeted pipeline exposing no destination
            # commit (unobservable) exits 2.
            subprocess.run = make_fake_run(pt_dst_sha=False)
            sys.argv = live_args
            with redirect_stdout(io.StringIO()):
                assert main() == 2
            # Round-L: --live with an IN_PROGRESS pipeline resource exits 2.
            # The receipt's terminal_result/pipeline_result are ASSEMBLED
            # from the OBSERVED pipeline-level state (no stamped literals):
            # the observed IN_PROGRESS flows into the receipt (hence
            # terminal_result_not_COMPLETED too) while the step rows stay
            # green — exactly the defect's scenario, now refused.
            cli_out = io.StringIO()
            subprocess.run = make_fake_run(pt_state="IN_PROGRESS")
            sys.argv = live_args
            with redirect_stdout(cli_out):
                assert main() == 2
            cli_txt = cli_out.getvalue()
            assert "pipeline_target_state_not_completed:IN_PROGRESS" \
                in cli_txt, cli_txt
            assert "terminal_result_not_COMPLETED" in cli_txt, cli_txt
            # --live with a FAILED pipeline result exits 2.
            subprocess.run = make_fake_run(pt_result="FAILED")
            sys.argv = live_args
            with redirect_stdout(io.StringIO()):
                assert main() == 2
            # --live with NO observable pipeline state exits 2 fail-closed.
            subprocess.run = make_fake_run(pt_state=False, pt_result=False)
            sys.argv = live_args
            with redirect_stdout(io.StringIO()):
                assert main() == 2
            subprocess.run = make_fake_run()
            # Stacked --live: ticket 494 rides the real stack.json 490-family
            # cluster; the integration PR (640) is read and re-read.
            stacked_receipt_out = tmp / "cli_receipts" / "PROJ-494.json"
            sys.argv = ["validate_receipt.py", "--live", "--pr-id", str(PR_ID),
                        "--pipeline-id", str(PIPE_ID), "--step-uuid", step,
                        "--out-dir", str(tmp / "live_stacked"),
                        "--ticket", "PROJ-494", "--branch", "PROJ-494-cli",
                        "--init-epoch", base["init_epoch"],
                        "--final-pr-id", str(FINAL_PR_ID),
                        "--stack-cluster", "490-family",
                        "--receipt-out", str(stacked_receipt_out),
                        "--expected-ticket", "PROJ-494"]
            subprocess.run = make_fake_run(dest="PROJ-490-integration",
                                           branch_name="PROJ-494-cli")
            with redirect_stdout(io.StringIO()):
                assert main() == 0
            # A nonexistent/unreadable integration PR makes --live exit 2.
            def final_fail_run(cmd, **kw):
                r = make_fake_run(dest="PROJ-490-integration",
                                  branch_name="PROJ-494-cli")(cmd, **kw)
                if "pr-get" in cmd and \
                        str(cmd[cmd.index("pr-get") + 1]) == str(FINAL_PR_ID):
                    r.returncode, r.stderr = 1, "no such pull request"
                return r
            subprocess.run = final_fail_run
            with redirect_stdout(io.StringIO()):
                assert main() == 2

            # ------------------------------------------------------------------
            # PERSISTENCE (WAVE 17): --receipt-out writes the ASSEMBLED receipt
            # only after validate() returns VALID, atomically, inside the
            # scaffold-root / OS-temp allowlist, and never on INVALID.
            # ------------------------------------------------------------------
            subprocess.run = make_fake_run()
            # Happy path: an explicit target inside the OS temp dir is written,
            # carries the OBSERVED SHAs, and revalidates offline AND live. A
            # DEDICATED --out-dir keeps these canonical files from being
            # overwritten by the other CLI cases below (the persisted receipt
            # records their hashes).
            happy_args = ["validate_receipt.py", "--live", "--pr-id", str(PR_ID),
                          "--pipeline-id", str(PIPE_ID), "--step-uuid", step,
                          "--out-dir", str(tmp / "live_persist"),
                          "--ticket", ticket, "--branch", branch,
                          "--init-epoch", base["init_epoch"]]
            happy_out = tmp / "persist" / f"{ticket}.json"
            sys.argv = happy_args + ["--expected-ticket", ticket,
                                     "--receipt-out", str(happy_out)]
            cli_out = io.StringIO()
            with redirect_stdout(cli_out):
                assert main() == 0
            payload = json.loads(cli_out.getvalue())
            assert payload["receipt_out"] == str(happy_out), payload
            assert payload["receipt_written"] is True, payload
            assert payload["validation"]["status"] == "VALID", payload
            assert happy_out.is_file(), payload
            persisted = json.loads(happy_out.read_text(encoding="utf-8"))
            assert persisted["ticket"] == ticket, persisted
            assert persisted["branch"] == branch, persisted
            assert persisted["evidence_mode"] == "live", persisted
            assert persisted["source_sha"] == src, persisted
            assert persisted["destination_main_sha"] == dst, persisted
            assert sorted(persisted["brokered_reads"]) == sorted(READ_KINDS), persisted
            assert validate(persisted, expected_ticket=ticket)["status"] == "VALID"
            # Live revalidation through a broker that reproduces the CLI's
            # subprocess outputs exactly (same argv -> same normalized fields).

            def cli_broker(argv):
                r = make_fake_run()(list(argv))
                return r.returncode, (r.stdout or "")

            livev = validate(persisted, expected_ticket=ticket,
                             expected_branch=branch, mode="live",
                             broker=cli_broker)
            assert livev["status"] == "VALID", livev["errors"]
            # Atomic: the serialized receipt is the only entry in the directory
            # (no .tmp sibling survives) and the bytes are the full document.
            assert [p.name for p in happy_out.parent.iterdir()] == [happy_out.name], \
                list(happy_out.parent.iterdir())
            assert happy_out.read_text(encoding="utf-8").rstrip().endswith("}")

            # The DEFAULT target is <scaffold_root>/receipts/<ticket>.json —
            # the exact path scripts/derive_predecessor_shas.py reads. Point
            # the module's ROOT at a temp scaffold copy so the default path is
            # exercised without touching the real scaffold.
            assert _default_receipt_out(ticket) == ROOT / "receipts" / f"{ticket}.json"
            scaffold_receipt_before = (ROOT / "receipts" / f"{ticket}.json").exists()
            fake_root = tmp / "scaffold_copy"
            (fake_root / "receipts").mkdir(parents=True)
            saved_root = globals()["ROOT"]
            globals()["ROOT"] = fake_root
            try:
                sys.argv = live_base + ["--expected-ticket", ticket]
                cli_out = io.StringIO()
                with redirect_stdout(cli_out):
                    assert main() == 0
                default_path = fake_root / "receipts" / f"{ticket}.json"
                assert default_path.is_file(), cli_out.getvalue()
                assert json.loads(cli_out.getvalue())["receipt_out"] \
                    == str(default_path), cli_out.getvalue()
                assert json.loads(default_path.read_text(
                    encoding="utf-8"))["ticket"] == ticket
            finally:
                globals()["ROOT"] = saved_root
            # the default wrote the temp copy only — the real scaffold receipt
            # state is unchanged (no receipt appears or disappears there).
            real_receipt = ROOT / "receipts" / f"{ticket}.json"
            assert real_receipt.exists() is scaffold_receipt_before, \
                "selftest must never write a receipt into the real scaffold"

            # INVALID is NEVER persisted: an IN_PROGRESS pipeline resource
            # refuses live validation and leaves no file and no parent dir.
            never = tmp / "persist_never" / f"{ticket}.json"
            subprocess.run = make_fake_run(pt_state="IN_PROGRESS")
            sys.argv = live_args + ["--receipt-out", str(never)]
            cli_out = io.StringIO()
            with redirect_stdout(cli_out):
                assert main() == 2
            never_payload = json.loads(cli_out.getvalue())
            assert never_payload["validation"]["status"] == "INVALID", never_payload
            assert never_payload["receipt_written"] is False, never_payload
            assert never_payload["receipt_out"] == str(never), never_payload
            assert not never.exists(), cli_out.getvalue()
            assert not never.parent.exists(), cli_out.getvalue()
            # ... and neither is a FORGED-SHA refusal (claim != observation),
            # nor an INVALID assembled receipt written over an existing file:
            # the earlier VALID file must survive byte-identical.
            before_bytes = happy_out.read_bytes()
            subprocess.run = make_fake_run()
            sys.argv = happy_args + ["--source-sha", "f" * 40,
                                     "--receipt-out", str(happy_out)]
            with redirect_stdout(io.StringIO()):
                assert main() == 2
            assert happy_out.read_bytes() == before_bytes, "INVALID overwrote a receipt"

            # Outside-root / traversal / foreign-ticket targets refuse with a
            # controlled receipt_out_refused BEFORE any brokered read, and
            # write nothing.
            cli_cmds.clear()
            for bad, code in (
                ("C:/Dev/worktrees/evil/" + f"{ticket}.json", "out_dir"),
                ("C:/Dev/gitdirs/" + f"{ticket}.json", "out_dir"),
                (str(REPO / "receipts" / f"{ticket}.json"), "out_dir"),
                ("C:/Users/x/OneDrive - example-org/Documents/"
                 + f"{ticket}.json", "out_dir"),
                (str(tmp / ".." / f"{ticket}.json"), "path_traversal"),
                (str(tmp / "PROJ-999.json"), "ticket_component_mismatch"),
                (str(tmp / "PROJ-999" / f"{ticket}.json"),
                 "ticket_component_mismatch"),
                (str(tmp / "EXAMPLE-999" / f"{ticket}.json"),
                 "ticket_component_invalid"),
                (str(tmp / "receipt.json"), "filename_not_ticket"),
            ):
                sys.argv = live_args + ["--receipt-out", bad]
                cli_out = io.StringIO()
                with redirect_stdout(cli_out):
                    assert main() == 2
                txt = cli_out.getvalue()
                assert "receipt_out_refused" in txt, txt
                assert code in txt, (bad, txt)
                assert not Path(bad).exists(), bad
            assert cli_cmds == [], ("refusal must precede every brokered read",
                                    cli_cmds[:2])
            # A non-ticket --ticket never yields a lawful receipt file name.
            sys.argv = ["validate_receipt.py", "--live", "--pr-id", str(PR_ID),
                        "--pipeline-id", str(PIPE_ID), "--step-uuid", step,
                        "--out-dir", str(tmp / "live4"), "--ticket", "EXAMPLE-758",
                        "--branch", "EXAMPLE-758-x", "--init-epoch", base["init_epoch"],
                        "--receipt-out", str(tmp / "persist" / "EXAMPLE-758.json")]
            cli_out = io.StringIO()
            with redirect_stdout(cli_out):
                assert main() == 2
            assert "receipt_out_refused:ticket_invalid" in cli_out.getvalue(), \
                cli_out.getvalue()

            # Unit: _check_receipt_out refuses the same classes directly, and
            # _write_receipt_atomic leaves no temp sibling and no partial bytes
            # when the target cannot be replaced (an existing directory).
            for bad, code in (
                ("C:/Dev/worktrees/evil/" + f"{ticket}.json", "out_dir"),
                (str(tmp / ".." / f"{ticket}.json"), "path_traversal"),
                (str(tmp / "PROJ-999.json"), "ticket_component_mismatch"),
                (str(tmp / "PROJ-999" / f"{ticket}.json"),
                 "ticket_component_mismatch"),
                (str(tmp / "EXAMPLE-999" / f"{ticket}.json"),
                 "ticket_component_invalid"),
            ):
                try:
                    _check_receipt_out(bad, ticket)
                    raise AssertionError(f"receipt-out not refused: {bad}")
                except ValueError as e:
                    assert str(e).startswith("receipt_out_refused:"), (bad, e)
                    assert code in str(e), (bad, e)
            okp = _check_receipt_out(tmp / "unit" / f"{ticket}.json", ticket)
            assert okp == tmp / "unit" / f"{ticket}.json", okp
            assert _check_receipt_out(_default_receipt_out(ticket),
                                      ticket) == _default_receipt_out(ticket)
            occupied = tmp / f"{ticket}.json"
            occupied.mkdir()
            try:
                _write_receipt_atomic({"ticket": ticket}, occupied)
                raise AssertionError("write onto an existing directory must fail")
            except OSError:
                pass
            assert [p.name for p in tmp.iterdir()
                    if p.name.startswith(f"{ticket}.json.")] == [], \
                "no temp sibling may survive a failed write"
            # The CLI maps that write failure to a controlled refusal (exit 2),
            # never a traceback and never a VALID-with-no-receipt exit 0.
            sys.argv = live_args + ["--receipt-out", str(occupied)]
            cli_out = io.StringIO()
            with redirect_stdout(cli_out):
                assert main() == 2
            wf = json.loads(cli_out.getvalue())
            assert wf["validation"]["status"] == "VALID", wf
            assert wf["receipt_written"] is False, wf
            assert any(x.startswith("receipt_out_write_failed")
                       for x in wf["errors"]), wf
        finally:
            subprocess.run = real_run

        # CLI: offline validation with expected ticket/branch binding.
        recf = tmp / "receipt.json"
        recf.write_text(json.dumps(base), encoding="utf-8")
        sys.argv = ["validate_receipt.py", str(recf), "--expected-ticket", ticket,
                    "--expected-branch", branch]
        with redirect_stdout(io.StringIO()):
            assert main() == 0
        sys.argv = ["validate_receipt.py", str(recf), "--expected-ticket", "PROJ-999"]
        with redirect_stdout(io.StringIO()):
            assert main() == 2
        # --receipt-out is a --live-only promise (there is no ASSEMBLED receipt
        # on the receipt-file path): the combination refuses, writes nothing.
        off_out = tmp / "offline_receipt_out" / f"{ticket}.json"
        sys.argv = ["validate_receipt.py", str(recf),
                    "--receipt-out", str(off_out)]
        cli_out = io.StringIO()
        with redirect_stdout(cli_out):
            assert main() == 2
        assert json.loads(cli_out.getvalue())["errors"] == \
            ["receipt_out_requires_live"], cli_out.getvalue()
        assert not off_out.exists() and not off_out.parent.exists()

        # Round-Q defect 1: a MISSING receipt path is a structured INVALID
        # (exit 2), never an uncaught FileNotFoundError traceback; so is an
        # unreadable one (a directory).
        sys.argv = ["validate_receipt.py", str(tmp / "no_such_receipt.json")]
        miss_out = io.StringIO()
        with redirect_stdout(miss_out):
            assert main() == 2
        assert json.loads(miss_out.getvalue()) == \
            {"status": "INVALID", "errors": ["receipt_unreadable"]}, \
            miss_out.getvalue()
        sys.argv = ["validate_receipt.py", str(tmp)]
        dir_out = io.StringIO()
        with redirect_stdout(dir_out):
            assert main() == 2
        assert json.loads(dir_out.getvalue()) == \
            {"status": "INVALID", "errors": ["receipt_unreadable"]}, \
            dir_out.getvalue()

        print("validate_receipt selftest: PASS (C0: an injected broker= "
              "callable is permitted ONLY under ARGUS_SELFTEST=1 — in "
              "production live_reads and validate refuse it with "
              "injected_callback_not_permitted_in_production before any "
              "read runs or is labelled live-brokered, and --live CLI uses "
              "the real bb.ps1 subprocess; C2: FOURTH read pr_commits via "
              "bb.ps1 api observing the PR's source/destination commit SHAs, "
              "no caller-stamped SHAs anywhere, receipt SHAs must equal the "
              "observed ones, branch must be ticket-keyed; C6: FIFTH read "
              "pipeline_target via bb.ps1 api observing the pipeline "
              "resource's target - the pipeline must be PR-targeted "
              "(pipeline_pullrequest_target) with the OBSERVED target "
              "pullrequest id equal to the receipt's pr_id, so a branch build "
              "on the same source SHA refuses; C1: the pipeline_target read "
              "OBSERVES the pipeline's destination commit "
              "(target.destination_commit.hash) and it must equal BOTH the "
              "receipt's destination_main_sha AND the pr_commits OBSERVED "
              "destination SHA — a stale green pipeline from an older main "
              "refuses the moment the PR destination advances (pipeline "
              "bytes unchanged), an unobservable destination commit refuses "
              "fail-closed, and disagreeing broker observations refuse; "
              "round-L: the pipeline_target read OBSERVES the pipeline-LEVEL "
              "state/result (state.name/state.result.name in the api fields "
              "query) and validate() requires COMPLETED/SUCCESSFUL observed "
              "— green step rows with an IN_PROGRESS/FAILED pipeline "
              "resource refuse (pipeline_target_state_not_completed / "
              "pipeline_target_result_not_successful, MISSING when "
              "unobservable), receipt terminal claims that disagree with the "
              "observation refuse (terminal_result_vs_pipeline_target_"
              "mismatch / pipeline_result_vs_pipeline_target_mismatch), "
              "recorded AND live, and --live assembles terminal_result/"
              "pipeline_result from the OBSERVED values instead of stamping "
              "literals; "
              "C3: stacked tickets "
              "must be in the stack.json cluster, the integration PR is a "
              "brokered final_pr read (OPEN, main-targeted, cut from the "
              "cluster parent) re-read live; C11: live_reads pr-get/"
              "pipeline-steps/ci-log/api normalization with raw+canonical "
              "files, exact argv, exit enforced, C0-gated broker injection; C12: "
              "ticket-bound reads, state OPEN, source_branch bound; C4 "
              "destination main or cluster parent; live mode re-executes ALL "
              "reads and requires equality; offline VALID is a wiring check; "
              "C13 out-dir confinement plus a controlled {ok:False} "
              "out_dir_not_created refusal when the out-dir cannot be created "
              "(round-Q); round-Q: a missing/unreadable receipt path is a "
              "structured receipt_unreadable refusal (exit 2, no traceback), "
              "and validate(allow_merged=True) admits a MERGED pr_status for "
              "a predecessor's already-delivered receipt while the final "
              "integration PR still requires OPEN and DECLINED still refuses "
              "(without the flag MERGED refuses, recorded AND live); "
              "refused: DECLINED/MERGED, cross-branch "
              "source, cross-ticket + missing-ticket reads, outer-field "
              "relabelling, hand-authored no-broker entries, raw JSON array "
              "unnormalized, nonzero/missing exits, diverging live broker, "
              "forged source/destination SHAs (recorded AND live), branch-"
              "targeted and mismatched-target pipelines (recorded AND live), "
              "missing and hand-authored pipeline_target reads, same-file-"
              "all-reads, broken linkage, tampered/stale/missing reads, "
              "tickets outside the cluster, unread/closed/wrong-target "
              "integration PRs, non-ticket-keyed branches; --live CLI exits 0 "
              "only from real normalized reads with observed SHAs; "
              "WAVE 17 persistence: --receipt-out writes the ASSEMBLED receipt "
              "ONLY after validate() returns VALID — atomically (in-memory "
              "serialization, sibling temp file, fsync, os.replace, temp "
              "removed on failure, so no partial bytes and a refused run never "
              "overwrites an existing receipt), defaulting to "
              "<scaffold_root>/receipts/<ticket>.json (the exact path "
              "scripts/derive_predecessor_shas.py reads), confined by the same "
              "junction-aware C13 allowlist plus path-traversal and "
              "foreign-ticket-component refusals (receipt_out_refused:<reason>, "
              "before any brokered read), a write failure is a controlled "
              "receipt_out_write_failed exit 2 rather than a VALID exit 0 with "
              "no receipt, and --receipt-out without --live refuses "
              "receipt_out_requires_live)")
        return 0
    finally:
        subprocess.run, sys.argv = real_run, real_argv
        if saved_marker is None:
            os.environ.pop("ARGUS_SELFTEST", None)
        else:
            os.environ["ARGUS_SELFTEST"] = saved_marker
        shutil.rmtree(tmp, ignore_errors=True)


def main():
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("receipt", nargs="?")
    ap.add_argument("--selftest", action="store_true")
    ap.add_argument("--init-epoch")
    ap.add_argument("--expected-init-epoch")
    ap.add_argument("--rebaseline-proposal")
    ap.add_argument("--verified-head-sha")
    ap.add_argument("--live", action="store_true",
                    help="perform brokered reads via bb.ps1, assemble a receipt "
                         "and validate it live; exit 0 only if VALID")
    ap.add_argument("--pr-id")
    ap.add_argument("--pipeline-id")
    ap.add_argument("--step-uuid")
    ap.add_argument("--out-dir")
    ap.add_argument("--ticket")
    ap.add_argument("--branch")
    ap.add_argument("--source-sha",
                    help="optional CLAIM for --live; refuses unless it equals "
                         "the broker-OBSERVED source commit SHA (C2)")
    ap.add_argument("--destination-main-sha",
                    help="optional CLAIM for --live; refuses unless it equals "
                         "the broker-OBSERVED destination commit SHA (C2)")
    ap.add_argument("--final-pr-id",
                    help="stacked receipts: the cluster's final integration PR "
                         "id; read via pr-get and re-read in live validation "
                         "(C3; requires --stack-cluster)")
    ap.add_argument("--stack-cluster",
                    help="stacked receipts: the stack.json cluster name "
                         "(required with --final-pr-id)")
    ap.add_argument("--expected-ticket", help="bind the receipt's ticket (offline or --live)")
    ap.add_argument("--expected-branch", help="bind the receipt's branch (offline or --live)")
    ap.add_argument("--receipt-out",
                    help="--live only: atomically persist the assembled receipt "
                         "here, and ONLY when validation returns VALID (an "
                         "INVALID receipt is never written). Defaults to "
                         "<scaffold_root>/receipts/<ticket>.json, the path "
                         "scripts/derive_predecessor_shas.py reads. Confined to "
                         "the scaffold root or an OS temp dir; traversal and "
                         "foreign ticket components refuse with "
                         "receipt_out_refused:<reason>")
    ap.add_argument("--mode", choices=("offline", "live"), default="offline",
                    help="validation mode for the receipt-file path (default "
                         "offline, a wiring check; live re-executes the "
                         "brokered reads)")
    a = ap.parse_args()
    if a.selftest:
        return selftest()
    if a.receipt_out and not a.live:
        # The assembled receipt only exists on the --live path; persisting a
        # receipt FILE read from disk is not what --receipt-out promises, so
        # the combination refuses instead of silently doing nothing.
        print(json.dumps({"status": "INVALID", "receipt_out": a.receipt_out,
                          "errors": ["receipt_out_requires_live"]}, indent=2))
        return 2
    if a.live:
        need = ("pr_id", "pipeline_id", "step_uuid", "out_dir", "ticket", "branch",
                "init_epoch")
        if bool(a.rebaseline_proposal) != bool(a.verified_head_sha):
            missing = ["rebaseline_proposal_and_verified_head_sha"]
        missing = [k for k in need if not getattr(a, k)]
        if missing:
            print(json.dumps({"status": "INVALID",
                              "errors": ["live_missing_args:" + ",".join(missing)]},
                             indent=2))
            return 2
        if bool(a.final_pr_id) != bool(a.stack_cluster):
            print(json.dumps({"status": "INVALID",
                              "errors": ["live_stack_args_required_together"]},
                             indent=2))
            return 2
        # Resolve and confine the persistence target BEFORE any brokered read:
        # a refused --receipt-out performs no read at all (nothing external is
        # touched and nothing is written).
        target = Path(a.receipt_out) if a.receipt_out \
            else _default_receipt_out(a.ticket)
        try:
            _check_receipt_out(target, a.ticket)
        except ValueError as e:
            print(json.dumps({"status": "INVALID", "receipt_out": str(target),
                              "errors": [str(e)]}, indent=2))
            return 2
        try:
            lr = live_reads(a.pr_id, a.pipeline_id, a.step_uuid, a.out_dir,
                            ticket=a.ticket, final_pr_id=a.final_pr_id)
        except ValueError as e:
            print(json.dumps({"status": "INVALID", "errors": [str(e)]}, indent=2))
            return 2
        if not lr["ok"]:
            print(json.dumps({"status": "INVALID", "live_reads_ok": False,
                              "failed_kinds": lr["failed_kinds"],
                              "errors": ["live_reads_failed:" +
                                         ",".join(lr["failed_kinds"])]},
                             indent=2))
            return 2
        # C2: the receipt's SHAs come from the OBSERVED pr_commits read;
        # optional --source-sha/--destination-main-sha are claims that must
        # equal the observed values or validation refuses.
        pc_fields, _ = parse_read_file(lr["reads"]["pr_commits"]["path"])
        src = a.source_sha if a.source_sha else pc_fields.get("source_sha")
        dst = (a.destination_main_sha if a.destination_main_sha
               else pc_fields.get("destination_main_sha"))
        # Round-L: terminal_result/pipeline_result come from the OBSERVED
        # pipeline-level state (state.name/state.result.name in the
        # pipeline_target read) — never stamped literals. An absent,
        # malformed or non-terminal observation flows through as-is and
        # validate() refuses fail-closed.
        pt_fields, _ = parse_read_file(lr["reads"]["pipeline_target"]["path"])
        terminal = pt_fields.get("pipeline_state")
        presult = pt_fields.get("pipeline_result")
        receipt = {"ticket": a.ticket, "branch": a.branch, "init_epoch": a.init_epoch,
                   "pipeline_kind": "PR",
                   "pipeline_id": a.pipeline_id, "pr_id": a.pr_id,
                   "step_uuid": a.step_uuid, "source_sha": src,
                   "destination_main_sha": dst,
                   "build_log_sha": src, "tested_head_sha": src,
                   "terminal_result": terminal, "pipeline_result": presult,
                   "build_log_ref": f"bb.ps1 ci log -Pipeline {a.pipeline_id} "
                                    f"-Step {a.step_uuid}",
                   "evidence_mode": "live",
                   "brokered_reads": lr["reads"]}
        if a.final_pr_id:
            receipt["final_integration_pr_id"] = a.final_pr_id
            receipt["final_integration_pr_destination"] = "main"
            receipt["stack_cluster"] = a.stack_cluster
        expected_reb = None
        if a.rebaseline_proposal:
            try:
                receipt["rebaseline"] = _embed_rebaseline_section(
                    a.rebaseline_proposal, a.verified_head_sha)
                expected_reb = receipt["rebaseline"]
            except (ValueError, KeyError) as exc:
                print(json.dumps({"status": "INVALID", "errors": [str(exc)]}, indent=2))
                return 2
        r = validate(receipt, expected_ticket=a.expected_ticket,
                     expected_branch=a.expected_branch, mode="live",
                     expected_init_epoch=a.expected_init_epoch or a.init_epoch,
                     expected_rebaseline=expected_reb)
        result = {"live_reads_ok": lr["ok"], "failed_kinds": lr["failed_kinds"],
                  "validation": r, "receipt_out": str(target)}
        # PERSISTENCE: the assembled receipt reaches disk ONLY after
        # validate() returns VALID — an INVALID receipt is never written (its
        # parent directory is not even created), so a refused run can never
        # leave a receipt file for derive_predecessor_shas.py to consume.
        if r["status"] == "VALID":
            try:
                _write_receipt_atomic(receipt, target)
            except OSError as e:
                # The validation was VALID but the persistence failed: a
                # controlled refusal (exit 2) so the caller never treats the
                # run as delivered-with-a-receipt when no receipt exists.
                result["receipt_written"] = False
                result["errors"] = [f"receipt_out_write_failed:{e}"]
                print(json.dumps(result, indent=2))
                return 2
            result["receipt_written"] = True
        else:
            result["receipt_written"] = False
        print(json.dumps(result, indent=2))
        return 0 if r["status"] == "VALID" else 2
    if not a.receipt:
        print(json.dumps({"status": "INVALID", "errors": ["receipt_path_required"]},
                         indent=2))
        return 2
    p = Path(a.receipt)
    try:
        obj = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        # Round-Q defect 1: a missing/unreadable receipt path (or bytes the
        # parser cannot read) is a controlled structured refusal — never the
        # old second unguarded read_text() that crashed with FileNotFoundError.
        print(json.dumps({"status": "INVALID",
                          "errors": ["receipt_unreadable"]}, indent=2))
        return 2
    r = validate(obj, expected_ticket=a.expected_ticket,
                 expected_branch=a.expected_branch, mode=a.mode)
    print(json.dumps(r, indent=2))
    return 0 if r["status"] == "VALID" else 2


if __name__ == "__main__":
    raise SystemExit(main())
