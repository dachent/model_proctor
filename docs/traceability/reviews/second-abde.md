# Independent second reading: second-abde

One row per judgement: the id, the step, the reader's own words, and the registry part each placed test stands at. Written by the lane's script from the reader's table; anything of the machine it was read on is removed.

## Reading of CTL-8 S4, S1a

- step: S4, S1a
- verdict: AGREE
- words: `core/tests/test_agent_files.py::RepoScanTest` — `paths.agent_rule_files` (real file, loaded by path) returns the nested `pkg/CLAUDE.md` and `pkg/venv/CLAUDE.md` and nothing for a root `AGENTS.md`; drop the scan (return `[]`) and three of its six tests go red, and `paths.py --scan-agent-files` exits 1 only because the same function finds the file
- part: CTL-8#1

## Reading of CTL-8 S4, S1a

- step: S4, S1a
- verdict: AGREE
- words: `::AllowlistTest` — `paths.resolve` allows only the repo-root `AGENTS.md` (owner/governor) and refuses the four global files and a target repo's `CLAUDE.md` for all three roles; delete the allowlist branch and all five tests raise nothing
- part: CTL-8#2

## Reading of LED-6 S2, S11-inc

- step: S2, S11-inc
- verdict: AGREE
- words: `test_owner_coverage.py::Count.test_a_governor_prompt_is_not_owner_input` — a prompt recorded with its id and sha256 is `report.governor == ["msg_g"]` and `total == 1`; count it as owner input (`governor_verdict` returning False) and both assertions fall
- part: LED-6#2

## Reading of LED-6 S2, S11-inc

- step: S2, S11-inc
- verdict: AGREE
- words: `::Count.test_a_user_message_with_no_id_is_unattributed` — the report carries `"no id"` and `complete` is False; the no-id branch (`owner_coverage.py:239`) is the only producer of that reason, so removing it leaves the report complete and the test red
- part: LED-6#3

## Reading of LED-6 S2, S11-inc

- step: S2, S11-inc
- verdict: AGREE
- words: `::Count.test_a_copied_prompt_id_with_other_text_is_unattributed` — a recorded id re-used with other text lands in `unattributed` with "a recorded prompt id with other text" (`owner_coverage.py:398-401`); that branch is the only source of the phrase
- part: LED-6#5

## Reading of STO-1 S1a, S1b, S7a

- step: S1a, S1b, S7a
- verdict: AGREE
- words: `test_paths.py::PathResolveTest` — out-of-root, `..`, absolute escape, `state`/`custody`/`gov` for the agent (`gov_only`), installs (`global_install`/`agent_install`), the governor allowed, env overrides ignored; every one is a `paths.resolve` refusal, so removing any root rule turns its test red
- part: STO-1#1
- part: STO-1#6

## Reading of STO-1 S1a, S1b, S7a

- step: S1a, S1b, S7a
- verdict: AGREE
- words: `test_paths.py::DirectWriteProbeTest::test_every_root_recorded` — `_WRITE_ROOT_KEYS` includes `gov` and every key must come back with `write_attempted` true, an outcome in (possible, refused, unknown) and a method; `paths.probe_roots` walks `_PROBED = _ENSURED` (which holds `gov`) and `probe_write` really writes, so a probe that stopped attempting goes red
- part: STO-1#2
- part: STO-1#3
- part: STO-1#8

## Reading of STO-3 S1a

- step: S1a
- verdict: AGREE
- words: the same class: the direct write per root, the global roots access-checked and never written, every probe file removed; the text ("a direct file write is attempted per root and recorded") is exactly `probe_roots`'/`probe_write`'s behaviour, and the cleanup half is `test_every_probe_cleans_its_file`
- part: STO-3#2

## Reading of STO-4 S1b, S2, S9

- step: S1b, S2, S9
- verdict: AGREE
- words: `test_incidents.py::IncidentLifecycleTest.test_still_blocked_until_the_owner_record` — `incidents.close` raises `OwnerOnly` for agent and governor and `RecordRequired` for an owner close with no record, and `lane_blocked` is still true after each; `close` (`incidents.py:728-739`) is the only place those two refusals exist
- part: STO-4#3

