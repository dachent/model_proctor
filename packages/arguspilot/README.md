# packages/arguspilot: port record

Code ported from **`dachent/argus-pilot`, main
`591a5e2873262a1f1e14dc4b31e4882d6aea9321`** (merge of pull request 8; pull
requests 2 to 8 merged) under the S-IMP step. Each ported module carries that
repository, SHA and its source path in its module docstring; a test reads them.

## Ported modules

| Target | Source path | What it is |
|---|---|---|
| `jira_plan.py` | `src/jira_plan.py` | plan detection, publish/readback, owner ruling and chain-tip verification, delivery-receipt verification |
| `jira_intake.py` | `src/jira_intake.py` | full-ticket intake record and change detection |
| `selected_set.py` | `src/selected_set.py` | the derived sprint set the intake check reads |
| `verify_board.py` | `src/verify_board.py` | thin snapshot check used by `selected_set` |
| `receipts/validate_receipt.py` | `src/receipts/validate_receipt.py` | the delivery-receipt checks |
| `dispatch_gate.py` | `src/dispatch_gate.py` | the bar-facing checks (see the module header for what is kept and dropped) |
| `artifact_acceptance.py` | `src/artifact_acceptance.py` | artifact declarations and differential acceptance |
| `outbound_shape.py` | `src/outbound_shape.py` | credential and patient-shape checks (lifted out of the council module by the source's pull request 3) |
| `selftest_gate.py` | `src/selftest_gate.py` | the process-local selftest token |
| `stubs/phi_scan.py` | `src/stubs/phi_scan.py` | the stand-in outbound scanner, not a production scanner |
| `ticket_771.json`, `ticket_773.json` | `src/ticket_771.json`, `src/ticket_773.json` | synthetic tracker fixtures the plan selftest reads |
| `selected_set.json` | `src/selected_set.json` | synthetic sprint-set fixture |
| `stack.json` | `src/stack.json` | synthetic stack-cluster fixture the receipt check reads |

## Not ported

`convene_council.py`, `council/`, `council_classify.py`, `council_packet.py`,
`disproof_verify.py` (cut by the plan, COU-4); `arguspilot_lite.py` (the ledger
becomes `control.db` in S2); `native_bridge.py` (native agents deferred);
`pods/`, `tasks/` (source-project files, dropped); `rebaseline_core.py`,
`scripts/` (source bookkeeping); and the four rename-record files
(`tools/apply_rename.py`, `docs/oracle/rename_map.json`,
`docs/oracle/lift-manifest.json`, `docs/oracle/lift-decisions.json`), which were
never copied and from which no string was taken.

## Adaptations

- The placeholder path words the source's own rename pull requests introduced
  were rewritten to clearly synthetic ones (`example-org`, `example-documents`,
  `example-repo`, `example-user`); the modules and their selftests were then
  rerun.
- `jira_plan`'s selftest-only `council_packet` import is replaced by
  `outbound_shape`, the module the source's pull request 3 moved the same shape
  checks into.
- `dispatch_gate` is a check-level port: the header names every kept check and
  every dropped one with its input. `check_task` and `check_worktree` take
  dicts instead of reading `tasks/` and `pods/`; `check_intake` and
  `check_receipt` gained an injectable reader and validator so their clean twins
  run offline; the selftest is new and covers the kept checks.
- `artifact_acceptance`'s selftest delegated to `acceptance_gates_selftest`, a
  governor module outside the port list; this copy carries its own
  declaration-level selftest.

## Running it

```
python packages/arguspilot/jira_plan.py selftest
python packages/arguspilot/jira_intake.py --selftest
python packages/arguspilot/selected_set.py --selftest
python packages/arguspilot/receipts/validate_receipt.py --selftest
python packages/arguspilot/dispatch_gate.py selftest
python -m unittest discover -s packages/arguspilot/tests
```

`tests/` runs each module's shipped CLI in a subprocess with `TMP` redirected to
a scratch directory, then adds focused refusals through the module functions.
