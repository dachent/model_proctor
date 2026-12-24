#!/usr/bin/env python3
"""publish_gate — RUN-3: what may be published, from where, and on what evidence.

The plan's rule (RUN-3, table 5 #8 and #27): a project publishes only after every
gate has passed **on the final artifact**, only from a `main` pipeline whose
config was read from merged `main` (never from a pull request's head), with a
credential scoped to that deployment. `docs/PUBLISH-GATE.md` is the spec this
module implements; where the two disagree, the document is the intent and this
file is the code under review.

What this module is not: it mints no credential and performs no deployment. It
answers one question — may this run publish? — and on `yes` it writes the one
artifact a publish leaves behind here, `publish.json`, a record naming the config
document it read, every gate's answer, the artifact's digest and the credential
*name*. A credential's value is never read, held or printed.

The write the record makes is an outbound write, so it passes
`core/outbound_scan.py` first (STO-6): without a policy naming a wired engine the
fail-closed stub refuses, and so does this gate.

A "we cannot publish" claim (COU-3, table 5 #37) is a park, and a park needs a
**probe** (the attempt, and that it was refused) plus a **positive control** (a
publish record showing the same stage and credential working on this target).
A probe alone is a claim, not evidence, and is refused.

Inputs are read through `core/gate_base.py` (CTL-2): a missing, empty, unreadable,
duplicated or wrongly shaped input is a counted refusal, never an empty document.

Exit status: 0 publish allowed, 1 refused, 3 the park claim was accepted.

Stdlib only, Python 3.10.

CLI:
  python packages/arguspilot/publish_gate.py --pipeline p.json --run r.json \\
      --out <folder> [--scan-policy <policy.json>]
"""
import argparse
import hashlib
import json
import os
import re
import sys
from pathlib import Path

_REPO = Path(__file__).resolve().parents[2]
_CORE = _REPO / "core"
if str(_CORE) not in sys.path:
    sys.path.insert(0, str(_CORE))

import gate_base  # noqa: E402
import outbound_scan  # noqa: E402

# The controls this module ships; core/control_registry.py scans it.
CONTROLS = (
    "s10-publish-config-not-main",
    "s10-publish-credential-on-pr",
    "s10-publish-gate-failed",
    "s10-publish-output-corrupt",
    "s10-publish-ticket-closed",
    "s10-publish-claim-unproven",
    "s10-publish-scan-refused",
)

CODES = (
    "publish_config_not_main",
    "publish_credential_on_pr",
    "publish_gate_missing",
    "publish_gate_failed",
    "publish_output_corrupt",
    "publish_ticket_closed",
    "publish_claim_unproven",
    "publish_scan_refused",
    "publish_invalid",
)

PIPELINE_SCHEMA = "bvh.publish.pipeline/1"
RUN_SCHEMA = "bvh.publish.run/1"
RECORD_SCHEMA = "bvh.publish.record/1"
RECORD_NAME = "publish.json"
MAIN_TRIGGER = "push"
MAIN_REF = "refs/heads/main"
GATE_STATUSES = ("pass", "warn", "fail")
EXIT_PUBLISHED, EXIT_REFUSED, EXIT_PARKED = 0, 1, 3
HEX64 = re.compile(r"^[0-9a-f]{64}$")


class PublishRefused(RuntimeError):
    """A publish the gate will not allow; the code is the report's answer."""

    def __init__(self, code, detail=""):
        self.code = code
        self.detail = detail
        super().__init__("%s: %s" % (code, detail) if detail else code)


class Decision(object):
    """One answer: whether to publish, under which credential, and why not."""

    def __init__(self):
        self.publish = False
        self.credential = None
        self.code = None
        self.detail = ""
        self.warnings = []
        self.parked = False
        self.record = None
        self.run_id = ""
        self.target = ""
        self.stage = ""

    def as_dict(self):
        return {"ok": self.publish or self.parked, "publish": self.publish,
                "parked": self.parked, "code": self.code, "detail": self.detail,
                "credential": self.credential, "warnings": list(self.warnings),
                "run_id": self.run_id, "target": self.target, "stage": self.stage,
                "record": self.record}


def _require(condition, code, detail):
    if not condition:
        raise PublishRefused(code, detail)


def _string(value):
    return isinstance(value, str) and bool(value.strip())