## Reading of STO-6 S1a, S1b, S2, S-PLN

- step: S1a, S1b, S2, S-PLN
- verdict: AGREE
- words: `test_data_policy.py::PolicyPairTest.test_fail_closed_policy_blocks` — a synthetic key under `fail_closed:true` is `allowed False` with `secret_hit`, and `require_allowed` raises; `require_allowed` is the call `outbound_gate.py:664` makes, and the key is assembled at run time, so no literal is typed
- part: STO-6#1

## Reading of STO-6 S1a, S1b, S2, S-PLN

- step: S1a, S1b, S2, S-PLN
- verdict: AGREE
- words: the same class, `test_permitting_policy_passes_the_clean_twin` — the same key under `fail_closed:false` is `allowed True` with "permits" and the reason never carries the key; the pair is what makes a constant answer fail
- part: STO-6#2

## Reading of LED-1 S2, S9

- step: S2, S9
- verdict: AGREE
- words: `test_ledger.py::Cas` — appends at stale revisions 0, 1 and 3 are `STALE_REVISION`, a second `EV-1` is `DUPLICATE_EVENT`, and the log is unchanged in both; `Ledger.append` is the one writer the state service and the tick use, so removing the CAS turns both tests red
- part: LED-1#1

## Reading of STO-4 S1b, S2, S9

- step: S1b, S2, S9
- verdict: AGREE
- words: `test_incidents.py::FalsePatternTest.test_a_ticket_key_opens_no_incident` (a ticket key, a sha256 and a uuid open none) and `::IncidentLifecycleTest.test_a_sibling_lane_is_not_blocked` (the tainted lane is blocked, `s1/scanner` is not); the pattern set and the lane filter are the only gates in `scan_transcript` → `open_incident`
- part: STO-4#1
- part: STO-4#4

## Reading of MRG-3 S2

- step: S2
- verdict: DISAGREE
- words: see DISAGREE 1: `ConflictTest`, `BaseRefTest`, `IntegrationRunTest` do not exist; the lost-parent-change rule is `DropTest`, the base-ref test is elsewhere, and no test shows an integration run of the composed tree

## Reading of STO-2 S2

- step: S2
- verdict: DISAGREE
- words: see DISAGREE 2: `Close.test_a_leftover_worktree_fails_close` is `packages/arguspilot/tests/test_gov_dispatch.py::Complete::test_a_leftover_worktree_fails_close`, not `test_lease_store.py`; the other five are real

## Reading of GOV-6 S1b

- step: S1b
- verdict: AGREE
- words: `test_quota.py::TickTest` — `decide_tick` pauses at 49 GB with `disk_floor`/`floor == 50 GB`, pauses at exactly 50 GB, recovers at 51 GB, pauses an over-quota `wt` class with `class_quota`/`cap == 30 GB` and ends that class's lease; drop any term from `quota.decide_tick` and its own test fails, and `gov/caps.pause` → `dispatch.py:659` is the consumer
- part: GOV-6#6

## Reading of GOV-6 S2

- step: S2
- verdict: AGREE
- words: `test_cap_meter.py` — `Readings.test_injected_readings_change_the_cap_in_one_tick` follows 1→2→1 with `reading_id` recorded per decision; `Slots.test_a_slot_request_above_the_cap_is_refused` raises `CAP_EXCEEDED`, `::test_a_dead_tree_frees_its_slot` runs three real processes and frees it, `::test_an_unreadable_slot_row_holds` holds with `LEASE_INVALID`; all four are `CapMeter`'s own arithmetic
- part: GOV-6#1
- part: GOV-6#2
- part: GOV-6#3

## Reading of AUT-7 S2

- step: S2
- verdict: AGREE
- words: `test_definitional.py::Measurement` — a caller-supplied row is stored and `decide_definitional` refuses "caller supplied"; a constant script and a name-keyed script are `MEASUREMENT_NOT_DISCRIMINATING` with "all gave"/"cannot be told apart" and store no row (the count is asserted 0); `Condition.test_an_unmet_condition_stays_open` refuses `ADJUDICATION_OPEN` until the condition is met; `Verbatim` carries the rule verbatim and refuses an altered `owner_verbatim`
- part: AUT-7#1
- part: AUT-7#3
- part: AUT-7#5

