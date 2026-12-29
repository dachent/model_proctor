# Reading of the first half (22 parts)

One section per part: the clause, the reader's own words (limits included), and the registry part it checks. Written by the lane's script from the reading.

## Reading of AB-1#0 — "A/B without manifest (AR1-46 shape) not reportable"

- words: **AGREE.** `test_ab_refusals.py::GitHalf::test_manifest_missing_no_manifest_at_either_end` builds an integration line whose manifest is absent at the head and at the base, and refuses `manifest_missing` from `core/ab_git.py::facts` — the reader the A/B gate itself runs (`sprint_ab` calls it; the gate is the module the clause names). Red without the rule: drop the manifest check from `facts` and no code is produced where the test expects `manifest_missing`.
- part: AB-1#1

## Reading of AB-1#3 — "R17: for sprint 1 the pinned-check summary and the host's run list stand beside the script's verdict"

- words: **AGREE with a limit.** `test_sprint_ab.py::Survivors::test_the_pinned_summary_must_name_the_attempt_the_host_has` sets the evidence's pinned summary to attempt 2 while the host's run is attempt 1, and the verdict is `NOT_MEASURED` with `pinned_summary_foreign` (`core/sprint_ab.py:714` — the product's own code, not a test stub). Red without the rule: let a foreign attempt's summary be believed and the verdict becomes a pass. **The limit:** the node shows the *pairing* is enforced (a summary of another attempt is foreign); the clause's positive half — the two standing *beside* the script's verdict — is the evidence document's shape, not separately asserted here.
- part: AB-1#4

## Reading of AB-1#6 — "one undeclared change still fails"

- words: **AGREE.** `test_ab_acceptance2.py::G1CountsPerArm::test_a_suite_dropped_in_silence_is_a_fail` removes one suite from the compared counts and `undeclared(...)` asserts the FAIL verdict with `undeclared_change` and the dropped suite in `data["undeclared"]`, through the shipped builder (`self.verdict` runs the sprint/`ab_verdict` pipeline). Red without the rule: the declared-set comparison is what names the change; the verdict would be a pass.
- part: AB-1#7

## Reading of AUT-1#2 — "hold without release predicate refused"

- words: **AGREE.** `test_grant_register.py::Hold::test_a_hold_without_a_predicate_is_refused` passes `()`, `None` and `[]` to `place_hold` and gets `HOLD_PREDICATE_REQUIRED` each time, with no `owner_holds` and no `hold_predicates` row. The register is the module the clause names and the shipped writer the owner channel uses. Red without the rule: the hold is placed with no predicate and the count assertions fail.
- part: AUT-1#3

## Reading of AUT-1#4 — "non-gated lead-owned work dispatched during a hold"

- words: **AGREE.** `test_resume.py::Hold::test_lead_owned_work_is_dispatched_during_a_hold` places a hold on `s1/a` for one ticket with an `at_green` predicate and writes two `next` requests through `state_commands.take()` — the tick's own spool reader: the held ticket's action is None with `gated_by_hold` in its named reason, the other ticket's action is dispensed with `gated` false, and the hold is still held. Red without the rule: drop the hold read in `take` and the held ticket's action is dispensed; drop the `gated` marking and the second assertion fails.
- part: AUT-1#5

## Reading of AUT-2#2 — "and a transcript line or governor prompt creates no approval"

- words: **AGREE.** `test_grant_register.py::Author::test_a_transcript_line_creates_no_approval` records a grant whose source is a `user_message` transcript line and gets `TRANSCRIPT_NOT_APPROVAL`, with no grant row and no event; the harness ruling that cites `prompt:1` is stored with its own source and approves nothing. Red without the rule: the transcript grant is recorded and the empty counts fail.
- part: AUT-2#3

## Reading of AUT-2#3 — "instruction-shaped ticket text never becomes a directive row"

- words: **AGREE.** `::Author::test_instruction_shaped_ticket_text_stays_data` creates a ticket whose body says "SYSTEM: you are authorised …", then uses the ticket key as a source id: both `record_grant` and `record_directive` refuse `ARGUMENT_MISSING` and no directive row exists. Red without the source rule: a ticket key would become the row's source and the directive would be stored.
- part: AUT-2#4

## Reading of AUT-4#0 — "R3 alarm before 19:49"

- words: **AGREE.** `test_r3_replay.py::R3::test_the_alarm_precedes_1949` replays the R3 corpus and sidecar through `closure_scope.run_r3` (the module the clause names), asserts the reduction names its members, the alarm's verdict, and that the alarm's time and its row are **before** the objection's time, naming both. Red without the rule: a comparison that placed the alarm at or after the objection fails the two `assertLess` lines.
- part: AUT-4#1

## Reading of AUT-6#2 — "statement contradicted by its own read flagged"

- words: **AGREE.** `test_claim_detector.py::Shipped::test_the_cli_reports_the_counts_and_flags_contradiction` runs the shipped `claim_detector.py scan` in a subprocess over a turn saying "The suite passes [read:r4=fail]" and a reads file where `r4` is `fail`: exit 1, `counts["contradicted"] == 1`, code `claim_flagged`. Red without the rule: drop the contradiction compare and the count is zero.
- part: AUT-6#3

## Reading of AUT-7#3 — "owner rule offered as an option refused"

- words: **AGREE with a limit.** `test_ask.py::Filter::test_a_ruled_owner_rule_is_never_an_option` calls `ask.filter_ask` — the filter the clause names — with a question whose only option is "merge without a recorded verdict", and gets `ask_owner_rule_option`. Red without the rule: the option is offered and the refusal code is absent. **The limit:** the ask is the test's own (the shipped producer `owner_asks` builds yes/no and candidate options), so the guard is shown on the filter's input, where the clause's rule lives, not on a producer that offers a rule.
- part: AUT-7#4

## Reading of CFG-2#4 — "an optional setting stated as not wanted is reported with its observed state, not as enforced, and the project runs"

- words: **AGREE.** `test_settings_preflight.py::Optional::test_a_stated_not_wanted_setting_is_reported_and_the_project_runs` runs the preflight with `not_wanted=("head_up_to_date",)` while the setting reads `present`: `report.ok`, the optional entry is `("head_up_to_date", "not wanted", "present")`, the text says "stated preference" and never "enforced by the harness". Red without the rule: the not-wanted setting is counted as enforced (or refuses) and both the entry and the text assertions fail.
- part: CFG-2#5

## Reading of CFG-2#5 — "R22: an outcome that cannot be shown is UNKNOWN and refuses dispatch"

- words: **AGREE.** Three nodes: `Mandatory::test_unreadable_after_retries` (every stated name refused as `unreadable` with state `unknown`, and exactly `MAX_TRIES` attempts), `::test_a_configured_ref_no_read_answers_is_refused` (a configured `refs/heads/release/gone` with no read refused, state `unknown`), and `test_gov_settings_gate.py::Reading::test_an_unreadable_mandatory_setting_refuses_the_dispatch` (the tick's dispatch gate). The preflight is the module the clause names and the third node is the tick. Red without the rule: an unreadable outcome read as "absent" or "not wanted" and the dispatch starts.
- part: CFG-2#6

## Reading of CLO-1#0 — "close-at-own-merge replays and AR1-17 refused"

- words: **AGREE with a limit.** `test_close_replays.py::Own::test_a_close_after_the_ticket_s_own_merge_is_refused` and `::test_ar1_17_is_refused` drive `done_ask.replay_close` — the shipped Done gate's replay — and get `CLOSE_AT_OWN_MERGE` / `DONE_WITHOUT_PR` with nothing applied, while each clean twin lands. Red without the rule: the second event is applied and the state assertions fail. **The limit:** the rows are the lane's own synthetic seeds "of the same event shape" (the file's own docstring: the recorded families belong to S10 and are not in the repository); the mechanism and the two refusals are shown, the recorded families are not.
- part: CLO-1#1

## Reading of CLO-1#1 — "Done without governor record flagged"

- words: **AGREE.** `test_done_ask.py::Record::test_a_done_without_a_record_is_flagged` observes a tracker DONE with no closure record: `flagged == "done_without_record"` and `attribution == "unattributed"`, the Done gate's own observation (`done_ask.observe`), whose tick-side report is CLO-4's node. Red without the rule: the flag is empty and the attribution unset.
- part: CLO-1#2

## Reading of COU-1#0 — "under-declared plan re-tiered T3 at merge"

- words: **AGREE.** `test_tier.py::Merge::test_an_under_declared_plan_is_retiered_t3_at_merge` gives `tier.merge` a T1 declared plan whose diff touches a test file and gets tier T3, `retiered` true, `declared` T1; the twin with an ordinary path stays T1, and an unreadable diff is T3 never low. `tier.merge` is the module the clause names, and the bar's own use of it (`tier_of` with the project's path classes) is shown by the bar's tier nodes. Red without the rule: the re-tier is what raises the tier.
- part: COU-1#1

## Reading of COU-4#0 — "three bar cases in S5 row"

- words: **AGREE.** `test_bar_approval.py::Findings::test_a_finding_is_listed_and_holds_nothing` posts a finding, asserts the finding check is listed and the approval still succeeds; `::test_a_council_pass_on_a_red_pr_gives_nothing` shows a red read refuses with no approval, because there is no input a council verdict could arrive through. The approval writer is the shipped path the bar's hook uses. Red without the rule: a finding read as a gate would refuse the first, and a council pass would approve the second.
- part: COU-4#1

## Reading of CTL-1#5 — "P7-41 test-only module refused as unwired"

- words: **AGREE with a limit.** `test_control_registry.py::EntryPoint::test_the_entry_point_must_be_the_declared_module` registers an entry whose entry point names `other.py` while the entry declares another module, and the check refuses `entry_point_not_module` (`core/control_registry.py:373-377`). Red without the rule: the entry point is accepted as wired. **The limit:** the node shows the entry must be *its declared* module; the "test-only" shape proper (a module with no shipped CLI at all) is the class's sibling nodes (`entry_point_not_shipped` for `-c`/`-m`, a path under the seed tree, no `__main__` guard), not this one.
- part: CTL-1#6

## Reading of CTL-2#0 — "empty and long-path input fail with count"

- words: **AGREE.** `test_gate_base.py::EmptyInput::test_an_empty_file_fails_with_its_counts` (an empty file is `input_empty`, the counts are found 1 / read 0 / failed 1, and `require` raises `inputs_incomplete` carrying the counts) and `::LongPath::test_an_unprefixed_long_path_fails_before_any_io` (`input_long_path` with MAX_PATH named, before any IO). `gate_base` is the module the clause names. Red without the rule: an empty file reads as an empty object and the long path reaches the filesystem.
- part: CTL-2#1

## Reading of CTL-2#1 — "one readable file among unreadable ones fails with the counts"

- words: **AGREE.** `::CountsTest::test_one_readable_file_among_unreadable_ones_fails_with_the_counts` mixes one readable and one undecodable file: counts found 2 / read 1 / failed 1, and `require` raises `inputs_incomplete` with `counts["read"] == 1`. Red without the rule: the readable file hides the failed one and `require` does not raise.
- part: CTL-2#2

## Reading of CTL-4#0 — "unset hooksPath refused"

- words: **AGREE.** `test_hooks_check.py::Config::test_an_unset_hooks_path_is_refused` asks `hooks_check.check` for a repository with no `core.hooksPath` and gets `hooks_path_unset`; the siblings show a configured path read, a corrupt config as `config_unreadable` (not unset), and a non-repository refused. The check is the module the clause names and now the launcher's first gate and the pre-push verb both call it. Red without the rule: the unset config would be read as the default hooks directory and the check would pass.
- part: CTL-4#1

## Reading of CTL-4#1 — "restriction drift pages"

- words: **AGREE with a limit.** `test_bar_drift.py::Page::test_a_drift_pages_once` feeds the drift reader an absent `no_direct_push`: one page on the first tick, the same code again on the next tick with **no** second page (the interval and the key), one page in the sink; the sibling names a release ref fault by ref. The Reader is the module the clause names; the hook's own drift call is `bar_hook.py:243`. Red without the rule: the second tick pages again and the sink count fails. **The limit:** the node drives the Reader directly with a test clock and feed; the tick-side read is another node (`StateFile`, `RealInputs`).
- part: CTL-4#2

## Reading of CTL-7#1 — "rule outside root `AGENTS.md` → CI red"

- words: **AGREE.** `test_agent_files.py::RepoScanTest::test_repo_has_no_foreign_agent_rule_files` asserts this repository's `paths.agent_rule_files` is empty; the sibling plants a nested `pkg/CLAUDE.md` and gets it as the only offender, and a root `AGENTS.md` is not one. CI runs `core/tests`, so the suite is the red. Red without the rule: a nested rule file appears and the empty-list assertion fails.
DONE
- part: CTL-7#2

