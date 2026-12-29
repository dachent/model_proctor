# audit-jc — the twenty parts J-a approved (audit of the proof list)

Copy: `origin/step/S3-train10` at `61886585`. Rules of `briefs/J-a-r17.txt`:
the plan's words, the **shipped** carrier (governor, bar, launcher, command — not
the helper the test calls), the rule off at that place and the named tests run,
another node named if it reds instead. Both `PYTHON*` cache names unset; mutations
in my own worktree only, put back with `git checkout --`; one test process at a
time, single nodes. Table saved after every five (this file: rows 1–5, 6–10,
11–15, 16–20).

**My own approval: CTL-2#0** ("empty and long-path input fail with count",
`test_gate_base.py::EmptyInput::test_an_empty_file_fails_with_its_counts` +
`::LongPath::test_an_unprefixed_long_path_fails_before_any_io`) — read by me in
second-s3a as a plain AGREE. **Passed to the lead, not judged here.**

**Counts: 19 judged — 18 HOLDS, 1 TEST MISSING (STO-1#2); 1 CITATION (AB-1#3).**

| # | part | the plan's words | verdict | the run |
|---|---|---|---|---|
| 1 | part **AB-1#1** | "A/B without manifest (AR1-46 shape) not reportable" | **HOLDS** | both `AbRefused("manifest_missing")` raises in `ab_git.facts` off → `test_ab_refusals::GitHalf::test_manifest_missing_no_manifest_at_either_end` **FAILED (errors=1)** (`'NoneType' object is not subscriptable`). One raise alone is masked by the other; both go together |
| 2 | part **AB-1#3** | "R14: a stale A, a changed test file with no declaration, and a re-run after a FAIL give no PASS" | **CITATION** | the flip branch `(FAIL, "same_tree_flip")` → `(FAIL, "b_failed")` → `test_ab_acceptance::Attempts::test_green_beside_red_on_one_head_is_a_flip` **FAILED (failures=4)** — the third item only. The stale A: `test_ab_acceptance::Admission::test_a_stale_reference_gives_no_verdict`; the changed file: `test_ab_acceptance2::G2ModeAndId::test_a_chmod_in_silence_is_an_undeclared_change` (mode) and `G3Declarations::test_a_changed_body_with_no_declaration_is_an_undeclared_change` (content). The clause is three rules; the part cites one |
| 3 | part **AB-1#8** | "R24: a lost runner gives INCOMPLETE and a repeat, a failed test does not" | **HOLDS** | `if starved: return (INCOMPLETE, "runner_lost")` → `(FAIL, "b_failed")` → `Attempts::test_a_sprint_whose_runs_were_all_lost_is_incomplete` **FAILED (failures=1)**; the repeat half is `test_five_ways_to_lose_a_runner_are_not_failures` / `test_a_fourth_lost_run_ends_it`, the failed test `test_a_failed_run_is_a_fail` (same class, cited as `Attempts`) |
| 4 | part **AB-1#14** | "stand beside the script's verdict" | **HOLDS** | the `## What this verdict takes on trust` block in `ab_cli.render` off → `test_sprint_ab::Brief::test_the_brief_carries_the_trusted_verdict_beside_the_scripts` **FAILED (failures=1)** (`'## What this verdict takes on trust' not found`) |
| 5 | part **AUT-1#3** | "hold without release predicate refused" | **HOLDS** | `grant_register.place_hold`'s empty-predicates refusal off → `test_grant_register::Hold::test_a_hold_without_a_predicate_is_refused` **FAILED (failures=3, errors=1)** (`2 != 0`: the predicate-less hold is stored) |
| 6 | part **AUT-3#0** | "dispatch refused until ruling written back" | **HOLDS** | `closure_scope`'s `if unwritten: raise ScopeRefused(directive_unwritten)` off → `test_gov_scope_gate::Directive::test_a_directive_not_written_back_stops_the_start_and_pages_once` **FAILED (failures=1)** — the tick starts the lane (`started: [{'target':'t-1'…}]`, `reasons: []`) |
| 7 | part **AUT-6#0** | "P4-24: unbacked statement flagged" | **HOLDS** | `gov/turns`' `if claims_state == "scanned" and flagged: kind=counted` off → `test_wire_turn::TurnEffect::test_an_unbacked_claim_is_counted_and_not_paged` **FAILED (errors=1)** (`expected 1, got 0` — no effect row) |
| 8 | part **AUT-7#2** | "self-comparing measurement refused" | **HOLDS** | `ask._filter`'s `len(set(map(str, results.values()))) < 2` off → `test_gov_ruling_ask::NotDiscriminating::test_one_value_for_every_candidate_is_refused_and_not_shown` **FAILED (failures=1)** — the owner is asked (`asked: [ruling:RU-1]`, `refused: []`). (`definitional`'s own check is a second guard; the ask's is the carrier the node names) |
| 9 | part **CFG-1#0** | "mixed providers refused" | **HOLDS** | `project_config`'s `isinstance(tracker["kind"], (list, tuple))` → `_shape("exactly one provider")` off → `test_project_config::Tracker::test_two_providers_are_refused` **FAILED (failures=1)** — still refused, by the next guard (`'exactly one provider' not found in '… must be a non-empty string'`), so the node pins the **word**; the rule holds by two guards |
| 10 | part **CFG-2#2** | "the governor's verdict is shown necessary against the approval rule…" (the override names the account) | **HOLDS** | `bar_evaluator`'s `override = tuple(sorted(set(without)))` → `()` → `test_bar_b::Override::test_the_outcome_row_names_the_override_and_its_account` **FAILED (failures=1)** (`[] != ['owner-acct']`); the shipped-check node reads the same field |
| 11 | part **CLO-1#0** | "close-at-own-merge replays and AR1-17 refused" | **HOLDS** | `done_ask.replay_close`'s `if _merge_form(source) or (own and not source)` off → `test_close_replays::Own` **Ran 3 / FAILED (failures=2)** (`+ ['close_at_own_merge']`) |
| 12 | part **CLO-2#0** | "local-only lane cannot report complete" | **HOLDS** | `dispatch.complete_lane`'s `if not found: … no open pull request` off → `test_gov_dispatch::Complete::test_a_lane_without_its_branch_and_pr_is_not_complete` **FAILED (errors=1)** (`IndexError` — `found[0]` on nothing). The head-at-the-verified-sha check is a second guard the same node does not reach |
| 13 | part **COU-3#0** | "claim without falsifier rejected" | **HOLDS** | `falsifier._falsifier`'s empty-string refusal off → `test_falsifier::RootCause::test_a_claim_without_a_falsifier_is_refused` **FAILED (errors=1)** (`'NoneType' object has no attribute 'strip'`) |
| 14 | part **CTL-2#0** | "empty and long-path input fail with count" | **passed to the lead** | I approved it in second-s3a (plain AGREE) |
| 15 | part **LED-6#1** | "mid-turn owner input captured and session count equals host log" | **HOLDS** | `host_log.read`'s `if origin in HOST_ORIGINS: return None` off → `test_owner_coverage::Count::test_the_count_is_the_logs_own_role_count` **FAILED (failures=1)** (`3 != 2` — a host injection counted as owner input). The one reader is the count's carrier; `test_owner_count` is the file-level side |
| 16 | part **STO-1#2** | "the direct write is probed and recorded as refused or possible (R20, 3.1)" | **TEST MISSING** | `paths.probe_write`'s `probe.write_text("probe")` → `pass` (nothing written, still `possible`): `test_paths::DirectWriteProbeTest::test_every_root_recorded` **Ran 1 test OK**. The node reads only the record's own fields, which the same function sets; nothing observes the write — a probe that never writes and says `possible` passes. The missing node: the probe file exists while it runs, or an audit hook; the product is right |
| 17 | part **LED-4#6** | "and a landed batch is attributed" | **HOLDS** | `bar_hook._outside`'s `landed = {"landed": [sorted(self._landed)]…}` → `{}` → `test_wire_d::MergedSide::test_a_landed_merge_is_never_paged_outside_across_batches_and_restarts` **FAILED (failures=1)** (`[]`). The citation now carries this node (it did not in second-s3m) plus `KillAfterTheWrite`)
| 18 | part **GOV-5#3** | "stale inherited token cleared" | **HOLDS** | `seats.clear_inherited`'s `cleared = tuple(sorted(name for name in names if name in env))` → `()` → `test_gov_seats::Token::test_a_stale_inherited_token_is_cleared_first` **FAILED (failures=1)** (`the profile was read while EXAMPLE_TOKEN was still inherited`) |
| 19 | part **GOV-7#0** | "red main opens lane in one tick" | **HOLDS** | `dispatch.red_main`'s `if failed:` off → `test_gov_wiring::RedMain::test_a_failed_required_run_is_red_even_if_another_passed` **FAILED (failures=1)** — the head reads `green` with `suites: failure` and no ticket opens |
| 20 | part **LED-2#4** | "a copied prompt id with other text is unattributed" | **HOLDS** | `owner_coverage`'s `if verdict == "other-text"` off → `test_owner_coverage::Attribution::test_a_copied_prompt_id_with_other_text_is_unattributed` **FAILED (failures=1)** (`'recorded prompt id with other text' not found`; the message falls to "no recorded prompt id") |

# What the audit says

- One part has no node for half its rule: **STO-1#2** — TEST MISSING, the write
  is unobserved (second-s3j said the same; it is still true at `61886585`).
- One part cites one of the clause's three rules: **AB-1#3** — CITATION with the
  three nodes named above.
- Two parts hold through a second guard as well as the first (AB-1#1's two raises,
  CFG-1#0's string check, CLO-2#0's head check): the rules hold; the nodes pin
  the word or the path, not every guard, which is the narrow side of "holds".
- Everything else: the rule at its shipped carrier reds its named node — the bar
  (`bar_evaluator`, `bar_hook`, `done_ask`, `falsifier`, `ask`), the governor
  (`dispatch`, `turns`, `closure_scope`, `seats`), and the two core carriers
  (`ab_git`/`sprint_ab`/`ab_cli`, `grant_register`, `host_log`, `paths`).

DONE
