# audit-jc10 — the d3 parts, read at 8d67702b

The sections carry the registry's own part ids: the reader wrote against `judge/parts-d3.md`, which holds them.


Tree: `origin/step/S3-train11` = **`8d67702b`** (the lead's `dd427862` is an ancestor; the head also carries n83, "O50's rule change: CTL-3 part 1 named again"). My own worktree, both `PYTHON*` bytecode names unset, **one test process at a time**, each node by discovery with a name filter (`-k`), a 420 s cap per run, each cut reverted and the tree re-run green before the next part.

**My set.** `judge/parts-d3.md` (14 parts: LED-4#6/#7/#8/#9, MRG-1#2, MRG-5#1/#2/#5, PUB-1a#1/#2, STO-1#7, STO-4#1, STO-6#3/#4). **No family neighbour is addable:** the doc's 45 named parts are the union of d1 (16) + d2 (16) + d3 (14) = 46 rows for 45 parts, so every named part of the write, closing, MRG, PUB and STO families is already in one of the three — LED-4#1–#5 and LED-2#1/#3/#5/#6 are d1/d2's, CTL-3#2/#3 and CFG-2#2/#4 are d1/d2's.

Every cut is at the rule's carrier on the shipped path (a product module or the shipped command line), never at a test helper; the red is the node's own assertion line.

## part LED-4#6 — "and a landed batch is attributed"

| | |
|---|---|
| plan's words | part LED-4#6: "and a landed batch is attributed" |
| the tests | `core/tests/test_remote_writes.py::KillAfterTheWrite.test_each_kind_killed_after_its_write_leaves_one_object_and_one_row`; `packages/arguspilot/tests/test_wire_d.py::MergedSide.test_a_landed_merge_is_never_paged_outside_across_batches_and_restarts` |
| cut 1 | `core/remote_writes.py:1414` `remote = getattr(found, "remote_id", None) or None` → `remote = None` (the row no longer names the object it landed) |
| red 1 | `Ran 1 test in 3.506s / FAILED (failures=1)` — `FAIL: … (kind='pr_merge')`, `AssertionError: None != '1' : pr_merge` |
| cut 2 | `packages/arguspilot/gov/bar_hook.py:570` `landed = {"landed": [sorted(self._landed)] if self._landed else []}` → `{"landed": []}` (the train's landed set is nothing, so every merged row looks outside) |
| red 2 | `Ran 1 test in 0.377s / FAILED (failures=1)` — `AssertionError: Lists differ: ['1'] != []` |
| verdict | **HOLDS** — the attribution half and the "never paged outside" half both red on their own carrier |

A green cut worth recording: `core/remote_writes.py:383` `and getattr(intent, "kind", None) in TICKET_TARGET_KINDS` → `and False` (the ticket-target lookup off) leaves `KillAfterTheWrite` **OK** — the kill node finds its objects through `lookup_by_key` and does not exercise that branch; the branch is r25's page fix, shown elsewhere.

## part LED-4#7 — "the governor is killed after each kind of remote write"

| | |
|---|---|
| plan's words | part LED-4#7: "after each kind of remote write" |
| the tests | `packages/arguspilot/tests/test_gov_smoke_legs.py::Legs.test_every_writer_kind_is_killed_as_a_process_or_named`; `test_remote_writes.py::KillAfterTheWrite…` (the second is the one cut under LED-4#6) |
| cut | `core/state_schema.py:116` `REMOTE_WRITE_KINDS` + `core/remote_writes.py:118` `KIND_TABLE` gain one kind (`audit_note`) — a kind the smoke neither kills nor names |
| red | `Ran 1 test in 0.002s / FAILED (failures=1)` — `AssertionError: Lists differ: [… 'audit_note' …] != […]` (the node's own partition assertion) |
| verdict | **HOLDS** — the node is bound to the product's kind table; a new kind falls out of all three sets and reds it |

One cut I tried first and it is worth recording: adding the kind to `KIND_TABLE` alone reds `module import` on the product's own `assert set(KIND_TABLE) == set(KINDS)` (`core/remote_writes.py:120`) before the node runs — a sibling assert, not the node's. The cut above adds the kind to both, which is the only form that reaches the node.

## part LED-4#8 — "after each kind of remote write"

| | |
|---|---|
| plan's words | part LED-4#8: "after each kind of remote write" (the settle sweep looks each up on its own side) |
| the test | `packages/arguspilot/tests/test_gov_settle.py::KindsSettle.test_every_kind_is_looked_up_and_settled_in_one_tick` |
| cut | `packages/arguspilot/gov/wiring.py:831` the two-side loop `(("code_host", …), ("tracker", …))` → the tracker side only (the approval's object is never looked up) |
| red | `Ran 1 test in 15.302s / FAILED (failures=1)` — `AssertionError: 'bvh:approval:…' not found in {…three settled…}` at `(kind='approval')`, and `AssertionError: 'swept' != 'nothing_open'` |
| verdict | **HOLDS** — the four kinds are looked up on their own adapters, and removing one side reds the node on its own assertion, naming the approval key |

## part LED-4#9 — "and before its result row"

| | |
|---|---|
| plan's words | part LED-4#9: "and before its result row" (a kill between the withdrawal and the row it owes) |
| the tests | `test_s3f_ledger_kills.py::TheWithdrawalKill.test_github_completes_the_withdrawal_s_own_row` (the others: `::test_bitbucket_never_confirms_a_withdrawal_it_did_not_hear_back_from`, `::TheFindingsKill.test_the_findings_row_is_completed_at_the_code_host`) |
| cut | `core/remote_writes.py:1418` `read_back = answer or note or getattr(found, "body_hash", None)` → `read_back = answer or note` (the row no longer rests on the attempt's own mark) |
| red | `Ran 1 test in 2.377s / FAILED (failures=1)` — `AssertionError: 'None' != 'fab6ac…'` at "the row rests on the attempt mark, not on a hash read" |
| verdict | **HOLDS** — the completed row's read-back is the attempt's mark, and taking the mark away reds the node's own assertion |

## PUB-1a#1 — "count without script rejected"

| | |
|---|---|
| plan's words | PUB-1a#1: "count without script rejected" |
| the tests | `test_counts.py::Registration.test_a_count_without_a_script_is_rejected`; `test_s11f_b.py::PublishCount` (the class the row also cites) |
| cut | `packages/arguspilot/counts.py:834` `if not isinstance(path, str) or not path.strip():` → `if False:` |
| red | `FAIL: test_a_count_without_a_script_is_rejected (test_counts.Registration)`, `AssertionError: 'count_script_missing' != 'count_record_invalid'` |
| green under the same cut | `test_s11f_b.PublishCount.test_a_config_that_names_a_count_gets_no_permission_without_one` — `Ran 1 / OK`; the class the row cites a second time does **not** carry the sentence, the `Registration` node is its carrier |
| verdict | **HOLDS** at `Registration`; the row should name that node and drop `PublishCount` |

## PUB-1a#2 — "R11: a script that mis-totals the control corpus is not registered"

| | |
|---|---|
| plan's words | PUB-1a#2: "R11: a script that mis-totals the control corpus (duplicates, contrary and unclassifiable rows) is not registered" |
| the tests | `test_s11f_b.py::Corpus.test_a_script_that_mis_totals_is_not_registered`, `test_counts.py::Registration.test_a_script_that_mis_totals_the_corpus_is_not_registered`, `::Corpus.test_a_corpus_whose_rows_disagree_with_its_answer_is_refused` |
| cut | `packages/arguspilot/counts.py` `_prove_script`: `if found:` before the corpus refusal → `if False:`, and the generated loop's `if found:` → `if False:` (every proof the registration runs turned off, the rule's own three legs) |
| red | `FAIL: test_a_script_that_mis_totals_is_not_registered (test_s11f_b.Corpus)`, `AssertionError: 0 != 1`; `FAIL: … (test_counts.Registration) (script='wrong_contrary.py')`, `AssertionError: 0 != 1` |
| verdict | **HOLDS** — with all three legs off the mis-totalling script registers and the node's own assertion fails; a mis-totalling script needs more than one leg cut because the legs back each other up (see below) |

A green cut worth recording: cutting **only** the corpus comparison (`if found:` at the first site, `:754`) leaves both mis-total nodes **OK** — the derived corpus catches the same script. That is the product's defence in depth, and it means the row's claim ("the control corpus's totals decide") is wider than any single line: the derived and generated legs decide too.

## part STO-1#7 — "R24: a process tries to write a control file (works), a locked file (refused) and a locked folder"

| | |
|---|---|
| plan's words | part STO-1#7: the three tries, each attempted and recorded |
| the tests | `test_lock_release.py::EveryEntry.test_a_file_left_writable_is_named_and_not_set` (the one cut); `::ThreeTries.test_the_record_is_the_probe_s_own_answer`, `::test_the_three_tries_are_each_attempted_and_recorded`, `::test_an_applied_lock_that_does_not_refuse_is_not_set` |
| cut | `scripts/lock_release.py:514` `decide_lock`'s `and allowed == 0 and untried == 0)` → `and untried == 0)` (an allowed write no longer refuses the lock) |
| red | `FAIL: test_a_file_left_writable_is_named_and_not_set (test_lock_release.EveryEntry)`, `AssertionError: True is not false` with the record's own `'allowed': [… second.txt]`, `'set': True` |
| verdict | **HOLDS** — `decide_lock` is the carrier; the record's `allowed` list is what the node reads, and the node's own assertion fails |

## part STO-4#1 — "synthetic key in host transcript -> incident, custody blocked"

| | |
|---|---|
| plan's words | part STO-4#1: a synthetic key in the host's transcript opens an incident and custody of the lane is blocked |
| the tests | `test_incidents.py::IncidentLifecycleTest.test_the_lane_holding_it_is_blocked`, `::test_custody_for_the_blocked_lane_is_refused` (the row's other two: `FalsePatternTest.test_a_ticket_key_opens_no_incident`, `IncidentLifecycleTest.test_a_sibling_lane_is_not_blocked`) |
| cut | `core/incidents.py:799` `scan_transcript`'s `if not result.findings: return None` → `if True: return None` (a keyed transcript opens no incident) |
| red | `FAIL: test_the_lane_holding_it_is_blocked (test_incidents.IncidentLifecycleTest)`, `AssertionError: False is not true`; `FAIL: test_custody_for_the_blocked_lane_is_refused`, `AssertionError: CustodyRefused not raised` |
| verdict | **HOLDS** — both the block and the custody refusal red on their own assertions |

## part STO-6#3 — "config naming an unwired scan refused"

| | |
|---|---|
| plan's words | part STO-6#3: a config naming an unwired scan is refused |
| the test | `core/tests/test_project_config.py::Policy.test_an_unwired_scan_is_refused` |
| cut | `core/scan_engine.py:808` `validate_policy`'s `if scan_name not in ENGINES:` → `if False:` (any scan name is accepted) |
| red | `FAIL: test_an_unwired_scan_is_refused (test_project_config.Policy)`, `AssertionError: InterfaceRefused not raised` |
| verdict | **HOLDS** — the refusal is raised from the engine's `validate_policy`, reached through `interfaces.validate_data_policy` from the config reader, and the node's own `assertRaises` fails |

## part STO-6#4 — "R24: in-repo fixtures carry no tool output"

**NOT PROVEN.** The one sentence that is missing: **a product path that reads the fixtures.** The rule lives entirely in the test file — `core/tests/test_scan_engine.py:39` `TOOL_OUTPUT_HEADERS` and `:54` `fixture_scan` are the test's own helper, and the ledger's carrier "`core/scan_engine.py:382` (the fixture marker rule)" is `_whole_token_marker` at `:382`, a different rule (the letters-only fixture-marker arm of the identifier scan), which no fixture-output test reaches. The node `FixtureOutputTest.test_a_planted_tool_output_block_is_named` reds only if the test's own header list is cut, and the lead's rule forbids cutting a test helper. What would make it provable: the header list and the scan moved into `core/scan_engine.py` (or a `scripts/` check called by CI), with the test importing them; then the list can be cut on the shipped path and this node reds on it.

## part MRG-1#2, MRG-5#1, MRG-5#2, MRG-5#5 — no node to red

All four name **no test** (`_none named_` in the table, and a search of `core/tests`, `packages/arguspilot/tests`, `scripts/tests` finds no node for any of them). **NOT PROVEN**, each with the sentence that is missing:

- **part MRG-1#2** "harness repo seeded PR refused (S0)" — a test that a seeded PR on the harness repository is refused by the platform, or a written live-only line naming the branch protection that does it. The rule is the platform's; the repository has no record of it.
- **part MRG-5#1** "agent-bot push to `main` and to `integration/*` refused by the platform" — the same: the platform's push rule is a live act, and the row says so; what is missing is the written observation (a `git push` refused from the agent-bot account, the audit-log line) in the plan's gaps.
- **part MRG-5#2** "step PR with red CI not merged" — a test that a PR with a red required check cannot be merged (a host double that enforces the branch protection), or the live observation.
- **part MRG-5#5** "R14: the pinned check that runs is `main`'s, not the PR's (S0)" — a test of the pinned check reading `main`'s workflow, or the live observation; `.github/workflows/ci.yml` runs the checks but no node asserts which copy a pinned check runs.

None of these can be red on this machine: they are platform acts. Their rows should say LIVE ONLY with the exact command, as MRG-5#0's note already does.

## Tally

| verdict | parts |
|---|---|
| **HOLDS** (cut + the node's own red line) | part LED-4#6, LED-4#7, LED-4#8, LED-4#9, PUB-1a#1, PUB-1a#2, STO-1#7, STO-4#1, STO-6#3 — **9** |
| **NOT PROVEN** | part STO-6#4 (no product carrier; the rule is the test's own helper), MRG-1#2, MRG-5#1, MRG-5#2, MRG-5#5 (no node) — **5** |

Two notes for the registry, not repairs of the product: PUB-1a#1's row should name `test_counts.py::Registration.test_a_count_without_a_script_is_rejected` and drop `PublishCount` (green under the cut); PUB-1a#2's sentence is wider than any one line — the corpus, the derived corpus and the generated files each decide, and cutting one leaves the nodes green.

DONE
