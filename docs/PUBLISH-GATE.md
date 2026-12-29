# The publish gate (RUN-3, PUB-1a/d)

What this document is: the spec `packages/arguspilot/publish_gate.py` implements,
and the answer to "may this run publish?" for one project's publish path. It is
the S10 leg of RUN-3 (plan table 5 #8, #27, #37). The live publish on a real
target — with the target's own credential and its own read-back — is that
target's onboarding (the plan's `docs/ONBOARDING.md`, written by S-E2Ea; it is not
in this tree yet), not this build.

## The rule

A project publishes an artifact only when **all** of these hold:

1. **The config is merged `main`'s.** The gate reads the config itself, with git,
   from the commit the named remote-tracking ref points at
   (`git show <commit>:<path>`) — never from the work tree, and never from a word
   inside the document. The run must also declare the sha256 of the config it
   loaded, and that must be the hash of the bytes the gate read. A pipeline that
   read a doctored copy from a pull request's head is refused, and so is one that
   drops a gate there and says `config_ref: main`.
2. **The run is a push on `main`.** A publish credential is scoped to a
   deployment from `main`. A run triggered by a pull request, or a push on any
   other ref, is granted no credential and publishes nothing.
3. **Every gate the config names passed on *this* artifact.** A gate result is a
   result only when it carries the artifact's sha256; one that names another
   artifact, or none, is no result. A gate the config names and the run omits is
   refused, and a failure in a gate the config does *not* name is refused too: a
   failed gate the config forgets is still a failed gate.
