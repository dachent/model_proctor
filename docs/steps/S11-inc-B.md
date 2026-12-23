# S11-inc-B: the sprint A/B compare, its rules and the run report

The tool is `core/sprint_ab.py` (collect, compare, the R5 table, the planted check,
the `store` command), `core/ab_git.py` (the git half and `declare`) and
`core/ab_store.py` (storage through the ledger). The design and the six rules are
in the lane's `S11-inc-B-design.md`; this page is the format S10 must produce and
the refusal codes the tool can raise.

## The run report, one per arm and attempt

Whoever runs an arm writes one JSON file per attempt. Every field is required: a
file missing any of them is refused by name, never defaulted.

```json
{"run_id": "51234567890", "attempt": 1, "sha": "<40 hex>",
 "tree_sha": "<40 hex>", "manifest_sha256": "<64 hex>", "status": "complete",
 "tests": {"core/tests/test_paths.py::PathResolveTest.test_out_of_root_write_is_refused": "pass"},
 "outputs": "evals/replay/out/"}
```

- `run_id` is the host's workflow run id, and `attempt` its `run_attempt`.
- `sha` and `tree_sha` are the commit and tree the arm actually ran on; `collect`
  compares the tree with git and refuses (`run_elsewhere`) when they differ, and
  compares `manifest_sha256` with the manifest at that revision
  (`run_manifest_differs`).
- `status` is `complete`, `incomplete` or `failed`; a candidate that is not
  `complete` gives no verdict (`candidate_not_complete`).
- `tests` holds every test id the suite ran, with `pass`, `fail`, `skipped` or
  `error`. A test file under a tests folder with no result is refused.
- `outputs` is the folder holding the manifest's output paths, which are relative
  to it (`replay/r1.json`). The folder is re-hashed on every compare and a record
  whose hashes disagree is refused.

S10 produces four of these per sprint — reference, its repeat, the candidate, and
one per replay fixture — and the manifest at `docs/ab/manifest.json` names the
suites, the two counted workflows and the four output paths.

## Codes and reasons

`AbRefused` codes, each answered with exit 2 and then JSON `{"refused": code}`:
`ab_run_differs`, `alias_run_missing`, `attempt_data_missing`, `baseline_invalid`,
`baseline_missing`, `declaration_invalid`, `derived_invalid`, `empty_range`,
`git_failed`, `host_invalid`, `json_invalid`, `manifest_invalid`,
`manifest_missing`, `run_differs`, `run_elsewhere`, `run_incomplete`,
`run_invalid`, `run_manifest_differs`, `spec_invalid`, `sprint_missing`,
`test_file_missing`, `verdict_differs`, `verdict_invalid`, `waiver_invalid`.

Verdict reasons, carried in the result and in the brief: `attempts_exhausted`,
`b_failed`, `candidate_not_complete`, `candidate_not_first`,
`declared_change_missing`, `declared_changes_present`, `invalid_waiver`,
`no_output_change_or_none_declared`, `noise_floor`, `planted_not_tried`,
`record_disagrees`, `repeat_elsewhere`, `run_incomplete`, `runner_lost`,
`same_tree_flip`, `undeclared_change`.

`core/tests/test_ab_codes.py` compares both lists with the source in both
directions, so a new code cannot be added without being documented here and a
stale one cannot linger.