## Reading of LED-4 S2

- step: S2
- verdict: AGREE
- words: `test_remote_writes.py::Crash.test_one_remote_object_and_one_completed_row` — five real children killed with `os._exit(9)` at points 0-4, then reconcile: one intent, `CONFIRMED`, one `LANDED` result, one remote object per case; `::Drift.test_an_unattributed_write_is_flagged` and `::KindTableTest.test_every_kind_of_the_vocabulary_ends_confirmed` (every kind of the closed vocabulary) both exist in the same file
- part: LED-4#2
- part: LED-4#3

## Reading of CTL-5 S4

- step: S4
- verdict: AGREE
- words: `test_quarantine.py` — `Flip` (same tree → `quarantine`/`same_tree_flip`; another tree → `allow`/`repaired_on_another_tree`; exact case compare; one commit on two trees → `run_inconsistent`), `Retrigger`, `Failures`, `Serial` (the alone-run rules), `List`, `History`, `Cli` all exist, and every code comes from `quarantine.decide`'s branches
- part: CTL-5#1
- part: CTL-5#3
- part: CTL-5#4
- part: CTL-5#5
- part: CTL-5#6

## Reading of CTL-1 S4

- step: S4
- verdict: AGREE
- words: `test_seed_runner.py` — `CleanRun` asserts the seed/twin/at-test trinity is `("ok","ok","ok")`, `BrokenSeed` gives `seed_passed_on_violation`, `expected_code_mismatch`, `clean_twin_failed`, `ShippedEntry` refuses a gate call, own argv and an entry point under the seed tree, `AcceptanceTest` refuses fail/skip/xfail/zero, `Freeze` compares the inert set with the freeze file; the entry shape is the registry's own, and CI runs the same `seed_runner.run`
- part: CTL-1#1
- part: CTL-1#2
- part: CTL-1#3
- part: CTL-1#4

## Reading of AB-1 S11-inc

- step: S11-inc
- verdict: AGREE
- words: `test_ab_acceptance.py` — `HonestSprints.test_a_sprint_without_test_or_output_changes_is_no_output_change` asserts the verdict through `self.verdict` (exit too), `planted == [R1, R3]`, `planted_checked is True`; `Admission.test_a_failed_restore_stops_b` is `no_verdict(..., "restore_failed")` and `::test_a_stale_reference_gives_no_verdict` is `no_verdict(..., "stale_a")`; `Attempts` carries `runner_lost` at :926/:948; `test_sprint_ab.py::PlantedCheck` exists. Each sprint runs the shipped CLI (`core/sprint_ab.py`), and a lost runner/restore/stale A stops the verdict by `sprint_ab`'s own reasons
- part: AB-1#6
- part: AB-1#8
- part: AB-1#9

## Reading of CTL-5 S11-inc

- step: S11-inc
- verdict: DISAGREE
- words: see DISAGREE 3: the flip method is `Attempts.test_green_beside_red_on_one_head_is_a_flip` (:904), not `NoiseLateAndWaived`'s; the assertion is exactly the claim

## Reading of CLO-2 FS

- step: FS
- verdict: AGREE
- words: `test_gov_dispatch.py::Complete` — no branch → not complete, branch with no PR → not complete, branch + open PR at the verified sha → complete with the PR number; a worktree lease still held → `complete=False`, `code == LEASE_HELD`, then complete after release; `ask_done` raises `ADAPTER_UNKNOWN` while not complete. Every clause is `dispatch.complete_lane`'s own return
- part: CLO-2#1

## Reading of CLO-2 S7a

- step: S7a
- verdict: AGREE
- words: the same class, named for its first method; it asserts `ADAPTER_UNKNOWN`, the branch-no-PR case and the PR number, all from `complete_lane`; b.md's own note (calls the module; `ask_after_close` is the caller) is accurate
- part: CLO-2#2

## Reading of GOV-3 S7a

