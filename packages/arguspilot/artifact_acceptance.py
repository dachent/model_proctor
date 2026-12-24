"""Differential, verifier-owned artifact acceptance for ticket branches.

arguspilot source: dachent/argus-pilot@591a5e2873262a1f1e14dc4b31e4882d6aea9321
source path: src/artifact_acceptance.py
adaptations: packages/arguspilot/README.md (the port record); the source selftest
delegated to acceptance_gates_selftest, a governor module outside the port list, so
this copy carries its own declaration-level selftest.
"""
import csv
import hashlib
import io
import json
import os
import re
import subprocess
import sys
import tarfile
import time
import uuid
from pathlib import Path, PurePosixPath

ROOT = Path(__file__).resolve().parent
SNAPSHOT_MANIFEST = "artifacts/input_snapshot_manifest.json"
CONFIG_PATH = ROOT / "artifact_acceptance_config.json"
OWNER_REF_RESOLVER = None
PLACEHOLDER = re.compile(r"\{[a-zA-Z_]+\}")
HEX64 = re.compile(r"^[0-9a-f]{64}$")
ARTIFACT_KEYS = {
    "argv", "artifact_glob", "jira_acceptance_text",
    "jira_acceptance_sha256", "content",
}
CONTENT_KEYS = {"non_empty", "row_count", "min_rows", "headers", "cell"}
CONTENT_SHAPES = {"row_count", "min_rows", "headers", "cell"}


def _reason(errors, code, detail):
    errors.append({"code": code, "detail": str(detail)[:300]})


def _write_json(path, value):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_name(path.name + f".{os.getpid()}.tmp")
    raw = (json.dumps(value, indent=2, sort_keys=True) + "\n").encode("utf-8")
    with temp.open("wb") as handle:
        handle.write(raw)
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(temp, path)


def acceptance_sha256(text):
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _default_owner_ref_resolution(ticket, owner_ref):
    """Resolve a Jira ruling/comment reference without persisting its body."""
    import jira_plan

    match = re.fullmatch(
        r"(?:(ruling|comment|jira):)?([0-9]+)(?::([0-9a-f]{64}))?",
        owner_ref.strip(),
    )
    if not match:
        return {"resolved": False, "reason": "owner_ref_invalid"}
    kind, comment_id, digest = match.groups()
    kind = "comment" if kind in (None, "jira") else kind
    if digest is None:
        comments = jira_plan.comments(ticket, live=True)
        found = next((c for c in comments
                      if str(c.get("id")) == comment_id), None)
        if found is None:
            return {"resolved": False, "reason": "comment_not_found_on_jira"}
        digest = jira_plan.sha256_text(jira_plan.body_of(found))
    if kind == "ruling":
        result = jira_plan.verify_ruling(
            ticket, comment_id, digest, live=True
        )
        resolved = result.get("verified") is True
    else:
        result = jira_plan.readback(
            ticket, digest, comment_id=comment_id, live=True
        )
        resolved = result.get("ready") is True
    return {
        "resolved": resolved,
        "reason": result.get("reason") or result.get("status"),
        "ticket": ticket,
        "owner_ref": owner_ref,
        "source": "jira",
    }


def _resolve_owner_ref(ticket, owner_ref):
    if not isinstance(ticket, str) or not ticket.strip():
        return {"resolved": False, "reason": "ticket_required"}
    if not isinstance(owner_ref, str) or not owner_ref.strip():
        return {"resolved": False, "reason": "owner_ref_required"}
    resolver = OWNER_REF_RESOLVER or _default_owner_ref_resolution
    try:
        result = resolver(ticket, owner_ref)
        if isinstance(result, bool):
            result = {"resolved": result}
        if not isinstance(result, dict):
            return {"resolved": False, "reason": "owner_ref_resolver_invalid"}
        return result
    except Exception as exc:
        return {"resolved": False,
                "reason": f"{type(exc).__name__}: {exc}"[:200]}


def _artifact_names(pattern):
    normalized = pattern.replace("\\", "/")
    return normalized, PurePosixPath(normalized).name


def _references_artifact(values, pattern):
    names = tuple(name.casefold() for name in _artifact_names(pattern) if name)
    for value in values:
        normalized = value.replace("\\", "/").casefold()
        if any(name in normalized for name in names):
            return True
    return False


