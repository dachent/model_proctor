# S11-inc step plan: the three S11 tools and the sprint A/B compare

Step `S11-inc` of the harness v3 build (plan 4.3 row S11-inc; there is no G0 scope
file for it, the 4.3 row is the scope). Dependencies: S-FX and S2-IF, both on
`integration/s1`. This document is the step plan written before the code, as
4.3 R23 requires; the four work packages below are the four lanes of the plan's
shape, run here as one lane (bootstrap regime, 4.5) and split by files so a
second lane could take any of them without touching another's.

## Work packages, files, and the test that proves each item

Every item of the 4.3 S11-inc row and of every row of 5 and 5.1 that names the
step is in the ownership table at the end, once. Tests live in `core/tests/`
and run in the `core/tests` suite of `.github/workflows/ci.yml`.

| WP | Work | New files | Acceptance items |
|---|---|---|---|
| `WP1` | incremental replay-suite runner | `core/replay_suite.py`<br>`core/tests/test_replay_suite.py` | `s11-runner-loads-r-fixtures`, `s11-runner-stub-vs-working`, `s11-runner-empty-selection`, `s11-runner-unreadable-input` |
| `WP2` | traceability report (5 and 5.1), the per-id #121 table, the LED-6 coverage check | `core/traceability_report.py`<br>`core/owner_coverage.py`<br>`docs/traceability/at-registry.json`<br>`docs/traceability/issue121-dispositions.json`<br>`core/tests/test_traceability_report.py`<br>`core/tests/test_owner_coverage.py` | `s11-trace-lessons-and-5.1`, `s11-trace-missing-at-reported`, `s11-trace-per-id-121`, `s11-led6-count-and-coverage`, `s11-led6-om1-incomplete` |
| `WP3` | retroactive-audit script | `core/retroactive_audit.py`<br>`core/tests/test_retroactive_audit.py` | `s11-audit-bootstrap-records` |
| `WP4` | sprint A/B compare (AB-1) | `core/sprint_ab.py`<br>`core/tests/test_sprint_ab.py` | `s11-ab-*` (see below) |

## WP1 — the incremental replay-suite runner

`core/replay_suite.py` loads both corpora the repo has through the entry point
`harnesses/kimi-code/replay/replay_driver.py` (case files under
`replay/corpus/` and `replay/behaviour/`) and the four extract-style fixtures
the plan names (`R1`, `R3`, `R4`, `R12` in `evidence/replay/`, outside this
public tree: read-only input, path given on the command line). It selects cases
incrementally from the changed paths of a push, writes a manifest of every case
with its file hash, and never reports a pass for a run that selected nothing, an
empty corpus, or a case it could not read.

| Acceptance item (4.3 row) | Test |
|---|---|
| runner loads the R1/R3/R4/R12 fixtures | `test_replay_suite.Loading.test_the_four_evidence_fixtures_load_in_their_own_format` |
| tells a stub detector that works from one that does not | `test_replay_suite.Detectors.test_the_reference_detector_passes_the_behaviour_corpus`, `::test_a_stub_detector_fails_the_same_cases` |
| (guard) an incremental selection of zero cases is not a pass | `test_replay_suite.Selection.test_an_empty_selection_is_reported_not_passed` |
| (guard) a changed detector re-runs every case it judges | `test_replay_suite.Selection.test_a_changed_detector_selects_all_its_cases` |
| (guard) unreadable, empty and missing inputs fail and are named | `test_replay_suite.Inputs.test_*` (4 cases) |
| (R24) a fixture with no recorded expectation is NOT_MEASURED, naming the step that owns the rule | `test_replay_suite.Loading.test_a_fixture_without_an_expectation_names_its_owner_step` |

## WP2 — traceability report, per-id #121 table, LED-6 coverage

