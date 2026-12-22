# S11-inc step plan: the three S11 tools and the sprint A/B compare

Step `S11-inc` of the harness v3 build (plan 4.3 row S11-inc; there is no G0
scope file for it, the 4.3 row is the scope). Dependencies: S-FX and S2-IF. This
document is the step plan; it is re-read in round 3, when the sprint A/B compare
was split into `collect` and `compare`.

## Work packages, files, and the test that proves each item

| WP | Files (new) | Acceptance items |
|---|---|---|
| `WP1` | `core/replay_suite.py` | `s11-runner-loads-r-fixtures`, `s11-runner-stub-vs-working`, `s11-runner-empty-selection`, `s11-runner-unreadable-input` |
| `WP2` | `core/traceability_report.py`, `docs/traceability/*` | `s11-trace-lessons-and-5.1`, `s11-trace-missing-at-reported`, `s11-trace-per-id-121`, `s11-led6-count-and-coverage`, `s11-led6-om1-incomplete` |
| `WP3` | `core/retroactive_audit.py` | `s11-audit-bootstrap-records` |
| `WP4` | `core/sprint_ab.py` | `s11-ab-collect`, `s11-ab-compare`, `s11-ab-*` (every verdict rule) |

## WP4 — the sprint A/B compare, in two halves

A verdict that judges a record a person wrote by hand refuses honest sprints and
believes false ones. So the tool is two commands:

**`collect` builds the record from evidence and judges nothing.** From git in the
local clone: the base and head tree SHAs, the frozen head, every commit of the
range, the first-parent merges with the commits each introduced (a step branch's
commits belong to the PR whose merge brought them in), the blob hash of every
test file at the revision the arm ran on, the changed and deleted test files, the
declared derived files read at the *base* revision, and a regeneration commit's
after-state hashes. From the files the caller names: the arms' test results, the
arms' and the planted run's output folders (a sha256 per path), the host's saved
run list and check-runs, and the shared-state restore check. Every input is
recorded with its path and sha256. No network.

**`compare` judges and re-derives every git fact itself**: the tree SHAs, the
frozen head, the commit list, the diff and the test-file changes. A record that
disagrees with git gets no verdict. It takes on trust, and says so in its own
verdict text and in the brief: the arms' test results (each run's own report, its
hash recorded), the host's saved run conclusions and whether a run completed a
test step, the output files (re-hashed by the compare), the shared-state restore
check, and the owner's per-item waivers.

| Acceptance item | Test |
|---|---|
| the record is built from git and the named files | `test_sprint_ab.Collect.test_the_record_is_built_from_git_and_the_named_files` |
| a step branch's commits belong to the PR whose merge brought them in | `test_sprint_ab.Collect.test_every_commit_of_the_range_is_attributed_to_its_merge`, `test_sprint_ab.RealRange.test_the_range_is_fully_attributed` |
| a test file that is not at the arm's revision refuses | `test_sprint_ab.Collect.test_a_test_file_that_is_not_at_the_revision_refuses` |
| a regeneration is attributed only through a declared derived file | `test_sprint_ab.Collect.test_a_regeneration_commit_is_attributed_only_when_declared` |
| a record that disagrees with git gives no verdict | `test_sprint_ab.Verdicts.test_a_record_that_disagrees_with_git_gives_no_verdict` |
| an honest sprint passes; a known skip is unchanged; a new skip needs a declaration | `test_sprint_ab.Verdicts.test_a_comparable_sprint_is_no_output_change`, `test_sprint_ab.Verdicts.test_a_known_skip_in_every_arm_is_unchanged`, `test_sprint_ab.Verdicts.test_a_new_skip_in_b_needs_a_declaration` |
| a changed test file is declared by its step PR; the pinned baseline entry is named, not a disagreement | `test_sprint_ab.Verdicts.test_a_changed_test_file_is_declared_by_the_step_pr`, `test_sprint_ab.Verdicts.test_the_pinned_baseline_entry_is_named_not_a_disagreement` |
| a lost runner is INCOMPLETE and repeated; more than three is no verdict | `test_sprint_ab.Verdicts.test_an_honest_lost_runner_is_incomplete_and_repeated`, `test_sprint_ab.Verdicts.test_more_lost_runners_than_the_plan_allows_gives_no_verdict` |
| a flip is not a pass | `test_sprint_ab.Verdicts.test_a_flip_is_not_a_pass` |
| a waiver covers the noise only, never a drop | `test_sprint_ab.Verdicts.test_a_waiver_covers_the_noise_only`, `test_sprint_ab.Verdicts.test_a_waiver_never_covers_a_dropped_test` |
| the planted difference is computed from real output files | `test_sprint_ab.Verdicts.test_an_invented_planted_triple_is_caught`, `test_sprint_ab.Verdicts.test_a_planted_path_that_does_not_change_the_output_is_not_tried` |
| the trusted list is in the brief | `test_sprint_ab.Verdicts.test_the_trusted_list_is_in_the_brief` |
| every attempt is stored; a FAIL stands per tree pair; INCOMPLETE and NOT_MEASURED may be followed; a stored run row is reused | `test_sprint_ab.Write.test_a_verdict_is_written_with_every_attempt`, `test_sprint_ab.Write.test_a_fail_is_stored_per_tree_pair_whatever_the_sprint`, `test_sprint_ab.Write.test_incomplete_and_not_measured_may_be_followed_but_a_fail_may_not`, `test_sprint_ab.Write.test_a_stored_run_row_is_reused_when_identical` |