def _validate_content(content, errors):
    if not isinstance(content, dict):
        _reason(errors, "artifact_content_assertion_missing",
                "content must require non_empty and a row, header, or cell assertion")
        return
    unknown = set(content) - CONTENT_KEYS
    if unknown:
        _reason(errors, "artifact_content_assertion_invalid",
                f"unknown content keys: {sorted(unknown)}")
    if content.get("non_empty") is not True:
        _reason(errors, "artifact_content_non_empty_required",
                "content.non_empty must be true")
    shapes = set(content) & CONTENT_SHAPES
    if not shapes:
        _reason(errors, "artifact_content_assertion_missing",
                "declare row_count, min_rows, headers, or cell")
    if "row_count" in content and (
            isinstance(content["row_count"], bool)
            or not isinstance(content["row_count"], int)
            or content["row_count"] < 1):
        _reason(errors, "artifact_content_row_count_invalid",
                "row_count must be an integer >= 1")
    if "min_rows" in content and (
            isinstance(content["min_rows"], bool)
            or not isinstance(content["min_rows"], int)
            or content["min_rows"] < 1):
        _reason(errors, "artifact_content_min_rows_invalid",
                "min_rows must be an integer >= 1")
    if "headers" in content and (
            not isinstance(content["headers"], list) or not content["headers"]
            or not all(isinstance(h, str) and h.strip()
                       for h in content["headers"])):
        _reason(errors, "artifact_content_headers_invalid",
                "headers must be a non-empty string array")
    if "cell" in content:
        cell = content["cell"]
        valid = isinstance(cell, dict) and set(cell) == {"row", "column", "equals"}
        if valid:
            valid = (isinstance(cell["row"], int)
                     and not isinstance(cell["row"], bool) and cell["row"] >= 0
                     and isinstance(cell["column"], str) and cell["column"].strip())
        if not valid:
            _reason(errors, "artifact_content_cell_invalid",
                    "cell requires a zero-based row, a header column, and equals")


def _validate_none(block, ticket, errors):
    if set(block) != {"mode", "reason", "owner_ref"}:
        _reason(errors, "acceptance_none_invalid",
                "exactly mode, reason, and owner_ref are required")
    if not isinstance(block.get("reason"), str) or not block["reason"].strip():
        _reason(errors, "acceptance_none_reason_required", "reason is empty")
    resolution = _resolve_owner_ref(ticket, block.get("owner_ref"))
    if resolution.get("resolved") is not True:
        _reason(errors, "acceptance_none_owner_ref_unresolved",
                resolution.get("reason") or block.get("owner_ref"))
    return resolution


def validate_declaration(block, errors, ticket=None):
    if not isinstance(block, dict):
        _reason(errors, "artifact_acceptance_missing",
                "task must declare artifact_acceptance before dispatch")
        return False
    if block.get("mode") == "none":
        _validate_none(block, ticket, errors)
        return not errors
    if "mode" in block:
        _reason(errors, "artifact_acceptance_mode_invalid", block.get("mode"))
    if set(block) != ARTIFACT_KEYS:
        _reason(errors, "artifact_acceptance_invalid",
                "exactly argv, artifact_glob, Jira text/hash, and content are required")
    argv = block.get("argv")
    valid_argv = isinstance(argv, list) and bool(argv) and all(
        isinstance(arg, str) and arg.strip() for arg in argv)
    if not valid_argv:
        _reason(errors, "artifact_acceptance_argv_invalid",
                "argv must be a non-empty string array")
    else:
        for arg in argv:
            for placeholder in PLACEHOLDER.findall(arg):
                if placeholder not in ("{python}", "{checkout}", "{root}", "{head_sha}"):
                    _reason(errors, "artifact_acceptance_placeholder_invalid", placeholder)
    pattern = block.get("artifact_glob")
    valid_glob = isinstance(pattern, str) and bool(pattern.strip())
    if valid_glob:
        normalized = pattern.replace("\\", "/")
        pure = PurePosixPath(normalized)
        valid_glob = (
            not pure.is_absolute() and ":" not in pure.parts[0]
            and ".." not in pure.parts and "\x00" not in normalized
        )
    if not valid_glob:
        _reason(errors, "artifact_glob_invalid", pattern)
        return False
    suffix = PurePosixPath(pattern).suffix.casefold()
    if suffix not in (".csv", ".tsv", ".json", ".xlsx"):
        _reason(errors, "artifact_content_type_unsupported", suffix or pattern)
    text = block.get("jira_acceptance_text")
    digest = block.get("jira_acceptance_sha256")
    valid_text = isinstance(text, str) and bool(text.strip())
    if not valid_text:
        _reason(errors, "jira_acceptance_text_required", "acceptance line is empty")
    elif not _references_artifact([text], pattern):
        _reason(errors, "jira_acceptance_artifact_reference_missing",
                "the Jira acceptance line must name artifact_glob or its basename")
    if not isinstance(digest, str) or not HEX64.fullmatch(digest):
        _reason(errors, "jira_acceptance_hash_invalid", digest)
    elif valid_text and digest != acceptance_sha256(text):
        _reason(errors, "jira_acceptance_hash_mismatch",
                "hash does not cover the manifest acceptance text")
    if valid_argv and not _references_artifact(argv, pattern):
        _reason(errors, "artifact_argv_reference_missing",
                "argv must reference artifact_glob or its basename")
    _validate_content(block.get("content"), errors)
    return not errors


