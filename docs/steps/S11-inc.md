# S11-inc step plan: the three S11 tools and the sprint A/B compare

Step `S11-inc` of the harness v3 build (plan 4.3 row S11-inc; there is no G0
scope file for it, the 4.3 row is the scope). Dependencies: S-FX and S2-IF. This
document is the step plan; it is re-read in round 3, when the sprint A/B compare
was split into `collect` and `compare`.

## Two PRs: which acceptance item is where

The step's work is split across two pull requests into `integration/s1`, reviewed
separately:

| PR | Branch | Files | Acceptance items |
|---|---|---|---|
| #152 (this one) | `step/S11-inc` | `core/traceability_report.py`, `docs/traceability/*`, `core/owner_coverage.py`, `core/replay_suite.py`, `core/retroactive_audit.py`, their tests, `core/tests/test_step_doc.py`, this document | `s11-runner-*`, `s11-trace-*`, `s11-led6-*`, `s11-audit-*` |
| the second (step/S11-inc-B) | `step/S11-inc-B` | the compare module and its tests (in that branch only), and the design of its record | `s11-ab-*`: every verdict rule of the AB-1 row |

The split is deliberate: three rounds of patches to the compare left false
passes, so it is redesigned from a written design (`S11-inc-B-design.md`, in the
lane report folder) before any code. `docs/traceability/at-registry.json` marks
`AB-1` and `CTL-5` **pending** here: their tests move with the second PR, and
their `remaining` field names where.

## WP4 — the sprint A/B compare (second PR)

Not in this PR. The design and the code travel with `step/S11-inc-B`, reviewed on
its own: three rounds of patches to the compare left false passes, so it is
designed from a written fact table before any code. `AB-1` and `CTL-5` are
**pending** in `docs/traceability/at-registry.json` here, and their `remaining`
field names the second PR.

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
disposition**, requires a pending step to exist in plan 4.3, loads a test
reference through `unittest`'s loader and refuses one it does not collect (a
name from a docstring, a class with no test, a helper function) and one the
loader would skip, checks the 14 `R9`/`OM1` rows of section 5, and compares the
plan's sets with the committed `docs/traceability/plan-trace-index.json` (source
revision and sha256 included). A `built` entry carries the plan's sentence cut
into parts, each a literal quote of its own plan row (a multi-row entry may quote
any of its rows; a paraphrase, or a text under 12 characters, is refused by
name), and a part is never better than its evidence allows: `remaining` names a
step of plan 4.3 that still owes it, `named` gives a test the loader collects but
nobody has confirmed, and `checked` is a named part plus `checked_by` = a review
URL or id, the reviewer's own words, and the sha256 of the test file and the
`core/` modules it imports. A review file `docs/traceability/reviews/<id>.md`
must hold those words and the part's id (`AT#n`), and a changed source demotes a
checked part to named by itself; so does a skip the run reports
(`--skipped-tests`: method, class, `setUpClass`, `setUpModule` or module forms;
an unknown form is refused), because the loader sees a skip decorator but not one
raised in `setUp`, `setUpClass`, `setUpModule` or the body. A row reads
**covered now** only when every part it rests on is checked, **partly** when at
least one is, **named, not checked** when tests are only named, and **pending**
when nothing is shown; a gap inside a row never lifts its state and is carried
beside it as `gaps N`. An alias reads the state of what it points to, an alias
cycle is refused by its links, a cited module that calls `sys.exit` is a gap and
not an exit, and `was_ids` in the registry is the only place the `X (was Y)`
form counts as one requirement. The per-id table shows table shows what each id's
AT reaches, not the word `at`, and a table that records ids with no plan AT
carries `gaps N` beside its own state, never a lifted one. Its verdict line carries five counts:
covered now, partly covered, named not checked, pending on a step, gaps; the word COMPLETE is used
only when nothing is pending, and the same line states the pending count.