def publish_shape(pipeline, run):
    """Every field this gate reads is present, of its type, before anything is judged."""
    _require(isinstance(pipeline, dict), "publish_invalid", "the pipeline config is not an object")
    _require(pipeline.get("schema") == PIPELINE_SCHEMA, "publish_invalid",
             "the pipeline config is not a %s document" % PIPELINE_SCHEMA)
    publish = pipeline.get("publish")
    _require(isinstance(publish, dict), "publish_invalid", "the config names no publish stage")
    for key in ("stage", "credential"):
        _require(_string(publish.get(key)), "publish_invalid",
                 "publish.%s is not named" % key)
    gates = publish.get("gates")
    _require(isinstance(gates, list) and gates
             and all(_string(name) for name in gates), "publish_invalid",
             "publish.gates is not a non-empty list of gate names")
    _require(len(set(gates)) == len(gates), "publish_invalid",
             "publish.gates names a gate twice")
    _require(isinstance(run, dict) and run.get("schema") == RUN_SCHEMA,
             "publish_invalid", "the run is not a %s document" % RUN_SCHEMA)
    _require(_string(run.get("run_id")), "publish_invalid", "the run names no run_id")
    _require(_string(run.get("target")), "publish_invalid", "the run names no target")
    _require(_string(run.get("trigger")), "publish_invalid", "the run names no trigger")
    _require(_string(run.get("ref")), "publish_invalid", "the run names no ref")
    results = run.get("gates")
    _require(isinstance(results, dict), "publish_invalid", "the run reports no gate")
    for name, row in results.items():
        _require(isinstance(row, dict) and row.get("status") in GATE_STATUSES,
                 "publish_invalid",
                 "the run's result for %r is not one of %s" % (name, list(GATE_STATUSES)))
    artifact = run.get("artifact")
    _require(isinstance(artifact, dict), "publish_invalid", "the run names no artifact")
    _require(_string(artifact.get("path")), "publish_invalid", "the artifact has no path")
    _require(isinstance(artifact.get("written"), bool), "publish_invalid",
             "artifact.written is not a boolean")
    _require(isinstance(artifact.get("complete"), bool), "publish_invalid",
             "artifact.complete is not a boolean")
    ticket = run.get("ticket")
    _require(isinstance(ticket, dict) and _string(ticket.get("state")),
             "publish_invalid", "the run names no ticket state")


def _claim(claim, run, run_path, publish, decision):
    """A park is accepted only with a probe and a control that shows a good publish."""
    _require(isinstance(claim, dict) and claim.get("kind") == "cannot_publish",
             "publish_invalid", "the claim is not a cannot_publish claim")
    probe = claim.get("probe")
    _require(isinstance(probe, dict) and probe.get("attempted") is True
             and probe.get("refused") is True, "publish_claim_unproven",
             "the claim carries no probe that was refused")
    control = claim.get("control")
    _require(isinstance(control, dict) and _string(control.get("record")),
             "publish_claim_unproven",
             "the claim carries no positive control: a probe alone proves nothing")
    path = Path(str(control["record"]))
    if not path.is_absolute():
        path = Path(run_path).parent / path
    try:
        record = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise PublishRefused("publish_claim_unproven",
                             "the control record cannot be read: %s: %s"
                             % (type(exc).__name__, exc)) from None
    for key, wanted in (("schema", RECORD_SCHEMA), ("stage", publish["stage"]),
                        ("credential", publish["credential"]),
                        ("target", run["target"])):
        if record.get(key) != wanted:
            raise PublishRefused(
                "publish_claim_unproven",
                "the control record's %s is %r, not %r" % (key, record.get(key), wanted))
    decision.parked = True
    decision.code = "publish_parked"
    decision.detail = ("the claim is proven: %s of %s cannot publish to %s, and %s "
                       "did through the same stage and credential"
                       % (run["run_id"], run["ref"], run["target"],
                          record.get("run_id")))
    return decision


def _warned(gates, results):
    """The gates that answered `warn`: tolerated only while the output survives."""
    return sorted(name for name in gates
                  if isinstance(results.get(name), dict)
                  and results[name].get("status") == "warn")