def validate_task_declaration(task, errors):
    block = task.get("artifact_acceptance")
    validate_declaration(block, errors, ticket=task.get("ticket"))
    if not isinstance(block, dict) or block.get("mode") == "none":
        return not errors
    recorded = task.get("jira_acceptance")
    if not isinstance(recorded, dict) or set(recorded) != {"text", "sha256"}:
        _reason(errors, "jira_acceptance_record_required",
                "record the ticket Jira acceptance line as text and sha256")
        return False
    if recorded.get("text") != block.get("jira_acceptance_text"):
        _reason(errors, "jira_acceptance_text_mismatch",
                "artifact_acceptance text differs from the ticket's recorded Jira line")
    observed_hash = acceptance_sha256(recorded["text"]) \
        if isinstance(recorded.get("text"), str) else None
    if (observed_hash is None or recorded.get("sha256") != observed_hash
            or block.get("jira_acceptance_sha256") != observed_hash):
        _reason(errors, "jira_acceptance_hash_mismatch",
                "manifest and recorded Jira hashes must equal sha256(text)")
    return not errors


def artifact_matches(root, pattern):
    root = Path(root).resolve()
    return sorted(
        path for path in root.glob(pattern)
        if path.is_file() and root in path.resolve().parents
    )


def _table_rows(path):
    suffix = path.suffix.casefold()
    if suffix in (".csv", ".tsv"):
        with path.open("r", encoding="utf-8-sig", newline="") as handle:
            reader = csv.DictReader(handle, delimiter="\t" if suffix == ".tsv" else ",")
            return list(reader), list(reader.fieldnames or [])
    if suffix == ".json":
        value = json.loads(path.read_text(encoding="utf-8-sig"))
        if isinstance(value, dict) and isinstance(value.get("rows"), list):
            value = value["rows"]
        elif isinstance(value, dict):
            value = [value]
        if not isinstance(value, list) or not all(isinstance(row, dict) for row in value):
            raise ValueError("JSON content must be an object or an array of objects")
        headers = list(value[0]) if value else []
        return value, headers
    if suffix == ".xlsx":
        import openpyxl
        workbook = openpyxl.load_workbook(path, read_only=True, data_only=True)
        try:
            sheet = workbook.active
            values = list(sheet.iter_rows(values_only=True))
        finally:
            workbook.close()
        if not values:
            return [], []
        headers = [str(value) if value is not None else "" for value in values[0]]
        rows = [dict(zip(headers, row)) for row in values[1:]]
        return rows, headers
    raise ValueError(f"unsupported content type: {suffix}")


def _content_errors(path, assertion):
    errors = []
    try:
        if path.stat().st_size == 0:
            return [{"code": "artifact_content_empty", "detail": str(path)}]
        rows, headers = _table_rows(path)
        if "row_count" in assertion and len(rows) != assertion["row_count"]:
            errors.append({"code": "artifact_content_row_count",
                           "detail": f"expected {assertion['row_count']}, got {len(rows)}"})
        if "min_rows" in assertion and len(rows) < assertion["min_rows"]:
            errors.append({"code": "artifact_content_row_count",
                           "detail": f"expected >= {assertion['min_rows']}, got {len(rows)}"})
        if "headers" in assertion and set(headers) != set(assertion["headers"]):
            errors.append({"code": "artifact_content_headers",
                           "detail": f"expected {sorted(assertion['headers'])}, got {sorted(headers)}"})
        if "cell" in assertion:
            cell = assertion["cell"]
            row = rows[cell["row"]] if cell["row"] < len(rows) else None
            observed = row.get(cell["column"]) if row is not None else None
            if observed != cell["equals"]:
                errors.append({"code": "artifact_content_cell",
                               "detail": f"row {cell['row']} column {cell['column']}: "
                                         f"expected {cell['equals']!r}, got {observed!r}"})
    except (OSError, ValueError, UnicodeError, csv.Error, ImportError) as exc:
        errors.append({"code": "artifact_content_unreadable",
                       "detail": f"{type(exc).__name__}: {exc}"[:300]})
    return errors


