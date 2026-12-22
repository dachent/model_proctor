# S2-MT step plan: the merge train (MRG-3)

Step `S2-MT`, wave 1 of `S2` (plan 4.3 row S2; scope `docs/g0/scopes/S2.md`
"Wave 1, merge train"). Branch `step/S2-MT` cut from `integration/s1`
(`a00b6b1`). The interface lane `S2-IF` runs in parallel and owns
`docs/steps/S2.md`; this lane touches no file that lane owns. The only shared
directory is `docs/baseline/`, and this lane changes only counts.

The train is the bootstrap train for every harness step PR of sprints 1 and 2
(plan 4.3 row S2, R15), and S5 hands the same module to the governor. It is
driven here from the command line only; nothing in this step calls it from a
production path (see PARTIAL at the end).

## What the train is, in the plan's seven rules

Rule numbers are MRG-3's R15 (plan 2, row MRG-3).

| Rule | What this module does |
|---|---|
| 1 Entry | A PR is composed only when the host's run result for its **own head** is `success` and is for that exact head SHA. That run id is the entry ticket; it is read, never re-run. |
| 2 Order | Dependency order from each PR's declared `depends_on`, then ready time, then PR number. A dependency counts as met when it is an ancestor of the integration head (already merged) or earlier in the same batch; otherwise the PR is not composed and the record says which dependency is missing. |
| 3 Compose | The train merges the queued heads onto the current integration head in its own scratch clone, one merge commit per PR. A PR that conflicts is left out at once and spends no CI run; its dependents are left out with it. No lane rebases or re-pushes. |
| 4 Derived | The declaration is `derived.json` at the **base** commit (read from the integration branch, never from a PR). A PR whose diff touches the declaration or a declared file is left out at once. On the composed tree the train runs each declared command, commits the result as the batch's one regeneration commit, and runs the command again: the tree must be clean, or the composition is red. A rule with `"regenerate": false` must already match; a difference is red. |
| 5 Test | The composed head is pushed to one batch branch, one run is started for **exactly that SHA** with the base ref pointing at that SHA (the state the base ref will be in after the merge), the run result is re-read from the host, and only `success` for that SHA lands. |
| 6 Red | A red composition merges nothing as composed. The train bisects over the order (prefix compositions, at most `ceil(log2 n)` probes) to find the first PR at which the composition turns red, ejects it with its log, ejects every PR that declared a dependency on it (directly or through others), and re-composes and re-tests the rest. The batch record names an ejected PR's changed test files, so an assertion lost with its PR is visible to the sprint verdict. |
| 7 No stale head | The merge call carries the composed head and the base head the batch was composed on. A host that refuses a moved base voids the batch and the train composes again; a host that cannot refuse is caught by the read-back (integration head tree must equal the tested tree) and pages. |

Not success, ever: `pending`, `cancelled`, `unknown`, `error`, a missing run,
and a run for another SHA. An entry run in one of those states does not enter
the batch (the row says which state), a missing or unreadable entry run, head
or `derived.json` refuses the run, and a batch run in one of those states
refuses to land. None of them is read as green, red or empty.

A hand resolution (the only way a conflicted composition continues) carries
the paths it keeps whole (`"batch"` or `"pr"`) and a reason per dropped change.
The train compares the resolved merge with both parents: every path where a
parent's version did not survive verbatim is a dropped change, and one without
a reason stops the batch. Nothing else in the train resolves a conflict.

## Injected interfaces (to be reconciled with S2-IF's `CodeHost`)

```
CodeHost.read_head(ref) -> sha                 # or HostUnreadable
CodeHost.read_run(run_id) -> RunState          # run_id, sha, status, log; or HostUnreadable
CodeHost.tree_of(rev) -> tree sha
CodeHost.push_ref(ref, sha, message) -> None   # the composed head; a remote write
CodeHost.open_pr(head_ref, base_ref, title, body) -> number
CodeHost.open_pr_state(number) -> PrState      # number, ref, head_sha, base_ref, state
CodeHost.merge(number, *, expected_head, expected_base, message) -> sha | BaseMoved

Runner.run(sha, *, base_ref, base_sha, label) -> RunState
```