## WP1 — the incremental replay-suite runner

`core/replay_suite.py` loads both corpora through `harnesses/kimi-code/replay/replay_driver.py`
and the extract fixtures the plan names, selects cases incrementally, writes a
manifest of every case with its file hash, requires a clean twin in the selection
before it can pass, and reports a deleted case, a subdirectory fixture, a changed
sidecar and a detector that throws.

| Acceptance item | Test |
|---|---|
| loads the R1/R3/R4/R12 fixtures | `test_replay_suite.Loading.test_the_four_evidence_fixtures_load_in_their_own_format` |
| a stub detector is told from one that works | `test_replay_suite.Detectors.test_the_reference_detector_passes_the_behaviour_corpus`, `test_replay_suite.Detectors.test_a_stub_detector_fails_the_same_cases` |
| an empty selection, an empty corpus, a missing root, an unreadable case fail and are named | `test_replay_suite.Selection.test_an_empty_selection_is_reported_not_passed`, `test_replay_suite.Inputs.test_an_empty_corpus_refuses_and_never_passes`, `test_replay_suite.Inputs.test_a_missing_corpus_root_refuses`, `test_replay_suite.Inputs.test_an_unreadable_case_fails_and_is_named` |
| no clean twin, no pass; a deleted case is reported; the manifest lists every case | `test_replay_suite.ReviewCases.test_a_selection_with_no_clean_twin_can_not_pass`, `test_replay_suite.ReviewCases.test_a_deleted_case_is_reported`, `test_replay_suite.Manifest.test_the_manifest_records_every_case_and_its_input_hash` |
| a fixture with no expectation names its owner step | `test_replay_suite.Loading.test_a_fixture_without_an_expectation_names_its_owner_step` |

## WP2 — traceability, the per-id table and the LED-6 check

`core/traceability_report.py` resolves every AT id in a plan row **and in a
disposition**, requires a pending step to exist in plan 4.3, resolves a test
reference to a real `def`/`class` in a Python file, checks the 14 `R9`/`OM1` rows
of section 5, and compares the plan's sets with the committed
`docs/traceability/plan-trace-index.json` (source revision and sha256 included).
Its verdict line carries four counts: covered now, partly covered, pending on a
step, gaps; the word COMPLETE is used only when nothing is pending.

`core/owner_coverage.py` counts the host log's own user messages, keeps every one
(no id, no origin, an unknown origin, an id with more than one text, a steer)
accounted for, separates coverage from attribution, marks the messages of the
plan's recorded 44, names each undumped window by its dates, and says which step
brings the second attribution source when it is absent.

