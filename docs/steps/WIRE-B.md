# WIRE-B — the operator's commands, and the guard against modules nobody calls

Lane WIRE-B of sprint 2. Base `step/S7b` (7d0d158, then merged f58c5b0). Plan
rows: 194 (OPS-1), 563 and 4.10, 3.4; the modules of `briefs/unused_modules.txt`.

## Packages

| Pkg | Delivers | Files |
|---|---|---|
| P1 | `backup`, `restore`, `accept-restore`, `settle`; `reconcile` says what it did not settle | `packages/arguspilot/ops.py`, `tests/test_ops_restore.py` |
| P2 | doctor's figures with their reading times and the module that owes each; one clean exit code | `packages/arguspilot/views.py`, `ops.py`, `tests/test_doctor.py` |
| P3 | one name to type: `arguspilot <verb>`, `runproctor doctor/status` | `packages/arguspilot/console.py`, `gov/install_release.py`, `tests/test_console.py` |
| P4 | the wires: `run_lease --sandbox` (STO-1), `sprint_ab` → `quarantine` (CTL-5) | `run_lease.py`, `core/sprint_ab.py` |
| P5 | the guard: every shipped module is reached, named, or owed | `core/tests/test_shipped_callers.py` |
| P6 | PLN-4's mint at dispatch, and COU-2's round record at the plan gate (WIRE-A's two, given to this lane) | `packages/arguspilot/gov/mint.py`, `gov/council_gate.py`, one call line each in `gov/dispatch.py` |

## The reachability rule (the lead's ruling of 2026-12-25)

A module is **reached** when a shipped entry point really uses it: the governor
(`gov/tick.py`), the operator verbs (`ops.py`), the installer
(`gov/install_release.py`, `scripts/install.py`), another reached module, or a CI
step that judges the repository itself (`--check`, `ab_spec before_b`, `produce`).

An import proves **loading, not calling**: a module a reached file imports is
reached, and a `.py` path counts only from the short reviewed list in the test.

A **registry row is not a caller**: `core/seed_runner.py` runs a module's own
refusal on an invented input — that is its test, not a use. Neither is a test,
nor a README's "how to run its selftest".

Two more ways a module may stand, both checked by
`core/tests/test_shipped_callers.py`:

- **named**: a shipped instruction the lane loads (`AGENTS.md` or
  `harnesses/kimi-code/skill/model-proctor/SKILL.md`) names the exact command
  **and the moment** it is owed. The test reads the file and the text. Every
  command is relative to the harness root; a lane in another repository runs it
  with that root in hand, as the skill says.
- **owed**: another lane's module, with the place that lane calls it from. This
  list must be empty at the merge; it is printed by the test.

## Owed by WIRE-A (what is left after the merge of step/WIRE-A)

| module | plan row | the place the governor calls it |
|---|---|---|
| core/usage_log.py | GOV-5 | gov/tick.py: the usage the host reported, stored UNKNOWN never 0 |
| packages/arguspilot/bar/train.py | MRG-3 | gov/tick.py, the merge train's turn |
| packages/arguspilot/closure_drift.py | CLO-4 | gov/tick.py, the board publish |
| packages/arguspilot/closure_scope.py | CLO-1, CLO-2 | gov/tick.py, the complete/closure decision |
| packages/arguspilot/council.py | COU-2 | the councils runner: its rounds are read by gov/council_gate.py, and the runner itself has no live caller (its model calls need a provider) |
| packages/arguspilot/gov/alarm.py | GOV-1 | gov/tick.py, the alarm on fixture time |
| packages/arguspilot/gov/probes.py | 3.1 | gov/tick.py, the local channels probed |
| packages/arguspilot/gov/stop.py | GOV-4 | gov/tick.py, the stop path |
| packages/arguspilot/gov/worker.py | RUN-2 | gov/dispatch.py, the script worker |

## Parked (the ported step, with no data source in this build)

The six modules of S-IMP ported dispatch checks are parked, by name. Their
removal is the owner decision, so they carry the reason and the owner queue
item 10; the guard table holds exactly these six, and a seventh cannot be
added without changing the test.

| module | plan row | why it is parked |
|---|---|---|
| packages/arguspilot/dispatch_gate.py | RUN-1 | the checks need a bar manifest, a task declaration and a worktree; no source here - owner queue item 10 |
| packages/arguspilot/artifact_acceptance.py | RUN-1 (rule 7) | called by dispatch_gate - owner queue item 10 |
| packages/arguspilot/jira_intake.py | TRK-1 | the intake record needs a live tracker read; no source here - owner queue item 10 |
| packages/arguspilot/receipts/validate_receipt.py | LED-3 | called by dispatch_gate; receipts come from the governor store here - owner queue item 10 |
| packages/arguspilot/selected_set.py | TRK-1 | the derived sprint set needs a tracker search; no source here - owner queue item 10 |
| packages/arguspilot/verify_board.py | TRK-1 | called by selected_set; no source here - owner queue item 10 |


## Named in the skill (the exact command and its moment)

For two of them the plan names a gate that cannot be wired yet: `gate_calibration`
(CTL-6, "Registry rule") and `counts` (PUB-1a, "Publish gate"). Each lacks one
shipped input — the calibration record, the control corpus — and
`docs/controls/pending.json` carries both rows with owner step S11f and the missing
input in words.

`harnesses/kimi-code/skill/model-proctor/SKILL.md`, section "The harness's own
commands (run them, and here is when)": `run_lease.py start`, `falsifier.py
check`, `perf_claim.py check`, `traceability_report.py`, `gate_calibration.py`,
`counts.py`, `retroactive_audit.py`.
