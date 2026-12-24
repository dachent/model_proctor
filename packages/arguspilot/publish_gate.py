#!/usr/bin/env python3
"""publish_gate — RUN-3: what may be published, from where, and on what evidence.

The plan's rule (RUN-3, table 5 #8 and #27): a project publishes only after every
gate has passed **on the final artifact**, only from a `main` pipeline whose
config was read from merged `main` (never from a pull request's head), with a
credential scoped to that deployment. `docs/PUBLISH-GATE.md` is the spec this
module implements.

What it does not take on trust:

* **The config.** The gate reads it itself, with git, from the commit the named
  remote-tracking ref points at (`git show <commit>:<path>`), never from the work
  tree and never from a word inside the document. The run must also declare the
  sha256 of the config it loaded, and that hash must be the one the gate read: a
  pipeline that read a doctored copy on a pull request's head is refused.
* **The artifact.** The gate opens the file, counts its bytes and hashes them,
  and compares both with what the run declares.
* **Each gate result.** A gate result is only a result *for this artifact* when
  it carries the artifact's sha256; one that names another artifact, or none, is
  no result at all.

Two records, and only two:

* the **permission** — `publish.json`, written by this gate when the answer is
  yes, naming the config commit, every gate's answer, the artifact digest and the
  credential *name*. It is written atomically, and a refused run leaves none
  behind (a stale one is removed), so an empty folder is the evidence of refusal.
* the **receipt** — `receipt.json`, written by the publish step itself *after* the
  deploy, with what it read back from the target. A "we cannot publish" claim
  needs a receipt of **another** run, with the same credential name and the same
  target and a read-back: a probe alone is a claim (COU-3, table 5 #37).

The write the permission makes is an outbound write, so it passes
`core/outbound_scan.py` first (STO-6): with no policy naming a wired engine the
fail-closed stub refuses, and so does this gate.

A credential's value is never read, held or printed; only its name.

Every wrong shape is one typed refusal (`publish_invalid`), and the handler reads
nothing it has not validated.

Exit status: 0 publish allowed, 1 refused, 3 the park claim was accepted.

Stdlib only, Python 3.10.

CLI:
  python packages/arguspilot/publish_gate.py --repo <checkout> --main-ref \\
      refs/remotes/origin/main --pipeline <path in the repo> --run <run.json> \\
      --out <folder> [--scan-policy <policy.json>]
"""
import argparse
import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path

_REPO = Path(__file__).resolve().parents[2]
_CORE = _REPO / "core"
if str(_CORE) not in sys.path:
    sys.path.insert(0, str(_CORE))

import gate_base  # noqa: E402
import outbound_scan  # noqa: E402

# No `CONTROLS` marker: every refusal of this gate needs a seed with a git commit
# (the config is read from a commit, the artifact from disk), which
# `core/seed_runner.build_tree` cannot build. The controls are pending rows, listed
# in the lane report; when a seed can make a commit they become live entries.
CODES = (
    "publish_config_unreadable",
    "publish_config_not_main",
    "publish_credential_on_pr",
    "publish_gate_missing",
    "publish_gate_failed",
    "publish_gate_elsewhere",
    "publish_output_corrupt",
    "publish_ticket_closed",
    "publish_claim_unproven",
    "publish_scan_refused",
    "publish_invalid",
)

PIPELINE_SCHEMA = "bvh.publish.pipeline/1"
RUN_SCHEMA = "bvh.publish.run/1"
RECORD_SCHEMA = "bvh.publish.record/1"
RECEIPT_SCHEMA = "bvh.publish.receipt/1"
RECORD_NAME = "publish.json"
MAIN_TRIGGER = "push"
MAIN_REF = "refs/heads/main"
GATE_STATUSES = ("pass", "warn", "fail")
EXIT_PUBLISHED, EXIT_REFUSED, EXIT_PARKED = 0, 1, 3
HEX64 = re.compile(r"^[0-9a-f]{64}$")


class Refused(RuntimeError):
    """One typed refusal; `code` is the report's answer and the seed's code."""

    def __init__(self, code, detail=""):
        self.code = code
        self.detail = detail
        super().__init__("%s: %s" % (code, detail) if detail else code)


def _hex64(value):
    return isinstance(value, str) and bool(HEX64.match(value))