`core/traceability_report.py` reads the plan (4.3/5/5.1) and
`evidence/00-issue121-contract.md` from paths given on the command line and
joins them to two data files in this repo: `docs/traceability/at-registry.json`
(every requirement id named by 5 or 5.1, its owner step, and the test that
proves it, or the reason it is pending) and
`docs/traceability/issue121-dispositions.json` (every `R0nn` and `ACnn`, each
with an AT id, a 3.8 deferral, a D-11 drop or the 2026-12-04 supersession).
A lesson or 5.1 row with no AT, an id with no disposition, a disposition for an
id the contract does not have, and a test the registry names but the repo does
not hold are all reported and fail the report; none is skipped.

`core/owner_coverage.py` is the LED-6 coverage check: it counts owner messages
from the host log itself (role and origin, not the capture parser), matches them
against a coverage record of what the evidence pass read, and reports every
uncovered message, every undumped window, and every message listed as unread
with its reason. It is run read-only against the raw OM1 host logs from this
lane (their text never enters this repo); the count and the window are in the
lane report.

| Acceptance item | Test |
|---|---|
| lists every in-scope S3 lesson and 5.1 row with its AT id | `test_traceability_report.Lessons.test_every_in_scope_lesson_carries_its_at_id`, `::FiveOne.test_every_row_is_listed_with_its_at` |
| a missing AT is reported, not skipped | `test_traceability_report.Lessons.test_a_lesson_absent_from_section_5_is_reported`, `::Registry.test_an_at_with_no_registry_entry_fails_the_report`, `::Registry.test_a_registry_test_the_repo_does_not_hold_is_reported` |
| per-id #121 table, each id with an AT, deferral or drop | `test_traceability_report.Issue121.test_every_id_of_the_contract_has_exactly_one_disposition`, `::test_an_id_with_no_disposition_is_reported_and_fails`, `::test_a_disposition_for_an_unknown_id_is_refused`, `::test_a_duplicate_disposition_is_refused` |
| LED-6: count reconciled against the host log | `test_owner_coverage.Count.test_the_count_is_the_logs_own_role_count`, `::test_a_governor_prompt_is_not_owner_input`, `::test_a_copied_prompt_id_with_other_text_is_unattributed` |
| LED-6: uncovered messages and undumped windows reported | `test_owner_coverage.Coverage.test_every_uncovered_message_is_listed`, `::test_an_undumped_window_is_reported`, `::test_an_unread_message_with_a_reason_is_listed_not_uncovered` |
| LED-6: an unreadable or empty log refuses | `test_owner_coverage.Inputs.test_*` (6 cases) |
| R8: on the raw OM1 log the pass is incomplete, 44 uncovered and the window | the recorded run of `core/owner_coverage.py` on the OM1 logs (lane report); the reading is held by `::test_the_om1_shape_reproduces` on a synthetic log of the same shape |

## WP3 — the retroactive-audit script

`core/retroactive_audit.py` takes a records file (the bootstrap claims: merges,
runs, sessions, counts) and re-reads each claim's source. A claim is CONFIRMED,
MISMATCH, MISSING_SOURCE or UNREADABLE; the counts are found, read, checked. A
missing or unreadable records file, an empty record set, an unreadable source and
a reparse point on the way to a source all fail; nothing reads as clean.

| Acceptance item | Test |
|---|---|
| re-checks bootstrap records against their sources (4.5; runs after GC) | `test_retroactive_audit.Records.test_every_claim_is_re_read_from_its_source`, `::test_a_contradicted_claim_is_a_mismatch`, `::test_an_unreadable_source_is_not_clean`, `::test_a_missing_source_is_named`, `::test_a_junction_is_not_followed`; `Inputs.test_a_missing_records_file_refuses`, `::test_an_empty_records_file_refuses`, `::test_a_record_set_of_zero_claims_refuses` |

## WP4 — the sprint A/B compare (AB-1)

`core/sprint_ab.py` takes a sprint record (the reference run A on the tree the
sprint started from, the repeated A, every B attempt, the ordered step PRs with
their declared changes, the frozen head's commits with their attribution, the
batch record, the pinned check's summary, the host's run list) and computes one
verdict against the rules of the 4.3 row. The record is written through the
frozen tables `ab_runs`, `ab_verdicts`, `ab_items` and `waivers` (opened with
`state_schema.open_control`); the ledger event goes through the frozen
`Ledger.append` call, tested against the bench in `core/tests/sqlite_doubles.py`,
because P02's implementation lands in parallel. S6/S10 wire it; until then the
CLI is the caller.