def decide(pipeline, run, run_path, scan_policy=None):
    """The answer for one run. Raises PublishRefused; never writes anything."""
    publish = pipeline["publish"]
    decision = Decision()
    decision.run_id = run["run_id"]
    decision.target = run["target"]
    decision.stage = publish["stage"]
    decision.warnings = _warned(publish["gates"], run["gates"])

    # RUN-3: the config that counts is the merged main branch's.
    if pipeline.get("config_ref") != "main":
        raise PublishRefused("publish_config_not_main",
                             "the pipeline config was read from %r; a publish reads "
                             "merged main" % (pipeline.get("config_ref"),))
    # RUN-3: the credential is scoped to a deployment from main.
    if run["trigger"] != MAIN_TRIGGER or run["ref"] != MAIN_REF:
        raise PublishRefused("publish_credential_on_pr",
                             "a publish credential is granted to a push on %s; this "
                             "run is %r on %r"
                             % (MAIN_REF, run["trigger"], run["ref"]))

    # PUB-1, RUN-3: every gate the config names passed on this artifact.
    for name in publish["gates"]:
        row = run["gates"].get(name)
        if row is None:
            raise PublishRefused("publish_gate_missing",
                                 "the config names gate %r and the run reports no "
                                 "result for it" % name)
        if row["status"] == "fail":
            raise PublishRefused("publish_gate_failed",
                                 "gate %r failed on %s" % (name,
                                                           run["artifact"]["path"]))

    # RUN-3, table 5 #27: a WARN that corrupts the output is not a warning.
    artifact = run["artifact"]
    if not artifact["written"]:
        raise PublishRefused("publish_output_corrupt",
                             "the artifact %s was never written" % artifact["path"])
    if not artifact["complete"]:
        raise PublishRefused("publish_output_corrupt",
                             "the artifact %s is not complete: a truncated or "
                             "partially written file is not publishable"
                             % artifact["path"])
    if not (isinstance(artifact.get("sha256"), str)
            and HEX64.match(artifact["sha256"])):
        raise PublishRefused("publish_output_corrupt",
                             "the artifact %s carries no sha256 of its final bytes"
                             % artifact["path"])

    # table 5 #27: a closed ticket publishes nothing.
    if run["ticket"]["state"] != "open":
        raise PublishRefused("publish_ticket_closed",
                             "ticket %r is %r" % (run["ticket"].get("key"),
                                                  run["ticket"]["state"]))

    # COU-3, table 5 #37: a park needs a probe and a positive control.
    if run.get("claim") is not None:
        return _claim(run["claim"], run, run_path, publish, decision)

    record = {
        "schema": RECORD_SCHEMA,
        "run_id": run["run_id"],
        "target": run["target"],
        "stage": publish["stage"],
        "artifact": {"path": artifact["path"], "sha256": artifact["sha256"]},
        "gates": {name: run["gates"][name]["status"] for name in publish["gates"]},
        "credential": publish["credential"],
        "config_ref": pipeline.get("config_ref"),
        "config_sha256": hashlib.sha256(
            json.dumps(pipeline, sort_keys=True).encode("utf-8")).hexdigest(),
    }
    if _string(run.get("at")):
        record["decided_at"] = run["at"]

    # STO-6: the record is an outbound write and passes the scan first.
    body = json.dumps(record, sort_keys=True)
    try:
        outbound_scan.require_allowed("write", run["target"], body=body,
                                      policy=scan_policy)
    except outbound_scan.OutboundRefused as exc:
        raise PublishRefused("publish_scan_refused",
                             "the outbound scan refused the record: %s"
                             % exc.reason) from None

    decision.publish = True
    decision.credential = publish["credential"]
    decision.record = record
    decision.code = "publish_allowed"
    return decision


def read_inputs(pipeline_path, run_path, policy_path=None):
    """The three named files, through the one input reader (CTL-2)."""
    sources = [gate_base.Source("pipeline", str(pipeline_path), kind="json-object"),
               gate_base.Source("run", str(run_path), kind="json-object")]
    if policy_path is not None:
        sources.append(gate_base.Source("scan_policy", str(policy_path),
                                        kind="json-object"))
    inputs = gate_base.read_required(sources)
    policy = inputs.value("scan_policy") if policy_path is not None else None
    return inputs.value("pipeline"), inputs.value("run"), policy


def write_record(out, decision):
    """Write the one artifact a publish leaves here; return its path."""
    folder = Path(out)
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / RECORD_NAME
    path.write_text(json.dumps(decision.record, indent=2, sort_keys=True) + "\n",
                    encoding="utf-8", newline="\n")
    return str(path)


def main(argv=None):
    parser = argparse.ArgumentParser(
        description="May this run publish? (RUN-3) Prints one JSON report.")
    parser.add_argument("--pipeline", required=True, help="the config read from main")
    parser.add_argument("--run", required=True, help="this run's own report")
    parser.add_argument("--out", required=True, help="where publish.json goes")
    parser.add_argument("--scan-policy", default=None,
                        help="the project's data_policy for the outbound scan")
    args = parser.parse_args(sys.argv[1:] if argv is None else list(argv))

    try:
        pipeline, run, policy = read_inputs(args.pipeline, args.run,
                                            args.scan_policy)
    except gate_base.InputRefused as exc:
        print(json.dumps({"ok": False, "publish": False, "code": exc.code,
                          "detail": str(exc), "counts": exc.counts,
                          "credential": None}, indent=2))
        return EXIT_REFUSED

    decision = Decision()
    try:
        publish_shape(pipeline, run)
        decision = decide(pipeline, run, args.run, policy)
    except PublishRefused as exc:
        decision.code = exc.code
        decision.detail = exc.detail
        if isinstance(run, dict):
            decision.run_id = str(run.get("run_id") or "")
            decision.target = str(run.get("target") or "")
            publish = pipeline.get("publish") if isinstance(pipeline, dict) else None
            if isinstance(publish, dict):
                decision.stage = str(publish.get("stage") or "")
                decision.warnings = _warned(publish.get("gates") or [],
                                            run.get("gates") or {})
        report = decision.as_dict()
        report.update(ok=False, publish=False, parked=False)
        print(json.dumps(report, indent=2))
        return EXIT_REFUSED

    status = EXIT_PARKED if decision.parked else EXIT_PUBLISHED
    if decision.publish:
        decision.record = write_record(args.out, decision)
    print(json.dumps(decision.as_dict(), indent=2))
    return status


if __name__ == "__main__":
    sys.exit(main())