`RUN-1` is two requirements in the plan's own words (`Run/publish`, row 43 and
row 57 on S10; `R10 (was RUN-5)`, the `versions.lock.json` check on S1b): the
registry splits them, `RUN-1` is pending on S10 and `RUN-5` is built, and the
5.1 row whose Req cell reads `RUN-1 (was RUN-5)` rests on `RUN-5`.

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
| a test the loader does not collect, and one it skips, are not tests | `test_traceability_report.Loader.test_a_class_with_real_tests_resolves`, `test_traceability_report.Loader.test_a_skipped_class_is_not_a_test`, `test_traceability_report.Loader.test_a_skipped_method_is_not_a_test`, `test_traceability_report.Loader.test_a_class_with_no_test_methods_is_not_a_test`, `test_traceability_report.Loader.test_a_helper_function_is_not_a_test`, `test_traceability_report.Loader.test_a_def_inside_a_docstring_is_not_a_test` |
| a part is remaining, named or checked; only the review's hash makes it checked; a changed source or a skipped test demotes it | `test_traceability_report.PartStates.test_a_part_with_an_unknown_step_is_refused`, `test_traceability_report.PartStates.test_a_named_part_is_not_covered`, `test_traceability_report.PartStates.test_a_checked_part_needs_the_review_and_the_hash`, `test_traceability_report.PartStates.test_a_changed_test_source_demotes_a_checked_part_by_itself`, `test_traceability_report.PartStates.test_a_row_with_one_checked_part_of_two_is_partly`, `test_traceability_report.PartStates.test_a_row_with_every_part_checked_is_covered`, `test_traceability_report.PartStates.test_a_skipped_test_from_the_run_demotes_a_checked_part` |
| a part's text is a quote of the plan; the `X (was Y)` form counts only where the registry lists it; an alias cycle is refused | `test_traceability_report.PartStates.test_a_paraphrased_part_is_refused`, `test_traceability_report.WasIds.test_the_was_form_counts_only_where_the_registry_lists_it`, `test_traceability_report.Cycles.test_an_alias_cycle_is_refused_and_names_its_links` |
| a built entry carries the plan's sentence in parts, each with a test or the step that owes it | `test_traceability_report.BuiltParts.test_a_built_entry_without_parts_is_refused`, `test_traceability_report.BuiltParts.test_a_part_with_neither_a_test_nor_a_step_is_refused`, `test_traceability_report.BuiltParts.test_a_part_with_no_plan_sentence_is_refused`, `test_traceability_report.BuiltParts.test_a_part_left_to_a_later_step_makes_the_row_partly`, `test_traceability_report.BuiltParts.test_a_row_resting_only_on_a_partly_entry_reads_partly` |
| an alias reads the state of what it points to; an alias of itself is refused | `test_traceability_report.Aliases.test_an_alias_takes_the_state_of_what_it_points_to`, `test_traceability_report.Aliases.test_an_alias_of_a_partly_entry_reads_partly`, `test_traceability_report.Aliases.test_an_alias_of_itself_is_refused` |
| the per-id table shows its AT's state and its own recorded gaps | `test_traceability_report.PerIdTable.test_a_disposition_shows_what_its_at_reaches_not_the_word_at`, `test_traceability_report.PerIdTable.test_a_disposition_on_a_named_at_reads_named_not_covered`, `test_traceability_report.PerIdTable.test_a_table_row_that_records_gaps_is_not_covered` |
| a removed lesson or row fails against the index | `test_traceability_report.Lessons.test_a_removed_lesson_fails_against_the_committed_index`, `test_traceability_report.Lessons.test_a_row_removed_from_5_1_fails_against_the_index` |
| the 14 R9/OM1 rows are checked | `test_traceability_report.ExtraRows.test_every_r9_and_om1_row_is_checked` |
| the count is the log's own; nothing is lost; attribution is separate | `test_owner_coverage.Count.test_the_count_is_the_logs_own_role_count`, `test_owner_coverage.Count.test_the_same_id_with_other_text_is_unattributed`, `test_owner_coverage.Count.test_a_user_message_with_no_id_is_unattributed`, `test_owner_coverage.Count.test_a_log_with_no_owner_message_says_there_was_nothing_to_attribute`, `test_owner_coverage.Coverage.test_a_covered_session_is_still_not_attributed` |
| the plan's recorded 44 are marked; windows are named by dates; the second source is named | `test_owner_coverage.PlanNames.test_the_plan_recorded_uncovered_ids_are_marked`, `test_owner_coverage.PlanNames.test_a_window_is_named_by_its_dates`, `test_owner_coverage.PlanNames.test_attribution_is_named_incomplete_with_its_owner_step`, `test_owner_coverage.PlanNames.test_a_field_that_is_named_but_not_read_changes_nothing` |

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