| Rule of the 4.3 row / 5 / 5.1 | Test |
|---|---|
| an undeclared dropped or renamed test gives FAIL | `test_sprint_ab.Verdicts.test_an_undeclared_dropped_test_fails` |
| a changed test file of A with no declaration gives FAIL; with one it is named | `::test_an_undeclared_changed_test_file_fails`, `::test_a_declared_change_is_listed_by_name` |
| a declared change absent from B gives FAIL | `::test_a_declared_change_absent_from_b_fails` |
| a test that differs between A and its repeat is NOT_MEASURED, not dropped | `::test_a_noisy_test_is_not_measured_not_dropped` |
| an A whose tree is not main's tree at admission gives no verdict | `::test_a_stale_a_gives_no_verdict` |
| a green B after a failed B on the same head is a same-tree flip | `::test_a_green_b_after_a_failed_b_on_one_head_is_a_flip` |
| a commit in the frozen head that belongs to no step PR gives no verdict | `::test_a_commit_without_a_step_pr_gives_no_verdict` |
| R15: a batch merge and a regeneration commit count only through the batch record | `::test_batch_and_regeneration_commits_are_attributed_by_the_record` |
| a planted difference missed in one path is NOT_MEASURED | `::test_a_planted_difference_missed_in_one_path_is_not_measured` |
| no declared output change and B equal to A is NO OUTPUT CHANGE | `::test_no_declared_change_and_b_equal_to_a_is_no_output_change` |
| a lost runner is INCOMPLETE and repeated; a failed test is not | `::test_a_lost_runner_is_incomplete_and_repeated` |
| shared state changed by A is restored before B; a failed restore stops B | `::test_a_failed_restore_stops_b` |
| a project whose last runs never ended well is named before the sprint | `::test_last_runs_that_never_ended_well_are_named` |
| R17: the pinned check summary and the host run list stand beside the verdict; a disagreement is a FAIL | `::test_the_pinned_check_and_the_host_runs_sit_beside_the_verdict`, `::test_a_disagreement_between_them_is_a_fail` |
| A/B without a manifest is not reportable | `::test_a_run_without_a_manifest_is_not_reportable` |
| the repeated A (the noise floor) is in the record | `::test_a_record_without_the_repeated_a_gives_no_verdict` |
| R14: the record names the tree, the frozen head, the ordered PRs, the run and every attempt | `::test_the_record_names_the_tree_the_head_the_prs_and_every_attempt` |
| the verdict is written to the frozen tables and the ledger | `::test_the_verdict_is_recorded_in_the_frozen_tables_and_the_ledger` |
| a recorded verdict is not rewritten by this store | `::test_a_recorded_verdict_is_not_rewritten_by_this_store`; the schema-level delete gap is in "Needs lead or owner" |

## Method