4. **The artifact on disk is the artifact the gates passed.** The gate opens the
   file, counts its bytes, hashes them, and compares both with the run's
   declaration. A partially written or truncated file is not publishable, and a
   `warn` is tolerated only while the output survives it (table 5 #27).
5. **The ticket is open.** A closed ticket publishes nothing (table 5 #27,
   CLO-3).
6. **The write passes the scan.** The permission the gate writes is an outbound
   write and passes `core/outbound_scan.py` (STO-6) first. With no policy naming
   a wired engine the fail-closed stub refuses, and so does this gate.
7. **A "cannot publish" claim is proven, not asserted.** A park needs a *probe*
   (the attempt, and that it was refused) **and** a *positive control*: the
   receipt of **another** run, with the same credential name and the same target
   and a read-back of what the target holds. A probe alone, this run's own
   record, or a hand-typed file is refused (table 5 #37, COU-3).

## The two documents it reads

`--main-ref` — **only** a full `refs/remotes/<remote>/<branch>`, with `<branch>` the
protected branch named by `--branch` (default `main`). Anything else — `HEAD`, a
tag, a bare commit, `origin/main`, `refs/heads/main` — is refused with
`publish_ref_invalid`: nothing but the fetched remote branch may decide what the
rules are. The commit is resolved with `git show-ref --verify`, and every git call
runs with `GIT_*` stripped from the environment, so a `GIT_DIR` in the caller's
shell cannot point the gate at another repository.

`--pipeline` — the config's path *inside the repository* (the gate reads the
document from the commit; the path is only where to look):

```json
{"schema": "bvh.publish.pipeline/1",
 "publish": {"stage": "publish", "credential": "PUBLISH_TOKEN",
             "gates": ["suite", "counts", "replay"]}}
```

`--run` — what this run did:

```json
{"schema": "bvh.publish.run/1",
 "run_id": "run-101", "trigger": "push", "ref": "refs/heads/main",
 "target": "docs-site", "config_sha256": "<64 hex>",
 "gates": {"suite": {"status": "pass", "artifact_sha256": "<64 hex>"},
           "counts": {"status": "warn", "artifact_sha256": "<64 hex>"},
           "replay": {"status": "pass", "artifact_sha256": "<64 hex>"}},
 "artifact": {"path": "dist/report.json", "bytes": 42, "sha256": "<64 hex>",
              "written": true, "complete": true},
 "ticket": {"key": "PROJ-11", "state": "open"},
 "claim": {"kind": "cannot_publish",
           "probe": {"attempted": true, "refused": true, "reason": "..."},
           "control": {"receipt": "receipts/run-77.json"}}}
```

`artifact.path` is absolute, or relative to the run document's own folder; a path
inside the gate's own `--out` folder is refused. `claim` is present only when the
run parks. The credential is a **name**: its value is never read, held, written or
printed by this gate; minting and scoping it is the pipeline's job.

## The two records, and what is refused

On `publish yes` the gate writes `<out>/publish.json`, atomically — the
**permission**: one `bvh.publish.record/1` naming the run, the target, the stage,
the artifact and its sha256 and byte count, every gate's answer, the credential
name, the config's commit and document hash, and `gated_at`, the moment the gate
decided. A refusal removes any permission of an earlier run **first**, before any
other work, so an empty folder is the evidence of refusal; if one cannot be
removed the gate exits `2` with `stale_permission_left` and names the path.

**A publisher's own check, before it uses a permission:** the record's `run_id`
must be the run about to publish, its `artifact.sha256` must be the digest of the
bytes being deployed, and its `gated_at` must be recent enough for the deployment
window the project states. A permission that names another run, another artifact or
an older gate time is not a permission to publish: the gate is the only writer, and
these three fields are what a reader checks it against.

The **receipt** is not written here. The publish step writes `receipt.json` after
the deploy, with what it read back from the target. Its key set is closed and every
field typed:

```json
{"schema": "bvh.publish.receipt/1", "run_id": "run-77",
 "credential": "PUBLISH_TOKEN", "target": "docs-site",
 "artifact": {"path": "dist/report.json", "sha256": "<64 hex>", "bytes": 42},
 "read_back": {"sha256": "<64 hex>", "bytes": 42},
 "at": "2026-12-19T23:00:00Z"}
```

`run_id` is another run's, non-empty and without outer spaces; `read_back.sha256`
must equal `artifact.sha256` (a read-back that differs shows the publish did not
land); both byte counts are above zero; `at` is a time with a zone, not in the
future. Anything missing, extra, null, empty or of another type is refused.

| code | when |
|---|---|
| `publish_ref_invalid` | `--main-ref` is not `refs/remotes/<remote>/<branch>`, or names no ref of that repository |
| `publish_config_unreadable` | the commit's config is empty, not UTF-8, not JSON, or git itself failed |
| `publish_config_not_main` | the run declares another config than the one at `main` |
| `publish_credential_on_pr` | the run is not a push on `refs/heads/main` |
| `publish_gate_missing` | the config names a gate the run reports nothing for |
| `publish_gate_failed` | a named gate failed, or a gate the config does not name failed |
| `publish_gate_elsewhere` | a gate passed on another artifact, or names none |
| `publish_output_corrupt` | the artifact is not written, not complete, unreadable, or its bytes or sha256 differ from the declaration |
| `publish_ticket_closed` | the ticket's state is not `open` |
| `publish_claim_unproven` | a park without a probe, without a control, or with a control that is no other run's receipt on that target |
| `publish_scan_refused` | the outbound scan refused the permission (STO-6) |
| `stale_permission_left` | a permission of an earlier run cannot be removed (exit 2) |
| `publish_invalid` | either document is not of its schema, carries a field this gate does not read, or names an artifact inside `--out` |
| `inputs_incomplete`, `inputs_none`, `input_*` | an input file is missing, empty, unreadable or duplicated — `core/gate_base.py`'s counted refusal (CTL-2) |

Exit status: `0` publish allowed, `1` refused, `2` a stale permission could not be
removed, `3` the park claim was accepted.

## What this gate takes on trust, and what it does not show

It trusts the run's own report for the gate *statuses* and the ticket state, and
it reads the artifact and the config itself: whoever writes the run document can
still claim a gate passed, but not that a file is what it is not. The pinned
check and the required CI on `main` are what make a doctored pipeline visible.

This gate mints no credential and performs no deployment. The live publish, and
the receipt that proves it, are the target's onboarding.