- step: S7a
- verdict: AGREE
- words: `test_gov_retry.py::Retry.test_rq5_28_stops_after_one_retry` — `retry.decide` retries at attempt 0 and at 1 answers `retry False`, `reason == "one retry only"`, and `resumed_session` raises `RetryRefused`; the tick half (`test_gov_smoke_stall.py::Provider`) asserts `woken[0]["reason"] == "provider_error"` in the same session and no second prompt across two further ticks; a permanent 401 is held (`policy_refused`)
- part: GOV-3#1

## Reading of GOV-5 S7a

- step: S7a
- verdict: AGREE
- words: `test_gov_seats.py::Route.test_a_dead_route_fails_preflight` raises `SeatRefused` with `CHECK_REFUSED` and a `refused` record while the twin is `ok`; `Orchestrator`, `Token` exist with their claims; `test_gov_rules.py::SeatsWire` installs the configured table through `gov.hook("seats")` and the tick refuses with `CHECK_REFUSED` and no session (on an unreadable lock — b.md states that)
- part: GOV-5#1
- part: GOV-5#2
- part: GOV-5#3

## Reading of GOV-6 S7a

- step: S7a
- verdict: AGREE
- words: `test_cap_meter.py::Readings` (1→2→1 with `reading_id`), `::test_the_disk_floor_pauses_in_one_tick`, `Slots.test_a_dead_tree_frees_its_slot`; `test_gov_join.py::K4CapAfterStart` shows 3 starts, `provider_in_flight == 3` for just-started sessions with no turn, and 0 starts on the next tick; `test_gov_caps.py::Pause` and `test_gov_accept.py::Guards.test_the_pause_guard` (dispatch stage, `body["started"] == []`, `disk_floor`) exist; b.md states the hand-built `report.cap`
- part: GOV-6#4
- part: GOV-6#5

## Reading of GOV-7 S7a

- step: S7a
- verdict: AGREE
- words: `test_gov_wiring.py::RedMain` — `_tick` builds `tick.Governor(body)` over the fake host and calls `run_tick()`; one failed required run beside a passed one is `state == "red"`, `failed == ["suites"]`, `opened` true and a ticket row exists; a pending run beside a finished failure stays `red` with `pending == []`; the order of the runs does not change the answer
- part: GOV-7#1

## Reading of LED-2 S7a

- step: S7a
- verdict: AGREE
- words: `test_state_commands.py::Revisions.test_a_change_on_ticket_a_leaves_b_valid` — a P-A advance leaves a P-B request at the carried revision `ok` with its own action; `test_backup_recipe.py::SchemaChange.test_the_old_file_stays_after_a_failed_migration` — byte-identical old file, no `upgrade` copy left, the backup exists, the old release opens and verifies, one `backups` row. Both are the modules' own rules
- part: LED-2#2
- part: LED-2#3

## Reading of PLN-3 S7a

- step: S7a
- verdict: AGREE
- words: `test_wire_plan.py::PlanGate` — no current plan / a home that moved / a lost plan / a harness plan without a pass each start nothing, the refusal code starts `plan_`, and the readiness board is still `READY`; the tick runs the real `plan_publish.dispatchable` through `wiring.plan`
- part: PLN-3#2

## Reading of E2E-1 S-E2Ea

- step: S-E2Ea
- verdict: AGREE
- words: `test_mission_e2e.py` — all 14 `GREEN_TODAY` states `ok` with `owed_by is None` twice per host variant from empty folders; `test_each_seeded_fault_is_red_for_its_own_reason` maps each fault to its state and code; `test_an_empty_profile_refuses_every_dispatch` requires `code == "check_refused"` on every refused row and no start
- part: E2E-1#1

## Reading of CFG-1 S-E2Ea

- step: S-E2Ea
- verdict: DISAGREE
- words: see DISAGREE 4: "opens `control.db` at the control version" is recorded in `state_onboard`'s reading and never compared

## Reading of PLN-1 S-E2Eb

- step: S-E2Eb
- verdict: AGREE
- words: `test_plan_home.py::Read.test_an_owner_plan_is_consumed_with_its_own_digest` — `EXISTING` with the plan's **stated** digest (`3f…`), asserted different from `digest_of(body)` and from `exact_sha(body)`, the row `VERIFIED`, the current event carrying digest and `v1`; `test_wire_plan.py::PlanGate.test_an_owner_plan_is_used_as_it_is_and_binds_the_run` starts the lane on that digest, records no plan council round, and the run's start event names it