Tests first for every row: each test was run against unmodified code (red) before
the module landed. Databases live in temporary directories; nothing is written
under `C:\Dev\gov`, `state\` or any governor root, and no test reads this
machine's loop or gate state. The two external inputs the scripts read in their
own right — the plan, the #121 contract, the OM1 host logs, the R1/R3/R4/R12
fixtures — are arguments, never copies: the public tree holds the data files that
are genuine work products (the AT registry and the dispositions), not the sources.

## Recorded runs of the three scripts (this lane, 2026-12-22)

The scripts are the deliverable; these are the runs whose output is in the lane
report, not in this tree.

* `core/replay_suite.py` over the four extract fixtures of `evidence/replay/`
  (read-only, outside this repo): loaded R1 (29 rows), R3 (41), R4 (70), R12 (38);
  verdict INCOMPLETE with each fixture NOT_MEASURED and its owner step named
  (R1 -> S2, R3 -> S6, R4 and R12 -> S7a), which is what R24 asks of the runner
  before those steps build the rules. The same runner over
  `harnesses/kimi-code/replay/behaviour` with `behaviour_reference.decide` is
  PASS and is `test_the_reference_detector_passes_the_behaviour_corpus`.
* `core/traceability_report.py` with `--plan` and `--contract` given as paths:
  63 in-scope lessons, 37 rows of 5.1, 144 #121 ids (R001-R116, AC01-AC28), 0
  gaps. The AT registry carries one literal key, `per-id table`, because plan 5.1
  names the per-id table itself as the AT of its last row.
* `core/owner_coverage.py` over the three raw OM1 host logs (read-only; no text is
  written anywhere): 1218 distinct owner message ids, 44 uncovered (8 in A, 31 in
  B, 5 in C) and the undumped window in B from 13:50:49 to 16:37:17, plus the
  shorter C window. The oracle counts ids; the audit extract of the same logs
  holds 1200, and the 18-message difference is 18 ids carrying the same text as an
  earlier message in the same session (a host re-insertion). The pass is
  INCOMPLETE, as the step row requires.

## The one thing this step can not build without a change note

The `ab_verdicts` and `ab_items` guards refuse a verdict's own rewrite but not
its deletion, and not a change to another of its columns. That is a frozen schema
definition (`table:ab_verdicts`, `table:ab_items`), so the exact definition, the
reason and the smallest change are in the lane report under "Needs lead or owner"
and not in this PR.

## Round 2: the whole record is validated before it is judged

The independent review of PR #152 reproduced false greens in three of the five
tools. The rule that follows from them, and that the code now enforces, is the
same in all five: **every fact a verdict needs is required, and absent, empty,
unknown, contradictory or self-declared evidence never gives PASS, NO OUTPUT
CHANGE, COMPLETE or CLEAN.** A record is validated against closed lists first; an
unknown value is no verdict, not a finding.

What changed, tool by tool:

* `core/sprint_ab.py` judges B's **results**, not only presence: a fail, a skip,
  an error or a null in B is a regression, listed by name; a declared added or
  changed test must pass in B; a waiver covers only a not-measured item. Every
  run, attempt, tree, head, commit, manifest, host run and pinned conclusion the
  verdict needs is required, the counted attempt must be the candidate, any
  disagreement between attempts on one tree is a flip, the planted difference is
  **computed** from per-path `{base, planted, observed}` hashes, a regeneration
  must reproduce the declared derived content, the brief's change list is a real
  `git diff base..head`, and `write()` inserts every attempt (the failed and the
  lost ones) and refuses a second verdict for the same A run, B run or tree pair.
* `core/traceability_report.py` resolves every AT id (in a row and in a
  disposition), requires a pending step to exist in plan 4.3, resolves a test
  reference to a real `def`/`class`, checks the 14 `R9`/`OM1` rows of section 5,
  compares the plan's sets with the committed `plan-trace-index.json` (with its
  source revision and sha256), and reports **covered now / pending on a step /
  gap** as three counts in the verdict line.
* `core/owner_coverage.py` keeps every user message: a missing id, a missing or
  unknown origin, an id with more than one text and a governor id with other text
  are all *unattributed*, listed, and the pass is INCOMPLETE; a steer
  (`prompt.steered`) is a message; a session the record names without a log is
  reported; `coverage` and `attribution` are two separate verdicts.
* `core/replay_suite.py` lists every case in the manifest, requires a clean twin
  in the selection before it can pass, reports a deleted case, re-runs the
  fixtures when `expectations.json` changes, finds a fixture in a subdirectory,
  and names a detector that throws.
* `core/retroactive_audit.py` refuses a record with no claim or a null one, a
  pattern that matches nothing, a record that cites its own file, an id used
  twice and an invalid pattern; the hash is of the raw bytes.

The dispositions were re-read against the plan (R017, R032, R064, R066, R089,
R092, R102, R008, R098, AC04, AC14, AC15, AC16, AC17); four ids the plan gives no
AT (R089, R102, AC15, AC16) are recorded as `gap` and reported to the lead
rather than given an invented one.