def _string(value):
    return isinstance(value, str) and bool(value.strip())


def _no_duplicate_keys(pairs):
    out = {}
    for key, value in pairs:
        if key in out:
            raise ValueError("duplicate key %r" % (key,))
        out[key] = value
    return out


# ---------------------------------------------------------------------------
# git: the config is read by this gate, from the commit, never from the tree


def _git(repo, args, binary=False):
    try:
        done = subprocess.run(["git", "-C", str(repo), *args],
                              capture_output=True, timeout=180)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise Refused("publish_config_unreadable",
                      "git %s failed: %s" % (" ".join(args), type(exc).__name__)) \
            from None
    if done.returncode != 0:
        raise Refused("publish_config_unreadable",
                      "git %s: %s" % (" ".join(args),
                                      (done.stderr or b"").decode("utf-8", "replace")
                                      .strip()[-200:]))
    return done.stdout if binary else (done.stdout or b"").decode("utf-8", "replace")


def read_config(repo, main_ref, path):
    """(commit sha, bytes, document) of the config at `main_ref`'s commit."""
    sha = _git(repo, ["rev-parse", "--verify", "%s^{commit}" % main_ref]).strip()
    if not re.match(r"^[0-9a-f]{40}$", sha):
        raise Refused("publish_config_unreadable",
                      "%s does not name a commit" % (main_ref,))
    raw = _git(repo, ["show", "%s:%s" % (sha, path)], binary=True)
    if not raw:
        raise Refused("publish_config_unreadable",
                      "%s:%s is empty, which configures nothing" % (sha[:7], path))
    try:
        text = raw.decode("utf-8-sig")
        document = json.loads(text, object_pairs_hook=_no_duplicate_keys)
    except (UnicodeDecodeError, ValueError) as exc:
        raise Refused("publish_config_unreadable",
                      "%s:%s is not a UTF-8 JSON document: %s"
                      % (sha[:7], path, exc)) from None
    return sha, raw, document


# ---------------------------------------------------------------------------
# shapes: every field read, typed, before anything is judged


def validate_config(document):
    if not isinstance(document, dict):
        raise Refused("publish_invalid", "the pipeline config is not an object")
    if document.get("schema") != PIPELINE_SCHEMA:
        raise Refused("publish_invalid",
                      "the pipeline config is not a %s document" % PIPELINE_SCHEMA)
    publish = document.get("publish")
    if not isinstance(publish, dict):
        raise Refused("publish_invalid", "the config names no publish stage")
    extra = sorted(set(document) - {"schema", "publish"})
    if extra:
        raise Refused("publish_invalid",
                      "the config carries %s, which no rule reads; the config's "
                      "origin is the git read, not a word in the file"
                      % ", ".join(extra))
    for key in ("stage", "credential"):
        if not _string(publish.get(key)):
            raise Refused("publish_invalid", "publish.%s is not named" % key)
    gates = publish.get("gates")
    if not isinstance(gates, list) or not gates or not all(_string(one) for one in gates):
        raise Refused("publish_invalid",
                      "publish.gates is not a non-empty list of gate names")
    if len(set(gates)) != len(gates):
        raise Refused("publish_invalid", "publish.gates names a gate twice")
    unknown = sorted(set(publish) - {"stage", "credential", "gates"})
    if unknown:
        raise Refused("publish_invalid",
                      "publish carries %s, which no rule reads" % ", ".join(unknown))
    return {"stage": publish["stage"], "credential": publish["credential"],
            "gates": list(gates)}


