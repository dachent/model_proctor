# S1b step plan: sweeper, scan engine and launch locks

Step `S1b` of the harness v3 build (plan 4.3 row S1b; scope
`docs/g0/scopes/S1b.md`). Branch `step/S1b` cut from `integration/s1`
(`7630c08`). Depends on S1a's `core/paths.py`, `core/outbound_scan.py` and
`scripts/lock_release.py`; none of them is re-implemented here.

## Lane split (5 lanes, as the plan fixes)

| Lane | Work package | Owns |
|---|---|---|
| A | One scan engine: pattern sets, the reviewed allowlist, findings that carry no secret text, file/tree scan with found/read/failed counts, the `data_policy` validation, the engine scanner behind `outbound_scan` | STO-4 (scanner leg), STO-6, STO-7 (5.1 SoT I14/Q3 row) |
| B | Incident store and the transcript/env entry point: open on a hit, lane blocked, custody blocked, close only with an owner record | STO-4 (row 34), 5.1 Neon R24 row (incident clause) |
| C | Sweeper with class caps, TTL, lease and `\\?\` long paths, and the quota/floor decisions (governor write refused at write; one-tick dispatch pause) | STO-1, GOV-6 (5.1 R9 row) |
| D | No-write dry-run sandbox | STO-1 (dry-run leg) |
| E | `versions.lock.json`, the launch preflight, and the pinned Superpowers child-home seeding | RUN-1 (5.1 R115 row), RUN-4 (5.1 R031-R037 row) |

The three 08 must-fix items of STO-4 (credential home seeding, the detach
spec's child env, the verifier's inherited environment) and the two carried S1a
findings plus the STO-1 routing are delivered inside the lane whose file they
touch: B owns `delegate.py`'s home seeding, the detach spec is B and A
together (B the refusal, A the engine), C owns the resolver fixes' call sites,
E owns the verifier environment's allowlist decision.

## New file paths

| Path | What | Lane |
|---|---|---|
| `core/scan_engine.py` | the one engine: `PATTERN_SETS`, builtin allowlist, `Finding` (rule/line/column/length, never the text), `scan_text`, `scan_file`, `scan_tree` with found/read/failed, `scan_env`, `EngineScanner` (the `outbound_scan` protocol), `validate_policy` | A |
| `core/incidents.py` | incident store under the state root (`incidents.json`): open, lane blocked, custody blocked, owner close with a record, `scan_transcript` entry point | B |
| `core/sweeper.py` | caps, TTL, leases, protected paths, `\\?\` removal, usage measurement, plan/apply and the report | C |
| `core/quota.py` | class caps, governor write refusal, one-tick dispatch decision on injected free space and class usage, the 50 GB floor | C |
| `core/sandbox.py` | the dry-run sandbox root and the no-remote-write guard | D |
| `core/preflight.py` | `versions.lock.json` load/check/refuse, the read-only component probes, CLI (exit 4 on a mismatch) | E |
| `core/skill_pins.py` | the pin table from the lock, per-role seeding into a child home with source hashes verified | E |
| `versions.lock.json` | Kimi Code, Superpowers, gitleaks, Python: version, licence, sha256 where one exists | E |
| `core/tests/test_scan_engine.py` | A | A |
| `core/tests/test_data_policy.py` | A | A |
| `core/tests/test_incidents.py` | B | B |
| `core/tests/test_sweeper.py` | C | C |
| `core/tests/test_quota.py` | C | C |
| `core/tests/test_sandbox.py` | D | D |
| `core/tests/test_preflight.py` | E | E |
| `core/tests/test_skill_pins.py` | E | E |

Changed existing files (scope's list, plus the two files the brief allows for
the carried S1a findings): `core/paths.py` (`roots_table` narrowing for the
agent role, `_ads_suffix` on a colon in a middle component, `resolve_scratch`
for the dispatch scratch class), `core/outbound_scan.py` (the engine seam),
`harnesses/kimi-code/delegate/delegate.py` (home seeding, detach spec, scratch
routing, skill pins), `harnesses/kimi-code/runner/runner.py` (the verifier
environment allowlist), `scripts/install.py` (the lock and the pin modules
installed flat; `--seed-home`), `core/tests/test_paths.py` and
`harnesses/kimi-code/delegate/tests/test_delegate.py` and
`harnesses/kimi-code/runner/tests/test_m1_lite.py` (new tests; one existing
delegate assertion that encoded the credential-seeding defect is corrected),
`docs/steps/S1a.md` (the PARTIAL table), `docs/baseline/baseline.json` and
`docs/baseline/TEST_BASELINE.md` (tests were added).

## Acceptance item -> test

| Acceptance item (scope "Done when" / plan row / 5.1 row) | Test |
|---|---|
| STO-4 row 34: a synthetic key in the host transcript opens an incident, custody is blocked, and the lane whose output holds it stays blocked until the owner closes it with a record | `test_incidents.IncidentLifecycleTest.test_a_key_in_a_transcript_opens_an_incident`, `test_the_lane_holding_it_is_blocked`, `test_a_sibling_lane_is_not_blocked`, `test_custody_for_the_blocked_lane_is_refused`, `test_still_blocked_until_the_owner_record`, `test_an_owner_record_closes_it_and_the_lane_runs_again`, `test_a_second_close_is_refused` |
| STO-4 row 34 / 5.1 Neon R24: a ticket key or another known false pattern opens no incident | `test_incidents.FalsePatternTest.test_a_ticket_key_opens_no_incident`, `test_a_sha256_and_a_uuid_open_no_incident`, `test_a_clean_transcript_opens_nothing` |
| STO-4 row 34: the incident record carries no secret | `test_incidents.IncidentLifecycleTest.test_the_record_holds_no_secret_text`; `test_scan_engine.DetectionTest.test_a_finding_never_carries_the_matched_text` |
| STO-4 (08 must-fix 1): operator credentials are not copied into a child home | `test_delegate.TestCredentialSeed.test_credentials_are_not_copied`, `test_the_seed_records_that_credentials_were_left_out`; the corrected `test_delegate.TestHomeIsolation.test_isolated_seeded_home` |
| STO-4 (08 must-fix 2): the child env is scanned before `detach_spec.json` is written; a hit refuses the dispatch and nothing is written | `test_delegate.TestDetachSpecEnv.test_a_secret_in_the_child_env_refuses_the_detached_dispatch`, `test_the_spec_is_never_written_with_a_secret`, `test_a_clean_env_writes_the_spec` |
| STO-4 (08 must-fix 3): the verifier env is an allowlist, not `os.environ` minus two variables | `test_m1_lite.A05bVerifierEnvAllowlist.test_an_inherited_variable_does_not_reach_the_verifier`, `test_the_path_and_systemroot_do_reach_it`, `test_pythonstartup_and_pythonoptimize_are_still_absent` |
| STO-4 (08 must-fix 3): STO-4 also covers the transcript and env scanners through one engine | `test_scan_engine.EnvScanTest.test_a_value_key_names_the_variable_not_the_value`, `test_scan_tree_counts_found_read_failed` |
| STO-6/STO-7 (5.1 SoT I14/Q3): an outbound write blocked under a `data_policy` that fails closed, passed under one that permits it | `test_data_policy.PolicyPairTest.test_fail_closed_policy_blocks`, `test_permitting_policy_passes_the_clean_twin` |
| STO-7: a config naming an unwired scan is refused; an invalid policy is refused | `test_data_policy.ValidationTest.test_an_unwired_scan_is_refused`, `test_a_missing_scan_is_refused`, `test_an_unknown_key_is_refused`, `test_a_bad_allow_pattern_is_refused`, `test_a_valid_policy_is_accepted` |
| STO-6: an engine failure or a partial file scan fails closed whatever the policy says | `test_data_policy.FailureTest.test_an_engine_error_refuses_under_a_permitting_policy`, `test_a_partial_file_scan_refuses_whatever_the_policy_says`; an unreadable *file* is `test_scan_engine.FileScanTest.test_one_unreadable_file_fails_the_scan_with_counts` and `test_a_missing_file_is_a_failure_not_a_clean_scan`, and blocks custody in `test_incidents.CustodyScanTest.test_an_unreadable_transcript_blocks_custody_without_an_incident` |
| STO-1 (S1b cell): a governor write over a class quota is refused at write | `test_quota.GovernorWriteTest.test_a_custody_run_over_its_cap_is_refused`, `test_under_the_cap_is_allowed`, `test_the_total_cap_is_refused_too` |
| STO-1, GOV-6 (5.1 R9 row): an agent-written class over quota pauses dispatch within one tick | `test_quota.TickTest.test_an_over_quota_class_pauses_in_one_tick`, `test_the_pause_ends_that_class_lease`, `test_under_the_caps_dispatch_continues` |
| GOV-6 (5.1 R9 row): injected free space below the 50 GB floor pauses dispatch in one tick | `test_quota.TickTest.test_free_space_below_the_floor_pauses_in_one_tick`, `test_the_floor_is_inclusive`, `test_the_disk_term_recovers_with_the_reading` |
| STO-1 (S1b cell): long-path entry fails the sweep (it is swept, and one that cannot be removed fails the sweep with a count) | `test_sweeper.LongPathTest.test_a_path_beyond_max_path_is_swept`, `test_an_undeletable_long_path_fails_the_sweep_with_a_count`, `test_sweeper.ReportShapeTest.test_long_path_helper_adds_the_prefix_once` |
| STO-1 (S1b cell): class caps and TTL; protected paths are never swept | `test_sweeper.CapTest.test_a_root_over_its_cap_is_brought_under_it_oldest_first`, `test_an_expired_lease_is_swept_and_a_live_one_kept`, `test_a_young_entry_within_ttl_is_kept`, `test_a_protected_path_is_never_removed` |
| STO-1 (S1b cell): dry-run replays make no remote write | `test_sandbox.DryRunTest.test_a_remote_write_is_refused_before_the_adapter_runs`, `test_a_dry_run_records_no_remote_write`, `test_a_dry_run_writes_only_under_the_sandbox_root`, `test_a_target_outside_the_sandbox_is_refused`; `test_sandbox.SandboxTest.test_a_traversal_is_refused`, `test_an_absolute_part_is_refused` |
| RUN-1 / R115 (5.1 row): a lock mismatch refuses launch | `test_preflight.CheckTest.test_a_version_mismatch_refuses_naming_the_component`, `test_a_hash_mismatch_refuses`, `test_a_missing_component_refuses`, `test_an_unreadable_component_refuses`, `test_a_matching_pair_passes`; `test_the_shipped_lock_names_the_four_components` |
| RUN-1 / R115: the CLI exits non-zero on a mismatch | `test_preflight.CliTest.test_cli_refuses_on_a_mismatch`, `test_cli_passes_on_a_match` |
| RUN-4 (5.1 R031-R037): pinned skills are seeded in the child home per role | `test_skill_pins.SeedTest.test_the_worker_home_gets_the_worker_pins`, `test_the_verifier_home_gets_the_verifier_pins`, `test_an_unknown_role_is_refused`, `test_a_drifted_source_is_refused_and_nothing_is_copied`, `test_a_missing_skill_source_is_refused`, `test_a_second_seed_replaces_the_pinned_set`, `test_the_seed_record_names_the_source_hashes`; `test_delegate.TestSkillPins.test_a_child_home_is_seeded_with_the_worker_pins`, `test_a_drifted_source_stops_the_home`, `test_the_source_is_derived_from_the_skills_root` |
| Carried S1a: `roots_table` may not widen the agent role | `test_paths.PathResolveTest.test_roots_table_cannot_widen_a_governor_root`, `test_roots_table_cannot_widen_the_global_roots`, `test_roots_table_still_moves_the_ephemeral_classes` |
| Carried S1a: a colon in a middle path component raises `ads_path`, not `IndexError` | `test_paths.PathResolveTest.test_a_colon_in_a_middle_component_is_ads_path`, `test_a_trailing_colon_is_ads_path` |
| Carried S1a: STO-1 routing of the delegate and runner dispatch scratch | `test_paths.RoutingTest.test_delegate_scratch_is_resolved_through_paths`, `test_the_runner_scratch_is_resolved`, and the updated PARTIAL table in `docs/steps/S1a.md` |

## What stays unrouted (STO-1, stated rather than implied)

The runner's state dir, receipts and sealed verifier payloads stay outside a
declared storage class: plan 3.5 moves runner-written receipts to the governor
(LED-3) and their state onto `control.db` in S2, so routing them now would
declare a class the storage contract does not have. `loopctl` state is S2's
(`control.db`). `seat_override.py` and `pilot.py` hard-coded roots have no
owner yet (S1a's report, item 4). Each is listed in the PARTIAL table.

## Round 3 (lead review): what changed, and the PARTIAL rows

Each fix has a test that failed before it; no existing test was weakened.

| Finding | Fix | Test |
|---|---|---|
| B1 the sweeper followed junctions and deleted a sibling folder's files | `sweeper.is_reparse_point` (junction and symlink, not `os.path.islink`), `_remove_tree` removes the link it is, `usage_bytes` never descends through one | `test_sweeper.ReparsePointTest.test_a_junction_entry_is_removed_as_a_link_and_its_target_survives`, `test_usage_does_not_count_through_a_junction`, `test_a_junction_never_followed_outranks_the_old_walk` (real `_winapi.CreateJunction` fixtures) |
| B2 `detach_spec.json` persisted the child env; `KIMI_API_KEY=<random>` passed the prefix rules | the spec carries only a non-secret, allowlisted subset by name; a credential-shaped *name* or a *value* the engine recognises refuses the detached dispatch, and nothing is written | `test_delegate.TestDetachSpecEnv.test_a_credential_shaped_name_is_never_persisted`, `test_a_secret_value_under_a_harmless_name_is_not_persisted`, `test_the_spec_carries_only_writable_names` |
| B3 an unreadable or corrupt `incidents.json` read as "no incidents" | `StoreUnreadable`; a missing store is the only empty case; `lane_blocked` is true, `require_lane`/`require_custody` refuse with the reason | `test_incidents.StoreFailClosedTest.test_a_corrupt_store_keeps_the_lane_blocked`, `test_a_wrong_shape_store_keeps_the_lane_blocked`, `test_a_missing_store_is_empty_and_blocks_nothing` |
| B4 `roots_table` still moved ephemeral classes for the agent | `paths.table_for`: the agent role ignores `roots_table` entirely; governor/owner keep it | `test_paths.CarriedFixesTest.test_the_agents_review_repro_is_refused`, `test_roots_table_does_not_move_an_ephemeral_class_for_the_agent`; the agent-side tests now use the fixed roots |
| I5 the sweeper would sweep any folder; a cap decision was made on a partial measurement | `assert_sweepable` (declared class root only; refuses a drive root, the profile, a cloud folder, a folder containing a declared root) and `cap_skipped: measure_failures` | `test_sweeper.RootGuardTest.*`, `test_sweeper.PartialMeasurementTest.test_a_measure_failure_skips_the_cap_decision_and_says_so` |
| I6 a file over 8 MiB was read truncated and reported clean | whole-file scan in line-aligned blocks, no size cap | `test_scan_engine.LargeFileTest.*` (9 MiB, a 5 MiB single line, a key at the very end) |
| I7 the owner close was a caller-supplied role and an unverified source id | the record must name the incident, the source id must be a channel id, and the close records `channel: "possible"` | `test_incidents.IncidentLifecycleTest.test_a_record_that_does_not_name_the_incident_is_refused`, `test_the_source_id_cannot_be_the_incident_id`, `test_an_owner_record_closes_it_and_the_lane_runs_again` |
| I8 unwired pieces | the Superpowers path comes from one place (`skill_pins.plugin_root`); the install.py claim is removed; the rest is marked PARTIAL below | `test_preflight.ShippedLockTest.*`, the lane report |
| Nits | allow patterns/markers bounded; `scan_transcript` validates the policy; `resolve_scratch` refuses a root containing a protected root; `--child-home` routed; the skill pin hashes the whole tree; `remote_writes()` is derived from the record; `Sandbox.path` uses realpath; quota refuses a missing reading | see the files named in the test table above and `test_quota.TickTest.test_a_missing_reading_pauses_instead_of_counting_zero`, `test_a_none_free_space_pauses_instead_of_raising`, `test_sandbox.RealPathTest.*`, `test_skill_pins.SeedTest.test_a_changed_body_file_is_caught_by_the_tree_hash` |

**PARTIAL, stated rather than claimed as wired:** the scan engine's callers
(`incidents.scan_transcript`, `require_lane`, `require_custody`), `outbound_scan.require_allowed`
and `core/preflight.py` have no production caller yet — the state service and
adapters are S2, the lane gate is S7a's governor, the launcher is S10. The
verifier pin set is seeded (module test) but no production path creates a
verifier child home yet. RUN-4's "invocation observed in a real child home" is
the 3.8 deferred live row. The incident close channel is `possible` (one login,
plan 3.1), never a refusal.


## Method

Tests first: every row above is written and run against the unmodified tree
(red), then the module lands. The capacity, incident and sweep fixtures live in
temporary directories only; no real incident is opened, no real folder is
swept, and no pinned skill is written outside a temporary child home. Baseline
counts rise; no test, gate or CI check is weakened, skipped or deleted.
