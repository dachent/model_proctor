# S-IMP step plan: port from argus-pilot

Step: S-IMP (tier T3, sprint 1, branch `step/S-IMP` cut from `origin/integration/s1`).
Source: `dachent/argus-pilot`, main `591a5e2873262a1f1e14dc4b31e4882d6aea9321`
(OAuth: merge of pull request 8; pull requests 2 to 8 merged). Read-only clone at
`C:\Dev\scratch\bvharness\lanes\s1\S-IMP\argus-pilot`; nothing is pushed there.

This file is written before any ported code, as the scope requires. It fixes the
lane split, the new paths and the test that proves each acceptance item.

## Accepted scope, in one line

Port the tracker modules (`jira_intake`, `jira_plan`), the receipt checks
(`receipts/validate_receipt.py`) and the dispatch checks (`dispatch_gate.py`) with
their tests; cut the council and disproof modules and drop the source-project
files; merge the source repository's agent rules into the root `AGENTS.md` with no
status that joins merge and done; show 0 gitleaks hits, a green scope gate and
baseline, no reachable council import, and a repo at or under 20 MB.

## Lane split (one wave, 3 lanes)

The plan gives this step one wave of three lanes. The packages below are the
lanes; the lead owns every lane's output and checks it.

| Lane | Work package | Files (new unless noted) |
|---|---|---|
| L1 tracker | `jira_plan`, `jira_intake`, and the helpers they need (`selected_set`, `verify_board`, `outbound_shape`, `selftest_gate`, `stubs/phi_scan.py`), plus the offline fixtures the modules' own selftests read | `packages/arguspilot/jira_plan.py`, `packages/arguspilot/jira_intake.py`, `packages/arguspilot/selected_set.py`, `packages/arguspilot/verify_board.py`, `packages/arguspilot/outbound_shape.py`, `packages/arguspilot/selftest_gate.py`, `packages/arguspilot/stubs/phi_scan.py`, `packages/arguspilot/ticket_771.json`, `packages/arguspilot/ticket_773.json`, `packages/arguspilot/selected_set.json`, `packages/arguspilot/stack.json` |
| L2 receipt | `receipts/validate_receipt.py` (the receipt checks: terminal result, tree binding, observed SHAs, pipeline target, out-dir confinement) | `packages/arguspilot/receipts/validate_receipt.py` |
| L3 dispatch | `dispatch_gate.py` (the bar-facing checks: acceptance pin, task declaration, worktree path safety, branch collisions, published plan and read-back, tracker intake, delivery receipt) and `artifact_acceptance.py`, which the task-declaration check calls | `packages/arguspilot/dispatch_gate.py`, `packages/arguspilot/artifact_acceptance.py` |
| Lead | The council cut and the import scan, the `AGENTS.md` merge, the ported-module header/scan test suite, the CI and baseline entries, the scan and staging (`gitleaks dir`, scope gate, reviewer read) | `packages/arguspilot/README.md`, `packages/arguspilot/tests/*`, `AGENTS.md` (existing), `.github/workflows/ci.yml` (existing), `docs/baseline/baseline.json` (existing), `docs/steps/S-IMP.md` (this file) |

## Port shape, and what is deliberately not taken

The four target modules are copied and adapted, never rewritten from memory. Every
ported module carries the source repository, the source SHA above, its source path
and the adaptations in its header; `packages/arguspilot/tests/test_port_sources.py`
reads those headers and fails when one is missing.