def _content_results(matches, assertion):
    results = []
    for path in matches:
        errors = _content_errors(path, assertion)
        if errors:
            results.extend({"artifact": str(path), **error} for error in errors)
        else:
            results.append({"artifact": str(path), "code": "OK",
                            "detail": "content assertions passed"})
    return results


def check_head_artifact(block, head_root, errors):
    if block.get("mode") == "none":
        return True
    matches = artifact_matches(head_root, block["artifact_glob"])
    if not matches:
        _reason(errors, "artifact_glob_no_head_match",
                f"{block['artifact_glob']} under {head_root}")
        return False
    for result in _content_results(matches, block["content"]):
        if result["code"] != "OK":
            _reason(errors, result["code"], result["detail"])
    return not errors


def _git(workspace, *args, text=True):
    options = {"text": True, "encoding": "utf-8", "errors": "replace"} \
        if text else {}
    return subprocess.run(
        ["git", *args], cwd=str(workspace), capture_output=True,
        timeout=120, **options,
    )


def _checkout(workspace, sha, destination):
    result = _git(workspace, "archive", "--format=tar", sha, text=False)
    if result.returncode != 0:
        raise RuntimeError(
            (result.stderr or b"git archive failed").decode("utf-8", "replace")[-300:]
        )
    destination.mkdir(parents=True)
    with tarfile.open(fileobj=io.BytesIO(result.stdout), mode="r:") as archive:
        for member in archive.getmembers():
            pure = PurePosixPath(member.name)
            if pure.is_absolute() or ".." in pure.parts:
                raise RuntimeError(f"unsafe git archive member: {member.name}")
        archive.extractall(destination)


def _snapshot(root):
    path = root / SNAPSHOT_MANIFEST
    try:
        raw = path.read_bytes()
        doc = json.loads(raw.decode("utf-8-sig"))
    except (OSError, ValueError):
        return {"input_snapshot_id": None, "input_snapshot_sha256": None}
    digest = hashlib.sha256(raw).hexdigest()
    declared = None
    if isinstance(doc, dict):
        declared = (doc.get("snapshot_id") or doc.get("input_snapshot_id")
                    or doc.get("id"))
    return {
        "input_snapshot_id": str(declared or f"sha256:{digest}"),
        "input_snapshot_sha256": digest,
        "input_snapshot_manifest": str(path),
    }


def _invoke(block, checkout, root, timeout_s, commit_sha):
    root.mkdir(parents=True, exist_ok=True)
    argv = []
    for arg in block["argv"]:
        value = arg.replace("{python}", sys.executable)
        value = value.replace("{checkout}", str(checkout))
        value = value.replace("{root}", str(root))
        value = value.replace("{head_sha}", commit_sha)
        argv.append(value)
    if not any("{root}" in arg for arg in block["argv"]):
        argv.append(str(root))
    env = dict(
        os.environ,
        ARGUS_ARTIFACT_CHECKOUT=str(checkout),
        ARGUS_ARTIFACT_RUN_ROOT=str(root),
        PYTHONDONTWRITEBYTECODE="1",
    )
    env.pop("PYTHONOPTIMIZE", None)
    env.pop("PYTHONSTARTUP", None)
    try:
        result = subprocess.run(
            argv, cwd=checkout, capture_output=True, timeout=timeout_s, env=env
        )
        output = (result.stdout or b"") + (result.stderr or b"")
        exit_code = result.returncode
    except subprocess.TimeoutExpired as exc:
        output = (exc.stdout or b"") + (exc.stderr or b"")
        if isinstance(output, str):
            output = output.encode("utf-8", "replace")
        output += b"\nartifact acceptance timeout"
        exit_code = 124
    except OSError as exc:
        output = f"{type(exc).__name__}: {exc}".encode("utf-8", "replace")
        exit_code = None
    return exit_code, hashlib.sha256(output).hexdigest()