## Reading of COU-3 S8

- step: S8
- verdict: AGREE
- words: `test_falsifier.py::RootCause.test_a_claim_without_a_falsifier_is_refused` raises `ClaimRefused` with `claim_falsifier_missing`; `Absence`/`Placeholder`/`Batch` exist; `test_council.py::Findings.test_one_bad_finding_keeps_the_good_ones_and_the_verdict` runs `council.run_case` and asserts the verdict stands, the good finding survives and the bad one is in `refused_findings` with that code, which `council._finding` → `falsifier.validate_finding` (:495) produces
- part: COU-3#1

## Reading of AUT-6 S9

- step: S9
- verdict: AGREE
- words: `test_wire_turn.py::TurnEffect.test_an_unbacked_claim_is_counted_and_not_paged` drives the shipped tick (fake host, finished session, a turn text) and asserts `effect.kind == "counted"`, `counts["flagged"] >= 1` and no `turn_` page; the backed twin is unflagged and carries no effect. Note: the count is asserted `>= 1` on the tick's turn row, not exactly `unbacked:1` on the `turn_check` event row (the report mirrors that row)
- part: AUT-6#1
- part: AUT-6#2

## Reading of OPS-1 S9

- step: S9
- verdict: AGREE
- words: `test_ops.py` — the nine verbs are in `ops.VERBS`; `ops.py init`/`reconcile` run in a subprocess over a real store and exit 0; `Next` drives every `WORK_STATES` value to one action equal to `ACTION_OF`; `Reconcile`, `Spool`, `Doctor`, `Evidence`, `RealGovernor` exist; `test_s9_property.py::Property.test_rules_hold_after_every_step` exists. d.md's own weaker-assertion note (exit 0 for `reconcile`, `ACTION_OF` instead of `next_action`) is accurate
- part: OPS-1#1
- part: OPS-1#2

## Reading of AB-1 S10

- step: S10
- verdict: AGREE
- words: `test_ab_spec.py::Policy.test_a_config_that_disables_ab_is_refused` — the CLI (`run_cli`) exits 1 with `ab_policy_disabled`, and four loosened keys each give `ab_policy_loosened`; `Comparability`, `Preregistration`, `SharedState`, `LastRuns` exist with their claims; `test_ab_verdict.py::Waivers.test_an_unwaived_not_measured_item_fails` and `DoneAsk` exist
- part: AB-1#12
- part: AB-1#13

## Reading of COU-3 S10

- step: S10
- verdict: AGREE
- words: `test_publish_gate.py::PositiveControl.test_a_park_claim_without_a_positive_control_is_refused` — a probe-only claim, this run's own permission and a hand-typed receipt each give exit 1 `publish_claim_unproven`, and the clean run publishes (`code == 0`)
- part: COU-3#2

## Reading of RUN-1 S10

- step: S10
- verdict: AGREE
- words: `test_launch_gate.py::Surfaces.test_an_enabled_surface_without_a_producer_refuses` — `surface_without_producer` naming the surface and the resolved path, the twin passes, a disabled surface needs none; `Credential.test_a_missing_credential_fails_before_launch` names only the key and the variable and the shipped CLI exits 4; `run_lease.py:373` is the caller
- part: RUN-1#1
- part: RUN-1#2

## Reading of RUN-2 S10

- step: S10
- verdict: AGREE
- words: `test_brief.py` — a 8191-character argv element is `argv_too_long` (8190 passes) and its text is not echoed; a 200-line brief reads back with `interface_freeze.canonical_hash` as its digest; CRLF/LF/BOM one digest; one changed byte is `brief_digest_mismatch`; two same-named sessions get distinct relay ids; `Batch`/shell refusal in `Wrapper`
- part: RUN-2#1
- part: RUN-2#2
- part: RUN-2#3
- part: RUN-2#4
- part: RUN-2#5

## Reading of RUN-3 S10