Taken, with the target's own `selftest_gate` token gate intact:
`jira_plan` (plan detection, publish/readback, owner ruling and chain-tip
verification, delivery-receipt verification), `jira_intake` (full-ticket record and
change detection), `selected_set`/`verify_board` (the derived sprint set the live
intake check reads), `receipts/validate_receipt.py` (the receipt validator and its
live broker path), `outbound_shape` (the credential and patient-shape checks that
the source's pull request 3 moved out of the council module), `selftest_gate`, the
`stubs/phi_scan.py` stand-in scanner, `artifact_acceptance` (rule 7).

### Reviewed rewrites of source strings

The source's own rename pull requests left placeholder path words, and its fixtures
carry synthetic credential-shaped literals. Before any push, a line-by-line read of
every ported file plus `gitleaks dir` produced these rewrites, each recorded here:

- Placeholder path words rewritten to clearly synthetic ones: `example-org`,
  `example-documents`, `example-repo`, `example-user`. The modules and their
  selftests were rerun after the rewrite.
- A real display name in a `jira_plan` docstring example is replaced by
  `owner-display-name`.
- The source organisation's short name in test fixture keys and path names
  (`FINOPS-*`, a `wkf758_*` escape path, an `intake_bad` name) is replaced by
  `EXAMPLE-*` and neutral path names. The refusals they exercise are unchanged
  (a non-`PROJ` key is still invalid; a ticket-shaped component is still invalid).
- Eleven synthetic credential-shaped fixture values in `jira_plan`'s selftest
  tripped `gitleaks`' generic-api-key rule. They were rewritten to low-entropy
  values of the same shape class, so the default scanner reports 0 hits and no
  allowlist or scan configuration is added. The shape assertions are unchanged and
  the selftest still passes.


Not taken, each because the plan names it as cut or because its inputs are dropped:

| Not taken | Why |
|---|---|
| `convene_council.py`, `council/`, `council_classify.py`, `council_packet.py`, `disproof_verify.py` | Cut by the plan (3.3, 3.5, COU-4). The shape checks they held were already lifted into `outbound_shape` by the source's pull request 3; that module is taken. `jira_plan`'s selftest-only `council_packet` import is replaced by `outbound_shape`. |
| `arguspilot_lite.py` (the ledger) | Not ported: the ledger becomes `control.db` in S2. `dispatch_gate.check_ledger`, `check_concurrency`, `_open_ledger` and their imports go with it. |
| `native_bridge.py` | Not ported (native agents deferred, 3.8). `dispatch_gate.check_native_review` goes with it. |
| `pods/`, `tasks/` | Dropped as source-project files. `check_pod` (now a caller-supplied manifest, `check_worktree`), `check_task` (now a caller-supplied dict, `check_task`), `check_serial`, `check_production`, `load_stack`/`cluster_for`/`parent_landed` and the pod-venv and collision plumbing go with them. |
| `selected_set` | Taken, not dropped: it is a tracker module (the derived sprint set) that `jira_intake`'s live check needs, and without it that check can never pass (an inert control). `verify_board` comes with it as its thin CLI. |
| `rebaseline_core`, `check_rebaseline_admission` | Source-project rebaseline admission; not named in the port list. `_git_clean` becomes a plain `git` call. |
| `_runner_command`, `check_seat`, `check_council`, `check_native_review` | The runner command names the source project's runner CLI; the seat receipt is the source's derived dispatch seat (model routing is GOV-5/S7a here); the council and native checks are the cut path. |
| `tools/apply_rename.py`, `docs/oracle/rename_map.json`, `docs/oracle/lift-manifest.json`, `docs/oracle/lift-decisions.json` | The four rename-record files: never copied, and no string is taken from them. |
| `docs/oracle/*` (all), `tools/*`, the ledger section tests | Source bookkeeping, not a module. |

`dispatch_gate` keeps the checks a merge bar can use and drops the dispatch-loop
machinery whose data sources are gone: `check_artifact_binding`, `check_task`
(declaration via `artifact_acceptance`), `check_worktree` (path safety on a
caller-supplied manifest), `check_collisions`, `check_plan`, `check_intake`,
`check_receipt`, and a `gate()` that composes them. Its stage vocabulary and its
fail-closed `reason()`/`load()` helpers are unchanged. S5 wires the kept checks
into the bar evaluator; this step only lands and proves them.

## Acceptance item to test

| # | Acceptance item (step row 4.3, trace row 5 row number, or scope) | Test | Entry point |
|---|---|---|---|
| 1 | Each ported module records its `argus-pilot` source SHA (step row, R11) | `test_port_sources.py::test_every_ported_module_records_the_source_sha`, `::test_the_readme_records_the_source_sha` | reads the ported files |
| 2 | Ported tests pass through the target entry point (step row, R11) | `test_tracker_checks.py`, `test_receipt_checks.py`, `test_dispatch_checks.py`: each module's own selftest run as its CLI in a subprocess with temp variables redirected, plus focused refusals through the shipped functions and CLI | `python packages/arguspilot/<module>.py selftest`, `unittest discover -s packages/arguspilot/tests` |
| 3 | No council import reachable; council and disproof modules cut (step row; 5.1 COU-4) | `test_no_council_import.py::test_no_module_imports_a_cut_module`, `::test_no_entry_point_reaches_a_cut_module`, `::test_the_walker_does_see_council_when_it_is_there` (walker self-check) | AST scan of the merged tree and reachability from the shipped entry points |
| 4 | Source-project files dropped (`pods/`, `tasks/`, ledger, native bridge) (scope) | `test_port_sources.py::test_no_cut_module_is_present`, `::test_no_source_project_file_is_present`, `::test_the_rename_record_files_are_not_in_the_repository` | reads the tree |
| 5 | Root `AGENTS.md` carries no status that joins merge and done (step row, trace row 5 row 2, scope) | `test_agents_md.py::test_no_status_joins_merge_and_done`, `::test_merge_wording_is_merged_pending_acceptance`, `::test_there_is_no_second_agent_instruction_file` | reads `AGENTS.md` |
| 6 | The ported dispatch checks serve the bar (trace row 5 row 7) | `test_dispatch_checks.py::test_a_live_stage_without_live_refuses`, `::test_an_unpublished_plan_refuses_the_gate`, `::test_a_changed_acceptance_contract_refuses`, `::test_a_task_without_a_seal_refuses`, `::test_a_missing_receipt_refuses`, `::test_cli_check_refuses_and_exits_nonzero`; the module selftest covers the clean twin of each | `dispatch_gate.gate` / `check_*` |
| 7 | Scan in a local clone before the first push: `gitleaks dir` and scope gate (step row, STO-4) | recorded in this file and in the lane report, not a test: `gitleaks dir` output and exit code, `bash scripts/scope_gate.sh` output and exit code | CLI |
| 8 | Repo at or under 20 MB (step row) | recorded in the lane report: working-tree size | CLI |
| 9 | Scope gate and baseline green on the merged tree (step row) | CI `suites` and pinned check; locally the nine suites on Python 3.10, plus `python scripts/check_baseline.py` against the new suite entry | repo scripts |

Trace rows 5/5.1 that name this step: 5 row 2 (CLO-1 wording in `AGENTS.md`) and
5 row 7 (dispatch checks). 5.1 has no row naming S-IMP; its nearest rows are COU-4
(the import scan) and CTL-8 (one agent-instruction file), both covered by items 3
and 5.

## Tests first

The suite was written before the ported files were moved in. Run in a copy of the
tree that holds the tests and `AGENTS.md` but no ported module (Python 3.10):

```
python -m unittest discover -s packages/arguspilot/tests
Ran 14 tests ... FAILED (failures=1, errors=4)
  test_port_sources.PortRecord.test_every_ported_module_records_the_source_sha
    AssertionError: False is not true : jira_plan.py
  ModuleNotFoundError: No module named 'jira_intake' (and the other module imports)
```

`test_agents_md.AgentsRules.test_merge_wording_is_merged_pending_acceptance` failed
on the unmodified root `AGENTS.md` (`'MERGED, pending acceptance' not found`) and
passed after the rules were merged.

## Order of work

1. This plan, then the tests above (they fail: the package does not exist yet).
2. L1, L2, L3 files, then the lead's suite and `AGENTS.md`.
3. Local: the new suite, the eight CI suites, `scripts/check_baseline.py`, the
   scope gate, `gitleaks dir`, the reviewer read.
4. One step PR into `integration/s1`. Nothing is merged by this lane.