def _build_root(workspace, sha, checkout, root, block, timeout_s, side):
    _checkout(workspace, sha, checkout)
    exit_code, output_hash = _invoke(block, checkout, root, timeout_s, sha)
    matches = artifact_matches(root, block["artifact_glob"])
    content = _content_results(matches, block["content"])
    record = {
        "side": side,
        "commit_sha": sha,
        "checkout": str(checkout),
        "run_root": str(root),
        "exit_code": exit_code,
        "output_sha256": output_hash,
        "artifact_glob": block["artifact_glob"],
        "artifact_matches": [str(path.relative_to(root)) for path in matches],
        "content_assertions": content,
        "content_errors": [item for item in content if item["code"] != "OK"],
        **_snapshot(root),
    }
    provenance = root.with_name(root.name + ".provenance.json")
    record["provenance_path"] = str(provenance)
    _write_json(provenance, record)
    return record


def _residency(errors, ticket):
    try:
        raw = CONFIG_PATH.read_bytes()
        config = json.loads(raw.decode("utf-8-sig"))
        setting = config["validation_run_residency"]
        if not isinstance(setting, dict):
            raise ValueError("validation_run_residency must be an object")
    except (OSError, ValueError, KeyError, TypeError) as exc:
        _reason(errors, "validation_run_residency_invalid",
                f"{type(exc).__name__}: {exc}")
        return None
    if setting.get("status") == "BLOCKED_PENDING_OWNER_RULING":
        _reason(errors, "validation_run_residency_owner_ruling_required",
                setting.get("blocker") or "PROJ-444 residency ruling required")
        return setting
    if (setting.get("status") != "RULED"
            or setting.get("local_root_permitted") is not True):
        _reason(errors, "validation_run_residency_invalid",
                "status RULED and local_root_permitted=true are required")
        return setting
    resolution = _resolve_owner_ref(ticket, setting.get("owner_ruling_ref"))
    if resolution.get("resolved") is not True:
        _reason(errors, "validation_run_residency_owner_ruling_unresolved",
                resolution.get("reason") or setting.get("owner_ruling_ref"))
    setting = dict(setting, owner_resolution=resolution)
    return setting


