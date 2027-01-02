Registry numbering (a mapping line added when the registry read this file; no review word is changed): this file labels its rows one lower, so `AUT-1#4` is the registry's `AUT-1#5`; `CFG-2#0` is the registry's `CFG-2#1`; `CTL-1#5` is the registry's `CTL-1#6`; `CTL-1#7` is the registry's `CTL-1#8`; `CTL-5#0` is the registry's `CTL-5#1`; `CTL-5#5` is the registry's `CTL-5#6`; `CTL-6#1` is the registry's `CTL-6#2`; `MRG-3#1` is the registry's `MRG-3#2`; `OPS-1#1` is the registry's `OPS-1#2`; `RUN-3#0` is the registry's `RUN-3#1`.

# audit-jc3 — the named parts read again at origin/step/S3-train11 (46507ee6), second half

Counts: **73 parts** carried no `checked_by` at this head; J-a's 21 (GOV-6 ×5, STO-2 ×8, AB-1 ×2, CLO ×4, COU-3 ×1, AUT-7 ×1) are his, leaving **52 non-J-a parts**, which is what this report covers — 29 with at least one node, 23 with none (the lead's r39 lists five of them to orient: CTL-4, CTL-5, CTL-1, CTL-6, PUB-1a — the registry note "PUB-1a#2" names a part that does not exist: PUB-1a has #0 and #1 only, both read below).

The registry list is the source: `docs/traceability/at-registry.json`, every part with no `checked_by`, in registry order. Twenty-nine of the 52 carry at least one node; twenty-three carry none (listed at the end; nothing can be seen red for them, and that is their finding).

Method: my own worktree detached at `46507ee6`; each cut applied at the rule's root with the `Edit` tool, one node run under the environment `review/m83.sh` uses (both `PYTHON*` bytecode names unset, the 8.3 TEMP), the line reverted, `git status --porcelain` back to `?? _read/` only. Results are the literal `Ran N / FAILED` tails. Where a part's text is a conjunction of sentences, I cut each sentence's own root and say which node answered.