| Acceptance item | Test |
|---|---|
| every in-scope lesson and 5.1 row with its AT; a missing AT is reported | `test_traceability_report.Lessons.test_every_in_scope_lesson_carries_its_at_id`, `test_traceability_report.Lessons.test_a_lesson_absent_from_section_5_is_reported` |
| a disposition AT that does not resolve, a text that is not an AT, a gap disposition, a duplicate, an unknown id | `test_traceability_report.Issue121.test_a_disposition_at_id_that_does_not_resolve_is_a_gap`, `test_traceability_report.Issue121.test_a_disposition_that_is_not_an_at_id_is_a_gap`, `test_traceability_report.Issue121.test_a_gap_disposition_is_reported_and_fails`, `test_traceability_report.Issue121.test_a_duplicate_disposition_is_refused`, `test_traceability_report.Issue121.test_a_disposition_for_an_unknown_id_is_refused` |
| a test reference resolves to a real test; a pending step must exist | `test_traceability_report.Registry.test_a_word_from_a_docstring_is_not_a_test`, `test_traceability_report.Registry.test_a_pending_entry_counts_and_needs_a_step_of_the_plan` |
| a removed lesson or row fails against the index | `test_traceability_report.Lessons.test_a_removed_lesson_fails_against_the_committed_index`, `test_traceability_report.Lessons.test_a_row_removed_from_5_1_fails_against_the_index` |
| the 14 R9/OM1 rows are checked | `test_traceability_report.ExtraRows.test_every_r9_and_om1_row_is_checked` |
| the count is the log's own; nothing is lost; attribution is separate | `test_owner_coverage.Count.test_the_count_is_the_logs_own_role_count`, `test_owner_coverage.Count.test_the_same_id_with_other_text_is_unattributed`, `test_owner_coverage.Count.test_a_user_message_with_no_id_is_unattributed`, `test_owner_coverage.Coverage.test_a_covered_session_is_still_not_attributed` |
| the plan's recorded 44 are marked; windows are named by dates; the second source is named | `test_owner_coverage.PlanNames.test_the_plan_recorded_uncovered_ids_are_marked`, `test_owner_coverage.PlanNames.test_a_window_is_named_by_its_dates`, `test_owner_coverage.PlanNames.test_an_absent_second_source_is_named_with_its_owner_step` |

## WP3 — the retroactive-audit script

`core/retroactive_audit.py` re-reads every bootstrap claim from its source: a
missing claim, a null one, a pattern that matches nothing, a record that cites its
own file, a duplicate id and an invalid pattern all refuse; the hash is of the raw
bytes; a junction is never followed.

| Acceptance item | Test |
|---|---|
| every claim is re-read; a contradicted claim is a mismatch; an unreadable or missing source is not clean | `test_retroactive_audit.Records.test_every_claim_is_re_read_from_its_source`, `test_retroactive_audit.Records.test_a_contradicted_claim_is_a_mismatch`, `test_retroactive_audit.Records.test_an_unreadable_source_is_not_clean`, `test_retroactive_audit.Records.test_a_missing_source_is_named` |
| a junction is not followed; an empty record set refuses | `test_retroactive_audit.Records.test_a_junction_is_not_followed`, `test_retroactive_audit.Inputs.test_a_record_set_of_zero_claims_refuses` |
| the round-2 review's cases | `test_retroactive_audit.ReviewCases.test_a_claim_that_is_absent_or_null_is_refused`, `test_retroactive_audit.ReviewCases.test_a_pattern_that_matches_nothing_is_not_clean`, `test_retroactive_audit.ReviewCases.test_a_record_that_cites_itself_is_not_clean`, `test_retroactive_audit.ReviewCases.test_the_hash_is_of_the_raw_bytes` |

## The document against itself

`core/tests/test_step_doc.py` reads this file and requires every `test_…` name it
cites to exist as a `def` in a test file, and every test file it cites to be
there: a plan that names a test nobody wrote is a claim without a carrier.
