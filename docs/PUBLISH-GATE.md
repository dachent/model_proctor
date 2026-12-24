# The publish gate (RUN-3, PUB-1a/d)

What this document is: the spec `packages/arguspilot/publish_gate.py` implements,
and the answer to "may this run publish?" for one project's publish path. It is
the S10 leg of RUN-3 (plan table 5 #8, #27, #37) and it is written before a
target project is onboarded, because RUN-3's live publish on a real target is that
target's onboarding (`docs/ONBOARDING.md`), not this build.

## The rule

A project publishes an artifact only when **all** of these hold:

1. **The config is merged `main`'s.** The pipeline document was read from `main`,
   never from a pull request's head. A publish step whose config came from the
   pull request it is testing is the failure RUN-3 names: the PR would carry the
   rules that admit it.
2. **The run is a push on `main`.** A publish credential is scoped to a
   deployment from `main`. A run triggered by a pull request, a merge request, a
   tag or a branch other than `main` is granted no credential and publishes
   nothing.
3. **Every gate the config names passed on this artifact.** Not on an earlier
   artifact, not on the previous run: the run's own report names a result per
   gate, for the artifact it is about to publish.
4. **The artifact is complete.** A partially written or truncated file is not
   publishable. A `warn` is tolerated only while the output survives it: a WARN
   that corrupts the output is a failed publish (table 5 #27).
5. **The ticket is open.** A closed ticket publishes nothing (table 5 #27,
   CLO-3).
6. **The write passes the scan.** The record the publish leaves behind is an
   outbound write and passes `core/outbound_scan.py` (STO-6) first. With no
   policy naming a wired engine the fail-closed stub refuses, and so does this
   gate.
7. **A "cannot publish" claim is proven, not asserted.** A park needs a *probe*
   (the attempt, and that it was refused) **and** a *positive control*: a publish
   record showing the same stage and the same credential working on the same
   target. A probe alone is a claim (table 5 #37, COU-3).

## The two documents

`--pipeline` — the config, as read from merged `main`:

```json
{"schema": "bvh.publish.pipeline/1",
 "config_ref": "main",
 "publish": {"stage": "publish", "credential": "PUBLISH_TOKEN",
             "gates": ["suite", "counts", "replay"]}}
```

`--run` — what this run did:

```json
{"schema": "bvh.publish.run/1",
 "run_id": "run-101", "trigger": "push", "ref": "refs/heads/main",
 "target": "docs-site",
 "gates": {"suite": {"status": "pass"}, "counts": {"status": "warn"},
           "replay": {"status": "pass"}},
 "artifact": {"path": "dist/report.json", "sha256": "<64 hex>", "bytes": 42,
              "written": true, "complete": true},
 "ticket": {"key": "PROJ-11", "state": "open"},
 "claim": {"kind": "cannot_publish",
           "probe": {"attempted": true, "refused": true, "reason": "..."},
           "control": {"record": "control.record.json"}}}
```

`claim` is present only when the run parks. `control.record` is a path, absolute
or relative to the run document's folder.

The credential is a **name**. Its value is never read, held, written or printed
by this gate; minting and scoping it is the pipeline's job, and the name in the
record is the scope the pipeline must use.

## The record, and what is refused

On `publish yes` the gate writes `<out>/publish.json` — one
`bvh.publish.record/1` document naming the run, the target, the stage, the
artifact and its sha256, every gate's answer, the credential name, the config's
ref and the sha256 of the config document it read. On a refusal nothing is
written: an empty output folder is the evidence that no artifact and no
credential left the gate.

| code | when |
|---|---|
| `publish_config_not_main` | the config's `config_ref` is not `main` |
| `publish_credential_on_pr` | the run is not a push on `refs/heads/main` (a pull request is the named case) |
| `publish_gate_missing` | the config names a gate the run reports nothing for |
| `publish_gate_failed` | a named gate answered `fail` |
| `publish_output_corrupt` | the artifact was not written, is not complete, or carries no sha256 |
| `publish_ticket_closed` | the ticket's state is not `open` |
| `publish_claim_unproven` | a park claim with no probe, or no positive control that shows a good publish |
| `publish_scan_refused` | the outbound scan refused the record (STO-6) |
| `publish_invalid` | either document is not of its schema, or misses a field this gate reads |
| `inputs_incomplete`, `inputs_none`, `input_*` | an input file is missing, empty, unreadable or duplicated — `core/gate_base.py`'s counted refusal (CTL-2) |

Exit status: `0` publish allowed, `1` refused, `3` the park claim was accepted
and there is nothing to publish.

## What this gate takes on trust, and what it does not show

It trusts the run's own report: the gate results, the artifact's `complete` flag
and its sha256, and the ticket's state. Whoever can write those files can write
the answer — the same limit `core/sprint_ab.py` states for its arms. What is
*not* taken on trust is the config's origin: `config_ref` is read from the
document, and a pipeline that read its config from a PR head says so or lies;
the pinned check and the required CI on `main` are what make the lie detectable.

This gate mints no credential and performs no deployment. The live publish on a
real target, with the target's own credential and its own read-back, is that
target's onboarding; RUN-3's live leg is deferred there (`docs/ONBOARDING.md`).