**Where the rule lives in CI only** (CTL-1#7), the cut is in the checker that CI runs; no product module carries that walker, and the row says so.

---

## CTL-1 — the seed runner and its controls

| part | clause (registry text) | my cut at the root | literal result | verdict |
|---|---|---|---|---|
| part CTL-1#0 | "frozen inert set matched" | `core/seed_runner.py:471` `unfrozen = sorted(inert - set(frozen))` → `unfrozen = []` | `Ran 1 test in 0.386s / FAILED (failures=1)` — `test_an_inert_control_that_is_not_frozen_is_refused (test_seed_runner.Freeze)` | AGREE |
| part CTL-1#1 | "broken seed not live" | `core/seed_runner.py:369` `failure = _seed_problem(...)` → `failure = None` | `Ran 1 test in 0.577s / FAILED (failures=1)` — `test_a_seed_that_passes_on_its_violation_is_not_live (test_seed_runner.BrokenSeed)` | AGREE |
| part CTL-1#2 | "R11: clean twin must pass, seed enters through the shipped entry point" (the acceptance-test leg of `AcceptanceTest`) | `core/seed_runner.py:397` `failure = _at_problem(...)` → `failure = None` | `Ran 1 test in 1.257s / FAILED (failures=1)` — `test_an_acceptance_test_that_fails_is_not_live (test_seed_runner.AcceptanceTest)`; `test_a_skipped_test_is_not_a_pass` also `FAILED` | AGREE |
| part CTL-1#3 | "R11: clean twin must pass, seed enters through the shipped entry point" | (a) `core/seed_runner.py:377` `failure = _twin_problem(...)` → `None`; (b) `core/control_registry.py:434` `entry_point_problem` → `return None` at its head | (a) `Ran 1 test in 1.723s / FAILED (failures=1)` — `test_a_clean_twin_that_fails_is_not_live (test_seed_runner.BrokenSeed)`; (b) `FAILED (failures=1)` — `test_a_seed_that_calls_the_gate_function_is_refused (test_seed_runner.ShippedEntry)` and `test_an_entry_point_under_the_seed_tree_is_refused` | AGREE |
| part CTL-1#5 | "P7-41 test-only module refused as unwired" | `core/control_registry.py:462` `if module and os.path.normpath(...) != resolved:` → `if False:` | `Ran 1 test in 0.136s / FAILED (failures=1)` — `test_the_entry_point_must_be_the_declared_module (test_control_registry.EntryPoint)` | AGREE |
| part CTL-1#7 | "test-only module" | `core/tests/test_shipped_callers.py:243` `walk()`'s return → `[]` (the rule's only carrier is this CI checker; no product module walks callers) | `Ran 1 test in 5.551s / FAILED (failures=1)` — `test_a_new_module_with_no_caller_is_red (test_shipped_callers.TheTree)`; `test_every_shipped_module_is_reached_named_or_owed` also `FAILED` | AGREE, with the limit that the walker is a checker, not a shipped command |

CTL-1#4 (reviewed_violation) follows in the next batch.

## CTL-4 — the hook, at the start and at the push

CTL-4#0's text is "hooksPath and seeded bad commit checked at start and pre-push; CI repeats" — four sentences, so four cuts:

| cut | node answered |
|---|---|
| `core/hooks_check.py:410` `if code is not None:` → `if code is not None and code != "hooks_path_unset":` | `Ran 2 tests in 5.017s / FAILED (failures=1, errors=1)` — `Config.test_an_unset_hooks_path_is_refused` (`'hook_missing' != 'hooks_path_unset'`); the launch node separately `Ran 1 test in 5.160s / FAILED` — `Hooks.test_an_unset_hooks_path_refuses_the_launch` |
| `core/hooks_check.py:761` `if code == 0 or landed("bad-1"):` → `if False:` | `Ran 1 test in 33.686s / FAILED (failures=1)` — `Probe.test_a_hook_that_reads_only_the_tip_is_refused` |
| `core/hooks_check.py:1159` after `remote_shas`: `have = have | {... refs/remotes/ ...}` (the old "all remotes are excluded" bug) | `Ran 1 test in 30.309s / FAILED (failures=1)` — `Push.test_history_on_another_remote_is_read_for_this_one` |
| `core/hooks_check.py:1296` `if kind not in ("blob", "commit", "tag"):` → `if kind != "commit":` | `Ran 1 test in 18.001s / FAILED (failures=1)` — `Push.test_a_secret_in_an_earlier_commit_is_read`; `Probe.test_the_shipped_hook_passes_the_probe` also `FAILED` (`Ran 1 / FAILED (failures=1)`, 34.3 s) |
| the CI step's `python scripts/ci_hooks_check.py` replaced by an `echo` | `Ran 1 test in 0.003s / FAILED (failures=1)` — `Repeat.test_the_ci_workflow_runs_it` |

Verdict: **AGREE** — all seven nodes red, each at the root of the sentence it carries. The CI node is a text-presence check (`assertIn("scripts/ci_hooks_check.py", workflow)`): it stays green when the script is invoked with a bogus flag, so it proves the step exists, not that it runs.

## CTL-5 — the flip and the serial list

| part | clause | my cut | literal result | verdict |
|---|---|---|---|---|
| part CTL-5#0 | "same-tree flip quarantined" | `core/quarantine.py:329` `"code": "same_tree_flip"` → `"code": "no_flip"` | `Ran 1 test in 0.042s / FAILED (failures=1)` — `test_a_same_tree_flip_is_quarantined (test_quarantine.Flip)` | AGREE |
| part CTL-5#5 | "any other same-tree flip quarantines the gate" | the same line (the sentence is the same rule) | the same run, red | AGREE |
| part CTL-5#3 | "the earlier red run is never approved" | `core/quarantine.py:327` `red["run_id"] != green["run_id"]` → `==` | `Ran 1 test in 0.046s / FAILED (failures=1)` — `test_a_second_run_of_the_same_commit_is_not_a_pass (test_quarantine.Retrigger)`; the registry's named `Flip` stays `OK` | AGREE for the rule; **the registry's node is wrong** — the sentence's node is `Retrigger`, not `Flip` |
| part CTL-5#4 | "a test that fails alone stays a failure" | `core/quarantine.py:350` `if alone["outcome"] == "failed":` → `if False:` | `Ran 1 test in 0.039s / FAILED (failures=1)` — `test_a_test_that_also_fails_alone_stays_a_failure (test_quarantine.Serial)` | AGREE |
| part CTL-5#2 | "R24 … a load-failed test moved to the serial list by a commit runs alone in CI and decides there" | `core/quarantine.py:165` `_serial_for` → `return None` at its head | `Ran 1 test in 0.043s / FAILED (failures=1)` — `test_passing_alone_keeps_the_red_run_red (test_quarantine.Serial)`; `test_the_whole_serial_sequence_decides_on_the_entry_commit` also `FAILED` | AGREE |

---

*(the rest of the parts follow in the next batches, appended as each is read)*

## CTL-1#4, CTL-6, LED-4#0, MRG-3#1, OPS-1#1

| part | clause | my cut | literal result | verdict |
|---|---|---|---|---|
| part CTL-1#4 | "one reviewer-written violation on the merge, Done, publish and custody controls" | `core/reviewed_violation.py:259` `if record.get("refused") is not True:` → `if False:` | `Ran 1 test in 0.045s / FAILED (failures=1)` — `Records.test_a_record_that_was_not_refused_is_refused`; the `Check` node (`test_a_covered_control_with_no_record_and_no_row_is_refused`) stayed `OK` — it carries the no-record sentence, a different line | AGREE for the refusal sentence; the ten reviewer records now in `docs/controls/reviewed/` exist, so the "owed to S11f" note is out of date |
| part CTL-6#1 | "R9 (CTL-6, OM1-11): a local validator that passes a platform rejection is not calibrated" | `core/gate_calibration.py:149` `if counts["missed"]:` → `if False:` | `Ran 1 test in 0.019s / FAILED (failures=1)` — `Calibration.test_a_gate_that_passes_what_the_platform_rejected_is_not_calibrated (test_s11f_b)` | AGREE |
| part LED-4#0 | "M07 stub detected" | `core/remote_writes.py:1849` `elif own is not None and author == own:` → `elif False:` | `Ran 1 test in 0.466s / FAILED (failures=1)` — `Drift.test_a_keyless_persons_comment_is_ordinary_and_the_bots_is_drift` | AGREE — the node pairs the negative (a person's keyless comment is ordinary) with the positive (the bot's is `comment:no-key`), so the cut is caught by the positive half |
| part MRG-3#1 | "R24: a test that reads the base ref through a helper, green in its PR, fails on the frozen base" | `core/merge_train.py:1477` `update-ref refs/remotes/origin/{base_ref} base_sha` → `sha` (the base ref points at the PR's own head) | `Ran 1 test in 14.047s / FAILED (failures=1)` — `DropTest.test_base_ref_test_green_in_its_pr_fails_on_the_frozen_base` | AGREE |
| part OPS-1#1 | "`init` and `reconcile` present (R11)" (and the status/doctor read per the note) | `core/state_commands.py:1492` the divergent-ticket return → `[]` | `Ran 1 test in 0.297s / FAILED (failures=1)` — `Reconcile.test_a_divergent_ticket_is_flagged_with_both_states (test_ops)` | AGREE for "reconcile present"; the O20 status-read sentence is a second carrier and was not cut here |

## PUB-1a, RUN-3, STO-1#2, STO-4#0

| part | clause | my cut | literal result | verdict |
|---|---|---|---|---|
| PUB-1a#0 | "count without script rejected" | `packages/arguspilot/counts.py:514` `if not isinstance(path, str) or not path.strip():` → `if False:` | `Ran 1 test in 0.528s / FAILED (failures=1)` — `Registration.test_a_count_without_a_script_is_rejected (test_counts)`; the registry's named `test_s11f_b.py::PublishCount` stayed `OK` (`Ran 1 test in 0.037s / OK`) under the same cut | AGREE for the rule; **the registry's node is wrong** — `PublishCount` has no test of the no-script sentence; the node is `test_counts.py::Registration.test_a_count_without_a_script_is_rejected` |
| PUB-1a#1 | "R11: a script that mis-totals the control corpus … is not registered" | `packages/arguspilot/counts.py:197` `answer = count_rows(lines, classes)` (in `read_corpus`) → `answer = expected` (the corpus's own word judges it again) | `Ran 1 test in 0.305s / FAILED (failures=1)` — `Corpus.test_a_corpus_whose_rows_disagree_with_its_answer_is_refused` | AGREE — and it is the cut that matters: at this head the corpus is judged by `count_rows`, and this mutation restores exactly r6's hole |
| part RUN-3#0 | "seeded failed run (P4-25 shape) publishes nothing" | `packages/arguspilot/publish_gate.py:533` `if row["status"] == "fail":` → `if False:` | `Ran 1 test in 5.229s / FAILED (failures=1)` — `Gate.test_a_seeded_failed_run_publishes_nothing` | AGREE |
| part STO-1#2 | "agent write into the governor runtime probed and recorded (R…)" | `core/paths.py:421` `probe.write_text("probe", …)` → `pass` | `Ran 1 test in 0.512s / FAILED (failures=1)` — `DirectWriteProbeTest.test_a_root_recorded_possible_really_wrote (test_paths)` | AGREE — the probe records what the write did, and the node observes the write itself |
| part STO-4#0 | "synthetic key in host transcript → incident, custody blocked" | `core/incidents.py:800` `if not result.findings: return None` → `if True: return None` | `Ran 1 test in 0.240s / FAILED (failures=1)` — `IncidentLifecycleTest.test_the_lane_holding_it_is_blocked`; the `FalsePatternTest` node stayed `OK` under the cut | AGREE for the incident-and-block sentence; the false-pattern node is a *negative* assertion and cannot distinguish a working scan from a dead one (it stays green when nothing ever opens an incident) — a limit of that node, not of the rule |

## AUT-1#4, AUT-4#1, CFG-2 ×4, COU-4#1

| part | clause | my cut | literal result | verdict |
|---|---|---|---|---|
| part AUT-1#4 | "non-gated lead-owned work dispatched during a hold" | `core/state_commands.py:1551` `if hold_id is not None:` → `if hold_id is not None and False:` | `Ran 1 test in 0.578s / FAILED (failures=1)` — `Hold.test_lead_owned_work_is_dispatched_during_a_hold (test_resume)` | AGREE — the one node carries both halves (the held ticket gated, the other dispatched) |
| part AUT-4#1 | "R11: an item outside the ruled scope is not dispatched (addition)" | `packages/arguspilot/closure_scope.py:511` `if violations:` → `if violations and False:` (the merge-bar check) | `Ran 1 test in 0.552s / FAILED (failures=1)` — `Scope.test_a_path_outside_the_ruled_scope_is_not_approved (test_bar_b)`; the inside twin stayed `OK` | AGREE at the bar, as the n60 ruling placed it (not at dispatch) |
| part CFG-2#0 | "R21: preflight and dispatch run together (S-E2Eb)" | `packages/arguspilot/gov/wiring.py:496` `if settings.get("state") == "ok":` preceded by a `return None` (the gate always allows) | `Ran 1 / FAILED (failures=1)` — `test_an_absent_setting_refuses_the_dispatch` | AGREE |
| part CFG-2#2 | "a mandatory setting that is absent, stated as not wanted, unreadable or drifted refuses dispatch with the setting named" | the same gate cut | `Ran 1 / FAILED (failures=1)` — `test_an_unreadable_mandatory_setting_refuses_the_dispatch`; the twin `test_a_readable_project_starts_the_lane` is the positive half and was not cut | AGREE for the refusal; the "setting named" half is the message detail, shown by the same assertion's `named` list |
| part CFG-2#3 | the same words, the tracker leg | the same gate cut | `Ran 1 / FAILED (failures=1)` — `test_a_reading_about_the_tracker_refuses_too` | AGREE; `not_wanted` still has no tick node (registry note at n61) |
| part CFG-2#5 | "R22: an outcome that cannot be shown is UNKNOWN and refuses dispatch" | the same gate cut | `Ran 1 / FAILED (failures=1)` — `test_a_setting_whose_outcome_is_not_shown_is_unknown_and_refuses` | AGREE at the tick; the two preflight nodes (`test_settings_preflight.py::Mandatory`) carry the reading's own word and were not cut |
| part COU-4#1 | "bar cases in S5 row; import scan" | the violation, not a removal: `import council_packet` added to `packages/arguspilot/bar/cli.py` (a shipped entry point of the walk) | `Ran 4 tests in 8.894s / FAILED (failures=2)` — `test_no_entry_point_reaches_a_cut_module`, `test_no_module_imports_a_cut_module (test_no_council_import)` | AGREE for the scan half; the bar-cases half is `test_bar_suite::Council` and `test_bar_approval::Findings`, untouched |

---

## The twenty-three parts with no node at all

The registry gives these parts an empty `test` list, so there is no named node to redden; nothing can be shown, and each is a **HOLE in the proof** (mostly the test), not a rule I could refute. Where a search found a node the registry does not name, it says so.

| part | the sentence | what exists | verdict |
|---|---|---|---|
| part CTL-3#1 | "R14: before the governor exists, a PR that edits the pinned check cannot pass" | no node; `design/HARNESS_V3_PLAN.md`'s R14 has no test carrier; the registry row is empty in both `test` and `note` | HOLE (no test) |
| part CTL-3#2 | "R17: `main`'s copy of the suite run still fails a PR whose own copy passes" | no node; same empty row | HOLE (no test) |
| part CTL-8#2 | "onboarding leaves target agent files unchanged (S-E2Ea)" | the registry lists nothing, but `core/tests/test_agent_files.py::Worker.test_target_agent_files_refused` and `…::test_repo_has_no_foreign_agent_rule_files` are exactly this rule — found by search, not cut here | **the registry is wrong**: the node exists; the part should cite it |
| part GOV-1#4 | "and the governor restarts" | no node; the note itself says `probes.restart_statement` reads a static dict and no test observes a restart | HOLE — and the note says the same |
| part LED-2#5 | "after each kind of remote write" | no node; the note says the four other tick kinds (comment, field_write, approval, status_write) are unreached by the smoke | HOLE (test), live-only for the rest |
| part LED-4#7 | "after each kind of remote write" (the settle window) | no node; the note says the settle window on a kind other than the page is not shown | HOLE (test) |
| part MRG-1#1 | "harness repo seeded PR refused (S0)" | no node | HOLE (test) |
| part MRG-1#2 | "R14: red PR and green twin both with your approval, the governor…" | no node | HOLE (test) |
| part MRG-3#6 | "a green PR the agent bot merges outside the train is refused" | no node; the note says the host's refusal is a platform act with no record in the tree (live-only) and the tests show only the else branch | HOLE/live-only |
| part MRG-5#0 | "agent-bot push to `main` and to `integration/*` refused by the platform" | no node; the registry row is empty; no `agent-bot` push test exists in `core/tests` or `packages/arguspilot/tests` (searched) | HOLE — platform-side, live only |
| part MRG-5#1 | "step PR with red CI not merged" | no node | HOLE (test) |
| part MRG-5#4 | "R14: the pinned check that runs is `main`'s, not the PR's" | no node | HOLE (test) |
| part PLN-1#0, PLN-1#2, PLN-2#0, PLN-3#3, PLN-3#4, PLN-4#0 | rows in S-PLN (1:0, 1:2, 2:0, 3:3, 3:4, 4:0) | no nodes; the notes are empty for 1:0/1:2/2:0/4:0 and the two with notes point at the long smoke's 60 kills, not at these rows | HOLE (no test) for all six |
| part RUN-4#1 | "the invocation observed in a real child home is deferred live" | no node; the registry says live | LIVE ONLY |
| part RUN-5#1 | "the governor installed from the permitted sandbox integration…" | no node | LIVE ONLY |
| part STO-1#8 | "the same three tries are repeated on the real release files" | no node | HOLE (test) |
| part TRK-2#0 | "conformance suite green on Jira, Bitbucket and fake" | no node | HOLE (test) |
| part TRK-2#1 | "Jira and Bitbucket on the test project and test repo, carried…" | no node | LIVE ONLY |

## To repair (this reading's own list)

1. **Registry citations, three** — the node named does not carry the sentence: CTL-5#3 (`Flip` → `Retrigger.test_a_second_run_of_the_same_commit_is_not_a_pass`), PUB-1a#0 (`test_s11f_b::PublishCount` → `test_counts.py::Registration.test_a_count_without_a_script_is_rejected`), CTL-8#2 (empty → `test_agent_files.py::Worker.test_target_agent_files_refused`). **S**, registry only.
2. **The eight MRG/STO/TRK parts with no test** (MRG-1#1, MRG-1#2, MRG-3#6, MRG-5#0, MRG-5#1, MRG-5#4, STO-1#8, TRK-2#0) — each needs a node or a written "live only"; MRG-5#0 and TRK-2#1 cannot be tested here (platform acts). **M** for the testable four, **S** for the written limits.
3. **The six PLN rows with no node** — the plan's own text is all there is; either a node or a line in the plan's gaps. **M**.
4. **CTL-3#1/#2** — R14/R17 have no carrier at all; the pinned-check rule is the one the whole S3 thread rests on. **M**.
5. **A note correction** — CTL-1#4's "owed to S11f (the reviewer-written violations are not there yet)" is stale: `docs/controls/reviewed/` holds ten records. **S**.

What I could not do: the machine takes one test process at a time and these are single nodes, so the twenty-nine node-bearing parts got one to five cuts each rather than one per node; a node whose sentence I did not cut is named in its row. No part was read from the registry alone: every AGREE row above is a run I made with the rule switched off and the named node red.

DONE
