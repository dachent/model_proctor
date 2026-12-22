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