def validate_run(document):
    """The run as this gate reads it: every field typed, nothing left raw."""
    if not isinstance(document, dict):
        raise Refused("publish_invalid", "the run is not an object")
    if document.get("schema") != RUN_SCHEMA:
        raise Refused("publish_invalid", "the run is not a %s document" % RUN_SCHEMA)
    for key in ("run_id", "target", "trigger", "ref"):
        if not _string(document.get(key)):
            raise Refused("publish_invalid", "the run names no %s" % key)
    if not _hex64(document.get("config_sha256")):
        raise Refused("publish_invalid",
                      "the run names no sha256 of the config it loaded")
    rows = document.get("gates")
    if not isinstance(rows, dict):
        raise Refused("publish_invalid", "the run reports no gate")
    gates = {}
    for name, row in rows.items():
        if not _string(name) or not isinstance(row, dict):
            raise Refused("publish_invalid", "a gate result is not an object")
        if row.get("status") not in GATE_STATUSES:
            raise Refused("publish_invalid",
                          "the run's result for %r is not one of %s"
                          % (name, list(GATE_STATUSES)))
        if not _hex64(row.get("artifact_sha256")):
            raise Refused("publish_invalid",
                          "the run's result for %r names no artifact sha256, so it "
                          "is no result" % name)
        gates[name] = {"status": row["status"],
                       "artifact_sha256": row["artifact_sha256"]}
    artifact = document.get("artifact")
    if not isinstance(artifact, dict):
        raise Refused("publish_invalid", "the run names no artifact")
    if not _string(artifact.get("path")):
        raise Refused("publish_invalid", "the artifact has no path")
    if not isinstance(artifact.get("bytes"), int) or isinstance(artifact["bytes"], bool) \
            or artifact["bytes"] < 0:
        raise Refused("publish_invalid", "artifact.bytes is not a byte count")
    if not _hex64(artifact.get("sha256")):
        raise Refused("publish_invalid", "artifact.sha256 is not a sha256")
    for key in ("written", "complete"):
        if not isinstance(artifact.get(key), bool):
            raise Refused("publish_invalid", "artifact.%s is not a boolean" % key)
    ticket = document.get("ticket")
    if not isinstance(ticket, dict) or not _string(ticket.get("state")):
        raise Refused("publish_invalid", "the run names no ticket state")
    claim = document.get("claim")
    if claim is not None:
        if not isinstance(claim, dict) or claim.get("kind") != "cannot_publish":
            raise Refused("publish_invalid",
                          "the claim is not a cannot_publish claim")
        probe = claim.get("probe")
        if not isinstance(probe, dict) or not isinstance(probe.get("attempted"), bool) \
                or not isinstance(probe.get("refused"), bool):
            raise Refused("publish_invalid", "the claim names no probe")
    return {"run_id": document["run_id"], "target": document["target"],
            "trigger": document["trigger"], "ref": document["ref"],
            "at": document["at"] if _string(document.get("at")) else None,
            "config_sha256": document["config_sha256"], "gates": gates,
            "artifact": {"path": artifact["path"], "bytes": artifact["bytes"],
                         "sha256": artifact["sha256"],
                         "written": artifact["written"],
                         "complete": artifact["complete"]},
            "ticket": {"key": ticket.get("key"), "state": ticket["state"]},
            "claim": claim}


# ---------------------------------------------------------------------------
# the claim: a receipt of another run, on the same target, with a read-back


def _receipt(path, run_path, credential, target, run_id):
    candidate = Path(str(path))
    if not candidate.is_absolute():
        candidate = Path(run_path).parent / candidate
    document = gate_base.read_json_file(candidate, kind="json-object",
                                        name="receipt")
    problems = []
    if document.get("schema") != RECEIPT_SCHEMA:
        problems.append("it is not a %s document" % RECEIPT_SCHEMA)
    if document.get("run_id") == run_id:
        problems.append("it is this run's own record, not another run's")
    if document.get("credential") != credential:
        problems.append("its credential is %r, not %r"
                        % (document.get("credential"), credential))
    if document.get("target") != target:
        problems.append("its target is %r, not %r" % (document.get("target"), target))
    read_back = document.get("read_back")
    if not isinstance(read_back, dict) or not _hex64(read_back.get("sha256")) \
            or not isinstance(read_back.get("bytes"), int):
        problems.append("it carries no read-back of what the target holds")
    if not _string(document.get("at")):
        problems.append("it names no time")
    if problems:
        raise Refused("publish_claim_unproven",
                      "the control is no positive control: %s" % "; ".join(problems))
    return document


# ---------------------------------------------------------------------------
# the answer


def _warned(gates, names):
    return sorted(name for name in names if gates.get(name, {}).get("status") == "warn")


def _artifact_digest(path, run_path):
    """(bytes, sha256) of the artifact as it is on disk, or a typed refusal."""
    target = Path(str(path))
    if not target.is_absolute():
        target = Path(run_path).parent / target
    try:
        raw = target.read_bytes()
    except (OSError, ValueError) as exc:
        raise Refused("publish_output_corrupt",
                      "the artifact %s cannot be read: %s: %s"
                      % (path, type(exc).__name__, exc)) from None
    return len(raw), hashlib.sha256(raw).hexdigest()