Mapping to the interface S2-IF is freezing (TRK-2: "PR state, pipeline run per
commit, merge state", plus push/open-PR, which the train needs as the merge
holder):

| This module | S2-IF `CodeHost` | Note |
|---|---|---|
| `read_head(ref)` | branch/ref read | the head the train composes; unreadable refuses |
| `open_pr_state(n)` | `pr_state(n)` | head, base, state |
| `read_run(run_id)` | `run_for(sha)` / pipeline run read | this module keys on the run id and checks `sha == composed` itself; either key works if the state carries the SHA and a status vocabulary this module allow-lists to `success` |
| `push_ref`, `open_pr`, `merge` | not in TRK-2's four clauses | the train holds the merge right (plan 3.2 R14 table, bootstrap: the agent bot through the train) |
| `Runner.run` | not in `CodeHost` | a separate injected callable so a local stub can be given to the module without a code host; the governor (S5) passes its own |

The lead reconciles the two. Three defaults this module fixes, stated so they
are not invented twice: the derived declaration path (`derived.json`, a
root-level file, itself a T3 path), the run status vocabulary (`success` is the
only green value; every other value is not green), and the remote-write key
(4.3a default 7: `bvh:merge-<base>-<batch>-<composed sha>` in the batch PR body
and the merge message).

## New file paths