- step: S10
- verdict: AGREE
- words: `test_publish_gate.py::Gate.test_a_seeded_failed_run_publishes_nothing` — exit 1 `publish_gate_failed`, `publish False`, no credential, nothing written; the twin writes `publish.json` with the artifact's sha/bytes and main's config commit; `Credential.test_a_pr_branch_pipeline_gets_no_publish_credential` and `::test_a_doctored_pr_head_config_is_refused` exist
- part: RUN-3#1

## Reading of STO-2 S10

- step: S10
- verdict: AGREE
- words: `test_run_lease.py::Launcher.test_two_runs_at_once_through_the_launcher` — two real launcher processes, the second `EXIT_REFUSED`/`LEASE_HELD`/`started:false`, no marker, and the store's own `acquire` also `LEASE_HELD`; `test_a_targeted_run_is_refused_while_a_full_run_holds_the_tree` keeps the scope at the tree and `--scope` exits 2; `Record.test_a_reused_number_does_not_hold_the_lease`, `Overdue.test_a_lease_past_its_end_yields_a_page_row` exist
- part: STO-2#1
- part: STO-2#3
- part: STO-2#4
- part: STO-2#5
- part: STO-2#6
- part: STO-2#7

## Reading of PLN-1 S-PLN

- step: S-PLN
- verdict: AGREE
- words: `test_plan_home.py::Read.test_an_owner_plan_is_consumed_with_its_own_digest` (stated digest, not recomputed; row `VERIFIED`; current event digest + `v1`), `::test_the_ledger_holds_a_locator_and_a_digest_only`, `::test_an_unattributed_plan_is_refused_where_authors_are_named`; `test_gov_planner.py::Installed` and `Passes` drive the real governor seam (`publishing()` project, publish through the tick)

## Reading of PLN-2 S-PLN

- step: S-PLN
- verdict: AGREE
- words: `test_plan_home.py::Read.test_a_planless_home_is_a_draft_request` — `DRAFT` with the draft request, `round_binds`, the base version, no plan row and one `draft` event; `::test_a_second_tick_on_the_same_empty_home_is_one_event`, `::test_a_refused_read_drafts_nothing`; `test_gov_planner.py::Passes::test_a_ticket_without_a_plan_is_dispatched_after_a_pass` and `::Others::test_a_projects_config_that_forbids_publishing_pages_the_owner`

## Reading of PLN-3 S-PLN

- step: S-PLN
- verdict: AGREE
- words: `test_plan_publish.py::Publish.test_a_home_that_moved_since_the_plan_was_made_is_conflict` — `CONFLICT`, nothing sent, no plan row, no remote-write intent, the owner's text untouched; `::test_a_base_version_that_is_no_longer_the_home_is_conflict` (the home unchanged), `::test_a_b_a_makes_a_current_again`, `Dispatch` (`not dispatchable` without a current event or a pass), `Readback` (no locator → not published), `Cli::test_a_publish_through_the_shipped_entry_point_exits_zero`
- part: PLN-3#3

## Reading of PLN-4 S-PLN

- step: S-PLN
- verdict: AGREE
- words: `test_gov_mint.py::Minted.test_the_governors_assignment_verifies_through_the_runner` — a real tick writes the text and the key, and `runner.py verify-assignment` in a subprocess accepts it (ticket, lane, run id, plan digest) with one `assignment_start` and one `assignment_mint` event; `test_assignment.py` `Mint`/`Verify`/`Use`/`Unmanaged` and `runner/tests/test_verify_assignment.py::Managed` carry the forged/expired/older/replay refusals

## Reading of TRK-1 S-PLN

- step: S-PLN
- verdict: AGREE
- words: `test_readiness.py::Board.test_a_cycle_blocks_members_and_hangers` — the cycle's members are `blocked` with reason `cycle` and only the selected non-member is ready; `::test_a_hanger_names_the_cycle_it_hangs_on` asserts `A-1 -> A-2 -> A-1`; `::test_an_unreadable_blocker_blocks_its_dependent`, `Pagination` (every page read, two reads agree, a repeated page is a fault), `Cli::test_the_entry_point_as_it_ships`, `test_fake_adapters` `Board`/`Cycle` and `test_contract_suite` exist. d.md's note (no test drives `wiring.readiness_verdict`) is accurate
- part: TRK-1#1
- part: TRK-1#2
- part: TRK-1#3

