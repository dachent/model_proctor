The parts are the registry's own 1-based labels, as the audit says of itself; no numbering change was needed.

Labels are the registry's own (1-based).
| id | text | node(s) | cut | red line | verdict |
|---|---|---|---|---|---|
| part TRK-1#2 | "403/404 blocked" | core/tests/test_readiness.py::Board.test_an_unreadable_blocker_blocks_its_dependent; packages/arguspilot/tests/test_wire_readiness.py::Blocked.test_a_board_that_cannot_be_read_starts_nothing_and_the_tick_goes_on | cut: core/readiness.py:531, `return BLOCKER_UNKNOWN` -> `return UNREADABLE` (the refusal's own word, shape kept) | FAIL: test_an_unreadable_blocker_blocks_its_dependent; AssertionError: 'unreadable' != 'blocker_unknown' | PROVEN |
| part TRK-1#3 | "all pages read" | core/tests/test_readiness.py::Scan.test_every_page_is_read_and_two_reads_agree | cut: core/readiness.py:314-315, an early `return rows, pages, None, None, None` after the first page | FAIL: test_every_page_is_read_and_two_reads_agree; AssertionError: 1 != 2 | PROVEN |
| part LED-2#2 | "a failed schema change brings the old release back" | core/tests/test_backup_recipe.py::SchemaChange.test_the_old_file_stays_after_a_failed_migration; ::SchemaChange.test_a_migration_that_writes_before_it_fails_leaves_the_old_file_untouched | plant: core/state_schema.py:2560 a write on the original before the copy (`INSERT INTO schema_meta(key, value) VALUES ('planted','1')`); earlier plant: a `CREATE TABLE planted_write(x)` on the original | the table plant: ERROR: test_the_old_file_stays_after_a_failed_migration — `schema_incomplete: … extra=[('table', 'planted_write')]`; the row plant: both nodes OK (`Ran 1 / OK`) | NOT PROVEN |
| part LED-2#5 | "the governor is killed after each kind of remote write" | packages/arguspilot/tests/test_gov_smoke_legs.py::Legs.test_every_writer_kind_is_killed_as_a_process_or_named; core/tests/test_remote_writes.py::KillAfterTheWrite.test_each_kind_killed_after_its_write_leaves_one_object_and_one_row | plant: core/state_schema.py:114-116, a new kind `"note"` added to `REMOTE_WRITE_KINDS` | ERROR: test_gov_smoke_legs (unittest.loader._FailedTest) — `AssertionError: the table covers the frozen vocabulary` | PARTLY |
| part COU-4#1 | "three bar cases in S5 row" | packages/arguspilot/tests/test_bar_approval.py::Findings.test_a_finding_is_listed_and_holds_nothing; ::Findings.test_a_council_pass_on_a_red_pr_gives_nothing | cut: packages/arguspilot/bar/approval.py:819, the findings post (`post_check(pr.head_sha, FINDINGS_CHECK, …)`) -> `Attempt("approved", key, pr.head_sha, ())` | FAIL: test_a_finding_is_listed_and_holds_nothing; AssertionError: 'unknown' != 'approved' | PROVEN |
| part MRG-1#1 | "refusal-test suite incl. pipeline edit, `[skip ci]`, forged status" | packages/arguspilot/tests/test_bar_b.py::Pipeline.test_a_pr_editing_the_required_pipeline_is_refused; ::Merged.test_a_merge_at_another_head_pages_once; packages/arguspilot/tests/test_bar_evaluator.py::Text.test_each_marker_has_its_own_reason; ::Forged.test_a_check_from_another_app_does_not_count | cut: packages/arguspilot/bar/bar_evaluator.py:623, `if cfg.get("pipeline_edit"):` -> `if False:` | FAIL: test_a_pr_editing_the_required_pipeline_is_refused; AssertionError: 'pipeline_edit' not found in [] : {'number': 1, 'approved': True, 'codes': [], …} | PROVEN |
| part AB-1#1 | "A/B without manifest (AR1-46 shape) not reportable" | core/tests/test_ab_refusals.py::GitHalf.test_manifest_missing_no_manifest_at_either_end | cut: core/ab_git.py:832 and :835, the refusal's code `manifest_missing` -> `manifest_invalid` (the refusal kept, its word changed; the absent manifest still stops the reading) | FAIL: test_manifest_missing_no_manifest_at_either_end; AssertionError: 'manifest_invalid' != 'manifest_missing' | PROVEN |

TRK-1#2: the first cut I tried (returning `None` so the dependent is not blocked) reds by an ERROR, not the node's word; the cut above keeps the shape and reds the node's own assertion. The second cited node (the tick's board read) was not cut — the board-unreadable refusal is a different layer.

TRK-1#3: the paging loop's continuation is the rule; stopping after one page reds `board_reads` (`1 != 2`). The "two reads agree" half is the same loop's repeat and is not separately cut.

LED-2#2: two plants, neither on the rule. A table written on the original reds by an unrelated `schema_incomplete` (the node's later open refuses the extra table); a row written on the original is not seen at all (`Ran 1 / OK` both nodes), so the write I planted does not reach the file these nodes compare. The restore path the clause means was not located in this pass; nothing is claimed.

LED-2#5: a new kind reds the smoke file's own load-time guard (`the table covers the frozen vocabulary`), not the cited node's assertions; the cited node cannot even load under the plant. The table's vocabulary is enforced, the kill-per-kind node's own line is not what reds.

COU-4#1: the findings post is the first cited node's carrier; the council-pass node was not cut — its "gives nothing" is a refusal on the approval side, a different rule.

MRG-1#1: the pipeline-edit refusal is the first cited node's carrier; `[skip ci]`, the forged status and the another-head page are three further rules, not cut here.

AB-1#1: cut per the lead's instruction — the refusal is not removed, its code changes, and the node reds on the word with a readable report (`'manifest_invalid' != 'manifest_missing'`), not by an error.

Green after the last restore: every cited node re-run OK; the tree is clean. One test process at a time on one checkout; both PYTHON names unset. The user-folder skills listing before and after is identical.

3245128deccfcd7aeff61448098676338e7dc48a DONE