def verify(task, workspace, evidence_dir, main_ref="origin/main", timeout_s=7200):
    """Accept a content-checked base FAIL (1)/head PASS (0), or a ruled exemption."""
    workspace = Path(workspace).resolve()
    evidence_dir = Path(evidence_dir).resolve()
    evidence_path = evidence_dir / "artifact-acceptance.json"
    started = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    evidence = {
        "schema_version": 2,
        "task_id": task.get("task_id"),
        "ticket": task.get("ticket"),
        "producer": "artifact_acceptance.verify",
        "started_at": started,
        "artifact_acceptance": task.get("artifact_acceptance"),
        "jira_acceptance": task.get("jira_acceptance"),
        "passed": False,
        "verifier_nondiscriminating": True,
        "roots": {},
    }

    def finish(reason=None):
        if reason:
            evidence["reason"] = reason
        evidence["finished_at"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        _write_json(evidence_path, evidence)
        return {
            **evidence,
            "evidence_path": str(evidence_path),
            "evidence_sha256": hashlib.sha256(evidence_path.read_bytes()).hexdigest(),
        }

    declaration_errors = []
    validate_task_declaration(task, declaration_errors)
    if declaration_errors:
        evidence["errors"] = declaration_errors
        return finish("artifact_acceptance_invalid")
    block = task["artifact_acceptance"]
    evidence["artifact_acceptance_sha256"] = hashlib.sha256(
        json.dumps(block, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()
    try:
        head_result = _git(workspace, "rev-parse", "--verify", "HEAD^{commit}")
        if head_result.returncode != 0:
            return finish("head_unmeasurable")
        head = head_result.stdout.strip().lower()
        evidence["head_sha"] = head
        if block.get("mode") == "none":
            evidence["owner_resolution"] = _resolve_owner_ref(
                task.get("ticket"), block["owner_ref"]
            )
            evidence.update(passed=True, verifier_nondiscriminating=False,
                            status="ACCEPTED_NO_ARTIFACT")
            return finish()
        residency_errors = []
        residency = _residency(residency_errors, task.get("ticket"))
        evidence["validation_run_residency"] = residency
        if residency_errors:
            evidence["errors"] = residency_errors
            return finish(residency_errors[0]["code"])
        base_result = _git(workspace, "merge-base", head, main_ref)
        if base_result.returncode != 0:
            return finish("merge_base_unmeasurable")
        base = base_result.stdout.strip().lower()
        evidence.update(merge_base_sha=base, main_ref=main_ref)
        work = evidence_dir / "roots" / uuid.uuid4().hex
        for side, sha in (("merge_base", base), ("head", head)):
            evidence["roots"][side] = _build_root(
                workspace, sha, work / f"{side}-checkout", work / side,
                block, timeout_s, side,
            )
        current = _git(workspace, "rev-parse", "--verify", "HEAD^{commit}")
        if current.returncode != 0 or current.stdout.strip().lower() != head:
            return finish("head_moved_during_artifact_acceptance")
    except (OSError, RuntimeError, subprocess.SubprocessError, tarfile.TarError) as exc:
        evidence["error"] = f"{type(exc).__name__}: {str(exc)[:300]}"
        return finish("artifact_root_build_failed")

    base_root = evidence["roots"]["merge_base"]
    head_root = evidence["roots"]["head"]
    base_exit = base_root["exit_code"]
    head_exit = head_root["exit_code"]
    if not head_root["artifact_matches"]:
        return finish("artifact_glob_no_head_match")
    if head_root["content_errors"]:
        evidence["content_errors"] = head_root["content_errors"]
        return finish(head_root["content_errors"][0]["code"])
    if not base_root["input_snapshot_id"] or not head_root["input_snapshot_id"]:
        return finish("input_snapshot_unpinned")
    if (base_root["input_snapshot_id"] != head_root["input_snapshot_id"]
            or base_root["input_snapshot_sha256"]
            != head_root["input_snapshot_sha256"]):
        return finish("input_snapshot_mismatch")
    evidence["input_snapshot_id"] = head_root["input_snapshot_id"]
    evidence["input_snapshot_sha256"] = head_root["input_snapshot_sha256"]
    evidence["merge_base_exit"] = base_exit
    evidence["head_exit"] = head_exit
    if base_exit == 0 and head_exit == 0:
        return finish("verifier_nondiscriminating: PASS at merge-base and head")
    if base_exit != 1:
        return finish("base_unmeasurable")
    if head_exit == 1:
        return finish("verifier_nondiscriminating: FAIL at merge-base and head")
    if head_exit != 0:
        return finish("head_unmeasurable")
    evidence.update(passed=True, verifier_nondiscriminating=False,
                    status="ACCEPTED_DIFFERENTIAL")
    return finish()


def selftest():
    """Declaration-level selftest for the ported copy: a ruled mode=none
    declaration passes with a resolved owner reference, and each fault refuses.
    The source selftest delegated to acceptance_gates_selftest, a governor module
    outside the port list."""
    saved = globals()["OWNER_REF_RESOLVER"]
    globals()["OWNER_REF_RESOLVER"] = lambda ticket, ref: {
        "resolved": True, "reason": "selftest"}
    try:
        good = {"mode": "none", "reason": "selftest", "owner_ref": "comment:1"}
        errs = []
        validate_declaration(good, errs, ticket="PROJ-771")
        assert errs == [], errs
        errs = []
        validate_declaration({"mode": "none", "owner_ref": "comment:1"}, errs,
                             ticket="PROJ-771")
        assert "acceptance_none_reason_required" in [e["code"] for e in errs], errs
        errs = []
        validate_declaration(None, errs)
        assert [e["code"] for e in errs] == ["artifact_acceptance_missing"], errs
        errs = []
        validate_declaration({"mode": "none", "reason": "x",
                              "owner_ref": "comment:1", "extra": 1}, errs,
                             ticket="PROJ-771")
        assert "acceptance_none_invalid" in [e["code"] for e in errs], errs
        print("artifact_acceptance selftest: PASS (a ruled mode=none declaration "
              "with a resolved owner reference passes; a missing reason, a missing "
              "block and an extra key refuse)")
        return 0
    finally:
        globals()["OWNER_REF_RESOLVER"] = saved


if __name__ == "__main__":
    raise SystemExit(selftest())