def decide(config, config_commit, config_sha, run, run_path, scan_policy):
    """(publish, parked, code, detail, record) for one run; raises Refused."""
    # RUN-3: the config the run loaded is the one this gate read from main.
    if run["config_sha256"] != config_sha:
        raise Refused("publish_config_not_main",
                      "the run was built on config %s; the config at main is %s, so "
                      "the rules that admitted it are not merged main's"
                      % (run["config_sha256"][:7], config_sha[:7]))
    # RUN-3: the credential is scoped to a deployment from main.
    if run["trigger"] != MAIN_TRIGGER or run["ref"] != MAIN_REF:
        raise Refused("publish_credential_on_pr",
                      "a publish credential is granted to a push on %s; this run is "
                      "%r on %r" % (MAIN_REF, run["trigger"], run["ref"]))

    artifact = run["artifact"]
    # PUB-1, RUN-3: every gate the config names passed on this artifact.
    for name in config["gates"]:
        row = run["gates"].get(name)
        if row is None:
            raise Refused("publish_gate_missing",
                          "the config names gate %r and the run reports no result "
                          "for it" % name)
        if row["status"] == "fail":
            raise Refused("publish_gate_failed",
                          "gate %r failed on %s" % (name, artifact["path"]))
        if row["artifact_sha256"] != artifact["sha256"]:
            raise Refused("publish_gate_elsewhere",
                          "gate %r passed on artifact %s, not on %s"
                          % (name, row["artifact_sha256"][:7], artifact["sha256"][:7]))
    for name, row in sorted(run["gates"].items()):
        if name not in config["gates"] and row["status"] == "fail":
            raise Refused("publish_gate_failed",
                          "gate %r, which the config does not name, failed; a failed "
                          "gate the config forgets is still a failed gate" % name)

    # table 5 #27: a closed ticket publishes nothing.
    if run["ticket"]["state"] != "open":
        raise Refused("publish_ticket_closed",
                      "ticket %r is %r" % (run["ticket"].get("key"),
                                           run["ticket"]["state"]))

    # COU-3, table 5 #37: a park is accepted on a probe and a receipt, nothing else.
    if run["claim"] is not None:
        probe = run["claim"]["probe"]
        if probe.get("attempted") is not True or probe.get("refused") is not True:
            raise Refused("publish_claim_unproven",
                          "the claim carries no probe that was attempted and refused")
        control = run["claim"].get("control")
        receipt_path = control.get("receipt") if isinstance(control, dict) else None
        if not _string(receipt_path):
            raise Refused("publish_claim_unproven",
                          "the claim carries no positive control: a probe alone "
                          "proves nothing")
        receipt = _receipt(receipt_path, run_path, config["credential"],
                           run["target"], run["run_id"])
        return (False, True, "publish_parked",
                "%s cannot publish to %s: the probe was refused, and run %s did "
                "publish there through the same credential"
                % (run["run_id"], run["target"], receipt.get("run_id")), None)

    # RUN-3, table 5 #27: the artifact on disk is the artifact the gates passed.
    if not artifact["written"]:
        raise Refused("publish_output_corrupt",
                      "the artifact %s was never written" % artifact["path"])
    if not artifact["complete"]:
        raise Refused("publish_output_corrupt",
                      "the artifact %s is not complete: a truncated or partially "
                      "written file is not publishable" % artifact["path"])
    found_bytes, found_sha = _artifact_digest(artifact["path"], run_path)
    if found_sha != artifact["sha256"]:
        raise Refused("publish_output_corrupt",
                      "the artifact at %s hashes to %s, not to the %s the gates "
                      "passed" % (artifact["path"], found_sha[:7],
                                  artifact["sha256"][:7]))
    if found_bytes != artifact["bytes"]:
        raise Refused("publish_output_corrupt",
                      "the artifact at %s is %d bytes, not the %d the run declares"
                      % (artifact["path"], found_bytes, artifact["bytes"]))

    record = {
        "schema": RECORD_SCHEMA,
        "run_id": run["run_id"],
        "target": run["target"],
        "stage": config["stage"],
        "artifact": {"path": artifact["path"], "sha256": found_sha,
                     "bytes": found_bytes},
        "gates": {name: run["gates"][name]["status"] for name in config["gates"]},
        "credential": config["credential"],
        "config": {"commit": config_commit, "document_sha256": config_sha},
    }
    if run["at"]:
        record["decided_at"] = run["at"]

    # STO-6: the permission is an outbound write and passes the scan first.
    body = json.dumps(record, sort_keys=True)
    try:
        outbound_scan.require_allowed("write", run["target"], body=body,
                                      policy=scan_policy)
    except outbound_scan.OutboundRefused as exc:
        raise Refused("publish_scan_refused",
                      "the outbound scan refused the permission: %s"
                      % exc.reason) from None
    return True, False, "publish_allowed", "", record