| Path | What |
|---|---|
| `core/merge_train.py` | `QueueEntry`, `Resolution`, `DerivedRule`, `RunState`, `PrState`; `CodeHost` and `Runner` protocols; `read_derived` (fail closed); `MergeTrain` (entry, order, compose, derived, test, bisect/eject, stale head, read-back); `BatchRecord`; `LocalGitHost`/`LocalRunHost` (a bare repository on this machine — the test path, and the CLI's only host until S5); the CLI (`--land` required to push, open or merge) |
| `core/tests/test_merge_train.py` | every acceptance item below; each test builds its own bare remote and stub CI command in the framework's temp dirs |

Changed: `docs/baseline/baseline.json` and `docs/baseline/TEST_BASELINE.md`
(tests added; counts rise). Nothing else. `.github/workflows/*` is not touched;
`core/tests` is already in `ci.yml`'s suite list, so the new file is picked up.

## Acceptance item -> test

Plan 2 row MRG-3 (R15) and the 5.1 rows that name MRG-3; the S2 cell of 4.3
carries the same list for this step.

| Acceptance item | Test |
|---|---|
| Treadmill replay: four green PRs on one integration head, each changing inputs of a declared derived file, land in one batch on one composed run, no lane re-push, no own-head run repeated, derived file equals its regeneration | `test_treadmill_replay`, `test_derived_file_equals_its_regeneration` |
| Control arm: the same four under the source project's rule leave three PRs stale after the first merge, and the run to the end is counted | `test_control_arm_leaves_three_stale_and_costs_runs` |
| R17: forced into two batches — one green queued PR held across the first landing, one arrives while the first batch composes; both arms run to the end; per PR own-head run ids, lane pushes and landed tree asserted; train arm: no re-push, no repeated own-head run for the held PR, two composed runs | `test_two_batches_held_pr_and_arrival`, `test_control_arm_two_batches_counted` |
| Union without CI: a union of two green PRs whose composed tree has had no run is not merged | `test_union_without_a_run_is_not_merged` |
| Union's red twin: each green alone, red together, merges nothing as composed | `test_union_red_twin_merges_nothing` |
| Eject: of four PRs the third fails only in composition — ejected with the log, the other three merge after one re-composed green run, at most 1+2+1 runs | `test_third_pr_ejected_and_the_rest_land` |
| A PR that conflicts is left out at once and spends no run | `test_a_conflicting_pr_is_left_out_without_a_run` |
| A PR that declared a dependency on the ejected one is ejected with it | `test_dependent_of_the_ejected_pr_is_ejected` |
| R17: PR A adds an assertion, PR B later breaks it — B is ejected, A lands; order reversed — A is ejected and the record names its test change | `test_assertion_pr_lands_when_the_breaker_is_ejected`, `test_assertion_pr_ejected_names_its_test_change` |
| Derived: a step PR that edits a declared derived file is red | `test_a_pr_editing_a_declared_derived_file_is_left_out` |
| Derived: a composed head whose derived file differs from its regeneration is red | `test_a_stale_derived_file_is_red` |
| Derived: the declaration is read from the base and is a T3 path (a PR editing `derived.json` is left out) | `test_a_pr_editing_the_declaration_is_left_out` |
| Derived: an absent declaration is the only empty case | `test_the_absent_declaration_is_no_rule` |
| Derived rule unreadable: corrupt, wrong shape or an invalid command refuses to land | `test_a_corrupt_derived_rule_refuses` (8 subTests) |
| Stale head: a batch whose integration head moved after composition is void and not merged (move injected at the merge call) | `test_moved_head_is_void_and_recomposed` |
| Stale head where the host cannot refuse: the read-back pages and nothing is reported landed | `test_readback_pages_when_the_host_cannot_refuse` |
| R23 5.1: a change lost from either parent in a hand-resolved conflict is named; an unlisted one stops the batch; a listed one lands and is recorded | `test_dropped_change_is_named_and_stops_the_batch`, `test_a_declared_drop_lands_and_is_recorded` |
| R24 5.1: a test that reads the base ref through a helper is green in its own PR and fails in the run whose base is the frozen head | `test_base_ref_test_green_in_its_pr_fails_on_the_frozen_base` |
| A train that cannot read a head refuses to land | `test_an_unreadable_head_refuses` |
| Missing, pending, cancelled, unknown and error are never success | `test_no_other_run_state_is_green` (subTests), `test_an_unreadable_run_refuses` |
| The run must be for the exact composed SHA | `test_a_run_for_another_sha_is_refused` |
| The batch record names every PR, its head SHA, the composed tree and the run that tested it | `test_the_batch_record_names_prs_tree_and_run` |
| Order: dependency order, then ready time; an unmet dependency is not composed | `test_order_follows_dependencies_then_ready_time`, `test_an_unmet_dependency_is_not_composed` |
| Composition is the train's, not the lane's: a lane-pushed head whose entry run is for another SHA is not composed | `test_a_lane_repush_invalidates_its_entry_run` |
| Dry run is the default and makes no remote write; landing needs the flag and the remote-write holder | `test_dry_run_writes_nothing_remote`, `test_landing_needs_the_flag`, `test_a_second_holder_is_refused` |
| The script itself runs: a dry run by default, a local landing with `--land` | `test_the_cli_dry_run_is_the_default`, `test_the_cli_lands_on_a_local_remote` |

## Method

Tests first: each row is written and run red against the unmodified tree before
the module lands. Every test uses a bare repository and a stub CI command under
`tempfile.mkdtemp()`; `git init` happens only inside those temp dirs. The train
never contacts GitHub, never pushes to `integration/*` and never merges in this
step. No test, gate, baseline or CI check is weakened; baseline counts rise.

## PARTIAL, stated rather than claimed as wired

- No production path calls `MergeTrain` in this step: the GitHub implementation
  of `CodeHost` and the governor's call are S5, and the plan (3.2 R15) says the
  train is the lead's script, run by hand, in sprints 1 and 2.
- The derived-file check inside required CI (rule 4's second half: "CI runs the
  same command again and fails unless the tree stays clean") is the train's
  re-run here; a CI job that enforces it on any PR is not part of this step.
- The train takes the remote-write holder through an injected lease
  (`acquire`/`release`) and refuses to land without one; the lease itself is
  STO-2's wave-2 module.
- The read-back page is a recorded page, not a tracker comment: the page
  channel (4.3a default 2) is S7a's.
