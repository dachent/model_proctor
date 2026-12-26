# Independent second reading: second-holes7

One row per judgement: the id, the step, the reader's own words, and the registry part each placed test stands at. Written by the lane's script from the reader's table; anything of the machine it was read on is removed.

## Reading of AUT-1 S2

- step: S2
- verdict: AGREE
- words: `test_gov_at_receipts.py:211 Green` runs `governor.run_tick()` and asserts one issued receipt with its tree, `issued_by`, `assignment_id`, the `base` event and the hold released **in the same tick**; `:370 Red` lands a red tree and asserts `hold_eval.at_green` false and the hold still active next tick. `gov/hold_eval.py:61-97` (`at_green`) reads the tree from `at_receipts.landed` and the `receipts` row; delete that branch and Green is red (an unmet hold) or Red is red (a release on no pass). Correction: the row also cites `test_gov_holds.py:51::test_one_tick_releases_and_lead_work_still_runs`, which never runs a tick — its body calls `hold_eval.evaluate` directly (`:64`); the through-the-tick claim rests on the at_receipts pair, which holds it.
- part: AUT-1#4

## Reading of AUT-2 S2

- step: S2
- verdict: AGREE
- words: `test_ops_b_owner_channel.py:129` (GO after the placing line) and `:158` (a stranger's GO relayed, nothing released) both go through `self.tick(governor)`; the first asserts the hold released with a `jira:comment:` source, the second a relayed event and the hold still held. `gov/owner_channel.py:750-757` records and **activates** the grant (`register.record_grant` then `activate_grant`), called from `gov/tick.py:509` (`owner_channel.stage`); delete the pair and no GO releases anything — test 2 red. `:289` (shared account writes one answer) is the same stage.
- part: AUT-2#1

## Reading of LED-2 S2

- step: S2
- verdict: AGREE
- words: `test_gov_lane_order.py:162` deletes the session, ticks, and asserts the new session's prompt names the resume pack's hash, the pack file exists with that sha256, and `state_commands` then checks a request against it. `gov/lane_order.py:612` calls `pack()` at a resumed start, `:389` is `resume.build`; the start reaches it through `dispatch._first_prompt` → `lane_order.text` (`dispatch.py:1498`). Delete the `pack` call and `order["resume"]` is absent: the prompt has no file and no hash — red at `assertIn(issued, text)`.

## Reading of LED-3 S2

- step: S2
- verdict: AGREE
- words: `test_gov_item_receipts.py:218` runs `governor.run_tick()` and asserts two issue rows with the item's `artifact_hash`, `receipt_store.validate(row, TREE)`, and a second tick that issues none and covers both. `gov/closing.py:226` is the shipped `item_receipts.issue` call, reached from `closing._state`; delete it and the bar's `items_for` never has a receipt — `assertTrue(all(one["receipt"] ...))` red.

## Reading of CTL-7 S4

- step: S4
- verdict: AGREE
- words: `test_gov_standing.py:182 PerBase::test_two_bases_in_one_tick_one_starts_one_refuses` ticks one governor with two bases: the healthy target starts, the conflicting base is refused with `rules_conflict`, exactly one page, and the second tick pages no more. `gov/dispatch.py:1130` calls `standing_rules.refuse`, which reads the base's register; `standing_rules.py:145-148` raises `rules_conflict` from `rule_conflicts`. Delete the conflict check and the refused base starts — red at `started == ["t-1"]`.
- part: CTL-7#1

## Reading of MRG-4 S4

- step: S4
- verdict: AGREE
- words: the mechanism is drift: `gov/bar_hook.py:177-179` (`drift()` → `Reader.tick`) is called inside `Hook.tick` (`:237`), and `gov/tick.py:781` builds that hook — so a governor tick reads settings on the interval, pages and revokes. `test_bar_drift.py:81 Schedule`, `:107 Retry`, `:152 Page`, `:195 Revoke` are module tests of the same `Reader` (cadence, 429 back-off, one page, the two revoke reasons); `test_gov_bar_real.py:305::test_our_approval_on_a_now_red_head_is_revoked` drives `hook.tick()` twice and asserts our approval is gone and `stale_revoked == ["revoked"]`. Drop the `drift(...)` call from `Hook.tick` and that node is red. Note: only the revoke node goes through the hook; the four drift nodes are module-level and pin the rules, not the wiring.
- part: MRG-4#1
- part: MRG-4#2

## Reading of GOV-6 S1b

- step: S1b
- verdict: AGREE, with one overclaim
- words: `test_wire_rules.py:18 WriteCap::test_a_backup_over_its_class_cap_is_refused_and_pages` sets `quota.CLASS_CAPS["custody_total"] = 1`, ticks, and asserts `report.backup["state"] == "refused"`, the cap named, and no file in the backups folder; the twin (`:30`) asserts a backup under the cap is taken. `gov/tick.py:856` is `quota.require_write("custody_total", …)` before `backups.hour`; delete it and the first test's backup is written — red. The node's "and pages" half is not asserted: a page comes only from the overdue condition (`tick.py:873-885`) and a fresh fixture is not overdue.
- part: GOV-6#7

## Reading of CTL-1 S4

- step: S4
- verdict: AGREE
- words: `core/reviewed_violation.py` and `core/tests/test_reviewed_violation.py` exist; the test drives the module's own check function (what `--check` runs) over temp folders — a covered control with no record is refused (`:87`), a whole-family row covers its controls (`:111`), a reviewer-less or wrong-seed record is a shape refusal (`:128`, `:133`). `.github/workflows/ci.yml:148-152` runs `python core/reviewed_violation.py --check` over `docs/controls/reviewed/`. Delete the "no record → refused" rule and `:87` is red.
- part: CTL-1#5

## Reading of GOV-2 S7a

- step: S7a
- verdict: AGREE
- words: `test_gov_liveness.py:62 Artifact` drives the shipped `dispatch.ask_done` (`gov/dispatch.py:143`): with no branch, and with a branch but no PR, it is refused `ADAPTER_UNKNOWN`; with an open PR at the verified sha the ask opens with `pr == 1`. The read is `dispatch.complete_lane` (`:182-215`): `read_head` at the verified sha, a `list_prs` hit on the branch **and** the sha, `pr_state` not moved. Drop the head/PR read and the first two refusals pass — red.
- part: GOV-2#1

## Reading of CFG-2 S-E2Eb

- step: S-E2Eb
- verdict: AGREE
- words: `test_gov_settings_gate.py` is tick-driven: `Reading::test_an_unreadable_mandatory_setting_refuses_the_dispatch` makes `read_settings("main")` refuse and asserts `started == []`, `settings.state == "refused"` with the ref and the setting named, and the target's refusal carrying that code; `::test_a_reading_about_the_tracker_refuses_too` does the same for `done_statuses`; `Twin::test_a_readable_project_starts_the_lane` starts `t-1`. `gov/dispatch.py:1110` calls `wiring.settings_gate`; delete it and the unreadable project starts — red.
- part: CFG-2#3

## Reading of CFG-2 S-PLN, S5

- step: S-PLN, S5
- verdict: AGREE
- words: `test_bar_b.py:379 Override`: the first and third tick (`self.tick(host)`) and assert `necessity == "owner_override"` with `override == ["owner-acct"]` and `"governor_required"` with `[]`; the second runs the shipped `cli.main(["check", "--scene", …])` and reads the same fields from its JSON. `bar/bar_evaluator.py:77-99` declares `Verdict.override`, `:327-331` fills it from the counted accounts minus the governor's; `gov/bar_hook.py:628` keeps it on the entry; `bar/cli.py:81` prints it. Delete the `override = tuple(...)` line and the first two nodes are red.
- part: CFG-2#2

## Reading of MRG-1 S5

- step: S5
- verdict: AGREE
- words: `test_bar_b.py:153` and `:164` tick over a PR whose diff touches `scripts/scope_gate.sh` / `.github/workflows/ci.yml` and assert `pipeline_edit` in the codes, not approved, no writes; `Merged::test_a_merge_at_another_head_pages_once` (`:286`) ticks the hook twice and asserts one `merged_head_differs` page even though a merged PR is not re-listed. `bar/decision.py:187-210` (`_pipeline_edit`) reads `stock.called()` from the base's own inventory; `gov/bar_hook.py:566-571` pages the merged head. Delete either and its node is red.
- part: MRG-1#1

## Reading of MRG-2 S5

- step: S5
- verdict: AGREE
- words: `test_bar_b.py:180 MissingJob` copies this repository's own `docs/ab/manifest.json`, `.bvh/prepush.json` and both workflow files into a temp tree, drops the "Pinned check" job, and drives the shipped `cli.main(["prepush", "--root", …, "--paths", …])`: exit 1 with `manifest_missing_job` naming `pinned`; the twin over the real files is exit 0. `bar/cli.py:168-174` is the `one.uncovered()` loop; delete it and the push passes — red.
- part: MRG-2#1
- part: MRG-2#2

## Reading of MRG-5 S5

- step: S5
- verdict: AGREE
- words: `test_bar_b.py` `Admission` (`:314`) builds a PR into `main` and a complete A/B record, then ticks: no verdict → `verdict_missing`, FAIL → `verdict_failed`, PASS on the head's tree → approved with exactly one write, a head of another branch → `source_not_registered`. `gov/bar_hook.py:598-604` takes the `_expect_tree` branch and calls `admission.check(read, judged, …)`; remove the branch and the four assertions fall to the ordinary bar verdict — red.
- part: MRG-5#3

## Reading of AUT-2 S6

- step: S6
- verdict: AGREE
- words: `test_gov_scope_gate.py:245` (the pinned text lets the item start), `:253` (a document that moved stops it with `SCOPE_CHANGED`, the scope id as subject, one page), `:279` (a target of another repository is not judged by the pin) — all through `self.tick(governor)`. `gov/scope_gate.py:161-180` reads the scope text at the base and asks `register.scope_approved` (`:170`); `gov/dispatch.py:1143` calls `scope_gate.check` before a slot. Delete the `scope_approved` ask and the moved document starts — `:253` red.
- part: AUT-2#2

## Reading of AUT-3 S6

- step: S6
- verdict: AGREE
- words: `test_gov_scope_gate.py:173 Directive` (a directive not written back stops the start with `DIRECTIVE_UNWRITTEN`, one page, and its twin starts after `mark_directive_written_back`), `:199/:211 Go` (`GO_UNTRACKED` for a word in the ticket's text; a register-backed, written-back Go starts), `:228 Hold` (`GO_HELD`, one page, no session opened) — all through the tick. The rules are `closure_scope`'s, asked in the same `scope_gate.check` call at `dispatch.py:1143`; remove either refusal and its node's `started == []` fails.
- part: AUT-3#1
- part: AUT-3#2

## Reading of AUT-4 S6

- step: S6
- verdict: AGREE
- words: `test_bar_b.py:588` (a path outside the ticket's ruled scope → `scope_outside`, not approved, no write), `:597` (a path inside → approved, `scope["ticket"]` named), `:606` (no ruling → not judged), through `self.tick_scope()` i.e. the hook the tick builds; `gov/bar_hook.py:519` calls `closure_scope.dispatch_verdict` with the PR's own changed paths and `SCOPE_RULING_MISSING` mapped to "not judged". The other half — the scope from the ruling, never the plan — is `ScopeText` (`:245-288`). Delete the bar's scope ask and `:588` approves a T3 path — red.
- part: AUT-4#2

## Reading of COU-1 S8

- step: S8
- verdict: AGREE
- words: `test_bar_b.py:496` gives the project a row `{"tier": "T3", "pattern": "^vendor/"}` and ticks: `tier_retiered` in the codes, not approved, no POST; `:507` the same change without the row is approved. `bar/bar_evaluator.py:421-426` reads `tier_module.path_classes(cfg.get("path_classes"))` and `:146` passes `classes=` into `tier.merge`; drop the argument and the vendor change stays T1 — `:496` red.

## Reading of CTL-7 S9

- step: S9
- verdict: DISAGREE
- words: the cited pair does not carry the red proof. `test_wire_turn.py:96` is tick-driven, but its fixture (`GovCase`/`gov_kit`) seeds **no** standing register, so `standing_rules.languages_of` returns the default `("en",)` (`standing_rules.py:52`, `:483-490`) — identical to `render_turn`'s own default, so deleting `languages=` at `gov/turns.py:167-170` leaves that node green. `test_standing_rules.py:28` is module-level (`check_turn` on two texts) and never touches the governor, so it is green too. The node that is red for this wiring is `test_gov_standing.py:259::Languages::test_the_project_languages_are_the_turn_policy` (a German turn not halted because the base's register says "en, de"); it is cited on the GOV-5 row, not here. The rule itself (a foreign turn halts and counts a model fault) is shown — the wiring's red is not.

## Reading of GOV-5 S9

- step: S9
- verdict: AGREE
- words: `test_gov_standing.py:266` reads `report.standing["bases"][BASE_OK]["canary"]` from a tick and asserts it is the register's own text at that base ("STANDING RULES", its rule line, `LANGUAGE: en, de only`) and not this repository's `AGENTS.md`; `:259` asserts a German turn is not halted because the base's register allows it (the red for `languages_of` in `turns.py`); `test_standing_rules.py:93` reads the canary from a register and names its rule. `gov/tick.py` `report.standing` is filled by the same `standing_rules` read the start uses.
- part: GOV-5#6

## Reading of CFG-2 S-PLN

- step: S-PLN
- verdict: AGREE
- words: the same seam as row 10: `test_gov_settings_gate.py` ticks a governor whose `main` reading is unreadable and asserts the target is undispatched with the setting, reason and ref named plus the page; `gov/dispatch.py:1110` is the `wiring.settings_gate` call. The row's own words ("the dispatch seam this row said was untested") are exactly what this file adds.
- part: CFG-2#4

## Reading of MRG-4 S-PLN

- step: S-PLN
- verdict: AGREE, with one limit
- words: `test_settings_preflight.py:302::Mandatory::test_one_failed_read_does_not_stop_dispatch` drives `settings_preflight.refuse_or_run` with one failing read and asserts `report.ok`, `tries[MAIN] == 2` and one wait — the retry rule itself; delete the retry and this is red. Limit: the governor's own call passes `tries=1, wait=0.0` (`gov/wiring.py:206`), so the retry shown is the preflight's, not the tick's; the row already says the named `Release::test_dispatch_returns_with_the_first_good_read` does not exist. The dispatch seam beside it is row 10's file.
- part: MRG-4#4

## Reading of LED-6 S2, S11-inc

- step: S2, S11-inc
- verdict: AGREE, one wording
- words: `gov/tick.py:1440` calls `owner_input.capture(trace, sid, log_path, at=stamp, final=True)` inside `end_session`, which the tick's session-end stage runs (not "each tick": at each close). `core/tests/test_owner_count.py` hands the real `owner_input.capture` to the count (`:174, :285, :309, :344, :364`); `test_owner_coverage.py:92 Count` carries the rules (prompt+message once, an injection is not owner input, the same id with other text unattributed). Delete the capture and the count has nothing to attribute — red at `owner_ids`.
- part: LED-6#1

## Reading of LED-6 S2, S11-inc

- step: S2, S11-inc
- verdict: AGREE, with one limit
- words: `test_owner_coverage.py:536::PlanNames::test_the_plan_recorded_uncovered_ids_are_marked` gives `owner_coverage.check` a record whose `recorded_uncovered` names an id and asserts the id is marked `recorded` and the summary says "plan's recorded uncovered list". `owner_coverage.check` is the shipped reader (`core/owner_count.py:1808 check_all` inside `close_session`). Limit: the record is the test's own data — the marking is shown, the record's production is not.
- part: LED-6#4

## Reading of RUN-5 S1b

- step: S1b
- verdict: AGREE
- words: `test_launch_gate.py` runs the shipped `launch_gate.py` as a subprocess (`cli()` at `:48`, `subprocess.run` of the module) and asserts `preflight_refused` for a missing "superpowers" lock entry, for a second mismatch, and for a lock that cannot be read, with the clean twin exiting 0; `launch_gate.py:271` is `preflight.check(lock_data, readings)` and `:243` `require_launch`. Delete the preflight ask and the first three exits are 0 — red.
- part: RUN-1#3

## Reading of STO-1 S1a, S1b, S7a

- step: S1a, S1b, S7a
- verdict: AGREE
- words: the same node as row 7: `test_wire_rules.py:18` ticks with `custody_total = 1` and asserts the backup is refused, the class named and nothing written; `gov/tick.py:856` asks `quota.require_write` before `backups.hour`. `core/tests/test_quota.py::GovernorWriteTest` carries the class-cap rules themselves. Delete the ask and the over-cap backup lands — red.
- part: STO-1#10

## Reading of STO-1 S1a, S1b, S7a

- step: S1a, S1b, S7a
- verdict: AGREE
- words: `test_gov_caps.py:39 Pause` is the decision object (`caps.pause`: floor, class quota, no reading), but the row's claim "the dispatch is paused, not only the decision object" is carried by `test_gov_accept.py:426 Guards::test_the_pause_guard` — the dispatch stage over an over-floor reading answers `state == "paused"`, `started == []`, `disk_floor`, and no host session — and by `test_gov_join.py:341 K4CapAfterStart` through the tick (three starts, then none while the cap is passed). Remove the pause guard and over-floor work starts — red.
- part: STO-1#11

## Reading of STO-1 S1a, S1b, S7a

- step: S1a, S1b, S7a
- verdict: AGREE
- words: `core/tests/test_paths.py:254::DirectWriteProbeTest::test_every_root_recorded` makes a real write attempt against every root in `_WRITE_ROOT_KEYS` (which includes `gov`) and demands the outcome be recorded; `:157::PathResolveTest::test_gov_runtime_writes_refused` refuses writes into the governor's own code, venv, `__pycache__` and tmp with `gov_only`. Both drive `core/paths.py`'s shipped `probe_roots`/`resolve`, the one write-path source. The registry's stale node name (`GatePathsTest`) is the row's own note, a citation issue, not a mechanism gap.
- part: STO-1#4

## Reading of STO-4 S1b, S2, S9

- step: S1b, S2, S9
- verdict: AGREE
- words: `test_gov_incident_scan.py:77 Scan` writes a synthetic key into a session's log, ticks, and asserts the tick's close reports `scan.state == "incident"`, the scanned file is the custody copy, exactly one incident row for the lane, the lane blocked by `outbound_gate.lane_refusal` with the incident id, and one page next tick; `:118 Clean` asserts a clean transcript blocks no lane. `gov/tick.py:1501` is `incidents.scan_transcript(folder, path, lane, …)` inside the close's own scan. Delete the scan and the incident never opens — red.
- part: STO-4#2

## Reading of MRG-3 S2

- step: S2
- verdict: AGREE, one citation gap
- words: the rule nodes are real and substantial: `core/tests/test_merge_train.py:846 TreadmillTest` (order by readiness then dependency, unknown/held chains), `:1831 DropTest`, `:2086 IntegrationRunTest` (the composed head run once with the integration base), `:2968 EjectTest` (eject the first red with its log, its dependent with it, the rest land), `:3092 BaseRedAndFlakeTest` (a red base ejects nobody), `:3149 StaleHeadTest`, `:3767 UnionTest`. They drive the train module the S2 script ships (`mt`), so deleting any rule (e.g. the base-red stop) reddens its class. The two names the earlier reader asked for — `ConflictTest`, `BaseRefTest` — genuinely do not exist (`grep class` = none); that is the citation, not the mechanism.
- part: MRG-3#1

## Reading of STO-2 S2

- step: S2
- verdict: AGREE
- words: `test_gov_dispatch.py:72 Complete::test_a_leftover_worktree_fails_close` takes a real `worktree` lease, asserts `dispatch.complete_lane` answers `complete == False` with `LEASE_HELD`, then releases and asserts completion; `test_gov_caps.py:127 Writer::test_a_second_holder_is_refused` asserts one remote-write holder per repo and `LEASE_HELD` for the second, and a later holder after release. Both drive the shipped functions (`complete_lane`, `caps.remote_write`), not the governor tick; the row's own point is the corrected node names.
- part: STO-2#8

## Reading of CTL-5 S11-inc

- step: S11-inc
- verdict: AGREE
- words: `core/tests/test_ab_acceptance.py:904 Attempts::test_green_beside_red_on_one_head_is_a_flip` runs the acceptance reader over four fixtures ("flip", "flip back", "failed run beside", "failed, lost, green") and demands `same_tree_flip` on each; the neighbouring nodes add the pinned-check and lost-run rules. The rows are the module's own verdicts, the code the claim; remove the same-tree flip rule and every subTest returns a verdict instead of the code — red. The earlier reader's name (`NoiseLateAndWaived`, `:760`) was the wrong class.
- part: CTL-5#2

## Reading of CFG-1 S-E2Ea

- step: S-E2Ea
- verdict: AGREE, one limit
- words: `packages/arguspilot/tests/mission_runner.py:404-409` now puts `reading["control_version"] == state_schema.CONTROL_VERSION` into `ok` of the mission's onboard state, beside `rc == 0`, `init`, `db` and the config hash, and names `onboard_refused` otherwise; the reading is taken from the store the shipped `ops init` just made (`_stored_schema_version`). Remove the equality and a store at another `user_version` passes the state — red. Limit: this is the end-to-end harness's own assertion, so it shows the mission notices a wrong version, not that the governor refuses one (that is the state_schema/start rule elsewhere).
- part: CFG-1#2

## Reading of CLO-4 S6

- step: S6
- verdict: AGREE
- words: `test_wire_closure.py:60::test_a_tracker_closed_word_beside_a_ledger_done_is_done_outside` sets the project's done category to two words, makes the ledger `DONE` and the tracker `Closed`, ticks, and finds a `done_outside_harness` row naming the tracker's word; the same file's `:29` and `:70` carry `done_not_recorded` and `closed_not_on_tracker` on the tick's own `report.closure_drift`. Delete the `done_outside_harness` rule and the row is empty — red.
- part: CLO-4#1