def write_record(out, record):
    """Write the permission atomically; return its path."""
    folder = Path(out)
    try:
        folder.mkdir(parents=True, exist_ok=True)
        if not folder.is_dir():
            raise OSError("the output is not a folder")
        handle, temp = tempfile.mkstemp(prefix=".publish-", dir=str(folder))
        try:
            with os.fdopen(handle, "w", encoding="utf-8", newline="\n") as stream:
                stream.write(json.dumps(record, indent=2, sort_keys=True) + "\n")
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temp, folder / RECORD_NAME)
        except OSError:
            try:
                os.unlink(temp)
            except OSError:
                pass
            raise
    except OSError as exc:
        raise Refused("publish_invalid",
                      "the output folder %s cannot be written: %s: %s"
                      % (out, type(exc).__name__, exc)) from None
    return str(folder / RECORD_NAME)


def clear_record(out):
    """A refused run leaves no permission behind; a stale one is removed."""
    try:
        stale = Path(out) / RECORD_NAME
        if stale.is_file():
            stale.unlink()
    except OSError:
        pass


def main(argv=None):
    parser = argparse.ArgumentParser(
        description="May this run publish? (RUN-3) Prints one JSON report.")
    parser.add_argument("--repo", required=True, help="the project's checkout")
    parser.add_argument("--main-ref", required=True,
                        help="the remote-tracking ref of merged main, e.g. "
                             "refs/remotes/origin/main")
    parser.add_argument("--pipeline", required=True,
                        help="the config's path inside that commit")
    parser.add_argument("--run", required=True, help="this run's own report")
    parser.add_argument("--out", required=True, help="where publish.json goes")
    parser.add_argument("--scan-policy", default=None,
                        help="the project's data_policy for the outbound scan")
    args = parser.parse_args(sys.argv[1:] if argv is None else list(argv))

    report = {"ok": False, "publish": False, "parked": False, "code": None,
              "detail": "", "credential": None, "warnings": [], "run_id": "",
              "target": "", "stage": "", "record": None, "config_commit": None,
              "config_sha256": None}
    try:
        config_commit, config_raw, config_document = read_config(
            args.repo, args.main_ref, args.pipeline)
        config = validate_config(config_document)
        run = validate_run(gate_base.read_json_file(args.run, kind="json-object",
                                                    name="run"))
        policy = (gate_base.read_json_file(args.scan_policy, kind="json-object",
                                           name="scan_policy")
                  if args.scan_policy else None)
        report.update(run_id=run["run_id"], target=run["target"],
                      stage=config["stage"], config_commit=config_commit,
                      config_sha256=hashlib.sha256(config_raw).hexdigest(),
                      warnings=_warned(run["gates"], config["gates"]))
        publish, parked, code, detail, record = decide(
            config, config_commit, hashlib.sha256(config_raw).hexdigest(), run,
            args.run, policy)
        if publish:
            report["record"] = write_record(args.out, record)
            report["credential"] = config["credential"]
        report.update(ok=True, publish=publish, parked=parked, code=code,
                      detail=detail)
        print(json.dumps(report, indent=2))
        return EXIT_PARKED if parked else EXIT_PUBLISHED
    except (Refused, gate_base.InputRefused) as exc:
        clear_record(args.out)
        report.update(ok=False, publish=False, parked=False, code=exc.code,
                      detail=exc.detail if isinstance(exc, Refused) else str(exc))
        if isinstance(exc, gate_base.InputRefused):
            report["counts"] = exc.counts
        print(json.dumps(report, indent=2))
        return EXIT_REFUSED

if __name__ == "__main__":
    sys.exit(main())
