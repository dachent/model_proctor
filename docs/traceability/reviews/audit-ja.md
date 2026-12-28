# audit-ja — the proof list, my share (key "J-a", 39 parts)

Tree: my own copy at `origin/step/S3-train10` = `61886585`, clean before and after
every cut (mutations only, put back with `git checkout --`). Runner `review/m83.sh`
with `PYTHONDONTWRITEBYTECODE` and `PYTHONPYCACHEPREFIX` unset, one test process at
a time, single nodes where a class was cited. Table: `judge/audit-ja.py`.
Verdicts: **HOLDS** (the rule off at the SHIPPED carrier reds a named node) /
**CITATION** (green there, but another existing node reds — named) / **TEST
MISSING** (green, and no existing node reds it) / **PRODUCT WRONG** (the shipped
path contradicts the words — shown by a run).

**Passed to the lead, not judged (my own earlier approvals):** `AB-1#1`,
`AB-1#3`, `AB-1#8`, `AB-1#14`, `AUT-1#3`, `AUT-3#0`, `AUT-6#0`, `AUT-7#2`,
`CFG-1#0`, `CFG-2#2`, `CLO-1#0`, `CLO-2#0`, `COU-3#0`, `CTL-2#0` (audit-1, r12);
`LED-6#1`, `STO-1#2` (reread-J-a, r13); `LED-4#6` (reread-J-a3, r15); `GOV-5#3`
(reread-J-a2, r14, as GOV-5#4); `GOV-7#0` (reread-J-a, r13, as GOV-7#1);
`LED-2#4` (reread-J-a3, r15, as LED-2#5). **20 of the 39**, so 19 are judged here.

## First five judged

| part | plan's words (design/HARNESS_V3_PLAN.md) | shipped carrier (mine) | cut at that carrier | result, literally | verdict |
|---|---|---|---|---|---|
| part CTL-5#2 | §5 R24 row (plan 5, CTL-5): "a load-failed test moved to the `serial` list by a commit runs alone in CI and decides there" | `core/sprint_ab.py:511-517` — the A/B gate's flip decision passes `serial_entries=entries` to `quarantine.decide`; the gate is the shipped CI/command path. (The named node is `core/tests/test_quarantine.py::Serial`, a module test.) | `core/sprint_ab.py`: `serial_entries=entries)` → `serial_entries={})` — the shipped gate ignores the serial list | `Serial` Ran 9 tests in 0.059s \| **OK** rc=0 | **TEST MISSING** — the serial list is dropped at the shipped caller and the named node does not see it. No other node reds it: `git grep serial_entries` in `core/tests`/`packages/arguspilot/tests` finds only `test_quarantine.py` (the module) and `test_wire_b_calls.py:84`, which passes a literal `[]`. The words' half — that the commit's list reaches CI and decides there — has no node |
| part CTL-6#1 | §5 R9 (CTL-6, OM1-11): "a local validator that passes a platform-rejected fixture is not counted calibrated" | `core/gate_calibration.py:132-141` (a `rejected`/`accepted` sample counted `missed`), read by the shipped `core/control_registry.py --check` (CI) at `:616-617` | `if sample["platform"] == "rejected" and sample["local"] == "accepted":` → `if False:` — a platform-rejected sample a local validator passed is not a miss | `Calibration.test_a_gate_that_passes_what_the_platform_rejected_is_not_calibrated` Ran 1 test in 0.023s \| **FAILED** rc=1 | **HOLDS** |
| part CTL-7#3 | §5 OM1-19 row: "non-English turn halts output on that turn, counted as a model fault" | `packages/arguspilot/gov/turns.py:172-179` (`halted = rendered != text`, the turn's own record), reached by the tick's `_turns` | `halted = rendered != text` → `halted = False` | `Languages.test_the_project_languages_are_the_turn_policy` Ran 1 test in 27.219s \| **OK**; `TurnEnd.test_a_foreign_turn_halts` Ran 1 test in 44.391s \| **FAILED** rc=1; `Language.test_a_foreign_turn_halts_and_counts_a_model_fault` Ran 1 test in 0.005s \| **OK** | **PARTIAL** — the halt half holds (the tick's `TurnEnd` node reds). The "counted as a model fault" half is not shown by it: that node stayed green under the halt cut, so the counter is fed elsewhere and this cut does not reach it |
| part GOV-4#0 | §5 row 59 (GOV-4): "0 processes and tasks remain" | `packages/arguspilot/gov/upkeep.py:298-302` (`stop_module.stop(..., kill_started=killer if tree_now else None, ...)`) — the shipped stop | `kill_started=killer if tree_now else None,` → `kill_started=None,` — the recorded tree is never killed, so the zero cannot be read | `Cancel.test_the_stop_ends_the_tree_the_launcher_recorded` Ran 1 test in 67.792s \| **FAILED** rc=1 | **HOLDS** |
| part GOV-1#1 | §5 row 36 (GOV-1): "smoke run with injected work (R16; Rev 15: soak)" | the smoke legs themselves — `packages/arguspilot/tests/test_gov_smoke_legs.py:43` runs the governor as a process per leg; the shipped lines are whatever each leg exercises (here the tick's `started`/`woken`/`running`/`ready` collection, `gov/dispatch.py:723-727`) | `body[state].append(one)` → `pass` (a start is never reported) | pending (running) | pending |

## GOV-1#1, the fifth

`Legs` Ran 7 tests in 617.496s | **OK** rc=0 with `body[state].append(one)` → `pass`
(a start the tick performed is never reported). **TEST MISSING** — the words name a
run, not a rule: the named class is the smoke harness, and a shipped cut that
silently drops every start's report leaves it green, so the class does not read the
tick's own answer. No other node reds it.

## Judged so far: 5. Remaining in my share: 17, NOT YET JUDGED

`LED-3#3`, `MRG-2#0`, `MRG-3#1`, `MRG-4#2`, `PLN-1#1`, `PLN-3#2`, `PUB-1a#1`,
`RUN-2#1`, `RUN-3#0`, `SES-1#1`, `STO-3#1`, `STO-6#0`, `TRK-1#0`,
`per-id table#1` — plus the three passed to the lead (`GOV-5#3`, `GOV-7#0`,
`LED-2#4`).

This is where the turn ends: the five above are measured (four cut and run, one
with a 10-minute smoke class), the other fourteen carry no verdict yet because I
have not cut them at their shipped carriers and a verdict without that run would
be a guess. The table is saved after the five, as asked; **no DONE line** until
every line of `r17-mine.txt` has a verdict.

## The sixth and seventh

| part | plan's words | shipped carrier (mine) | cut at that carrier | result, literally | verdict |
|---|---|---|---|---|---|
| part LED-3#3 | §5 row 23 / R087: "receipt result supplied by a spool request refused" | `core/receipt_store.py:637-639` (`origin == "spool"` → `RECEIPT_SPOOL_SUPPLIED`), the store the governor's closure and the bar validate through | `if receipt.origin == "spool":` → `if False:` | `Receipts` Ran 9 tests in 22.065s \| **FAILED** rc=1 | **HOLDS** |
| part STO-3#1 | §5 row 12: "the direct file write probed and recorded (R20, 3.1) (R9: overwrite added)" | `core/paths.py:411-434` (`probe_write`: the write attempted, the record its result) | a fabricated record before the write: the probe records `possible`/`write` and never writes | `test_every_root_recorded` Ran 1 test in 0.582s \| **OK**; `test_a_refused_write_is_recorded_as_refused` Ran 1 test in 0.619s \| **FAILED** rc=1 | **PARTIAL** — the fabrication is caught by the denied-write node; `test_every_root_recorded` accepts a fabricated `possible` (it checks only that the outcome is `possible` or `refused`), so the "probed" half is shown by one node and not the other |

Judged: **7 of 39** (17 passed to the lead). **12 remain, no verdict yet:**
`MRG-2#0`, `MRG-3#1`, `MRG-4#2`, `PLN-1#1`, `PLN-3#2`, `PUB-1a#1`, `RUN-2#1`,
`RUN-3#0`, `SES-1#1`, `STO-6#0`, `TRK-1#0`, `per-id table#1`.

Still no DONE line: the remaining twelve have not been cut at their shipped
carriers, and a verdict without that run would be a guess.

## r18 — the twelve, judged

Every cut below is at the SHIPPED carrier (governor, bar, launcher, or the command a user starts), found with `git grep` and its callers read; the named nodes ran one method per process through `review/m83.sh`, `rc 97` never occurred.

| part | plan's words (§5 of design/HARNESS_V3_PLAN.md) | shipped carrier (mine) | cut | result, literally | verdict |
|---|---|---|---|---|---|
| part MRG-2#0 | "manifest derived from `ci.yml`" | `packages/arguspilot/bar/cli.py:167-172` — the prepush command a user starts: a required job with no step is red | `for job in one.uncovered():` → `for job in ():` | `MissingJob.test_a_required_job_with_no_step_turns_the_check_red` Ran 1 test in 0.274s \| **FAILED** rc=1 | **HOLDS** (the first cut, in `inventory.py:470`, stayed green: the refusal lives in the command, not the parser) |
| part MRG-3#1 | "R24: a test that reads the base ref through a helper, green in its PR, fails in the B run whose base is the frozen head" | `core/merge_train.py:1455` (`base_ref`) and `:1477-1478` (the run's remote base ref at `base_sha`) | two cuts: `base_ref = self.base_ref`, then the ref set to `sha` instead of `base_sha` | `DropTest.test_base_ref_test_green_in_its_pr_fails_on_the_frozen_base` Ran 1 test in 45.468s \| **OK** rc=0; then Ran 1 test in 44.877s \| **OK** rc=0 | **TEST MISSING** — the node asserts "the composed run is red" and the eject, not that the run's base is the frozen head: with the base ref pointed at the PR's own head the node is still green (the helper's red comes from either base). **Words left without a test:** "whose base is the frozen head" — nothing in the node pins the run's base commit |
| part MRG-4#2 | "a project whose only fault is on a configured `release/*` branch is refused with the branch named" | `core/settings_preflight.py:338-344` (`governed_refs`: every `release_refs` entry is read and judged) | `for ref in _refs("release", release):` → `for ref in ():` (the release refs never read) | `Mandatory.test_a_configured_ref_no_read_answers_is_refused` Ran 1 test in 0.245s \| **FAILED** rc=1 | **HOLDS** |
| part PLN-1#1 | "generated plan challenged and sent back once in S-E2Eb, on recorded council outputs (R17" | `packages/arguspilot/gov/planner.py:933-934` (only a council PASS publishes; anything else is sent back) | `if verdict == PASS:` → `if True:` (any verdict publishes) | `GeneratedPlan.test_the_sent_back_plan_is_not_dispatched_and_the_revision_is` Ran 1 test in 8.853s \| **OK** rc=0 | **TEST MISSING** — publishing a non-PASS verdict leaves the node green, so the node's "sent back" is not read from this branch. **Words left without a test:** "challenged and sent back once" and "on recorded council outputs" — the node does not red when the challenge is ignored |
| part PLN-3#2 | "stale restore, plan edit race, CI failure (repair), compaction resume, classified retry" | `core/plan_publish.py:349-355` (a home holding another's text is CONFLICT; nothing written) | `if side in (plan_home.OWNER, plan_home.STRANGER):` → `if False:` | `Publish.test_a_home_that_moved_since_the_plan_was_made_is_conflict` Ran 1 test in 0.389s \| **FAILED** rc=1 | **PARTIAL** — the plan-edit race holds. **Words left without a test here:** "stale restore", "CI failure (repair)", "compaction resume", "classified retry" — those are other rows' nodes; the two named nodes cover the race and the publish shape only |
| part PUB-1a#1 | "R11: a script that mis-totals the control corpus (duplicates, contrary and unclassifiable rows) is not registered" | `packages/arguspilot/counts.py:204-208` (a corpus whose own marks disagree with `expected.json` is refused) and `:208-211` (rows vs expected) | two cuts, each alone: `if counted != expected[shape]:` → `if False:`; then the rows/expected refusal → `if False:` | `Corpus` Ran 3 tests in 0.583s \| **OK** rc=0 (first cut); Ran 3 tests in 0.528s \| **OK** rc=0 (second) | **TEST MISSING** — neither mis-total refusal is read by the node. **Words left without a test:** "a script that mis-totals the control corpus (duplicates, contrary and unclassifiable rows) is not registered" — the node does not red when a mis-totalled corpus is accepted |
| part RUN-2#1 | "a brief of many lines arrives whole (digest read back) with its output file and limits" | `packages/arguspilot/brief.py:241-252` (the write, then the digest read back from the file) | half 1 "arrives whole": `path.write_bytes(document)` → `write_bytes(document[:-1])`; half 2 "digest read back": `digest = digest_of(path)` → `digest = expected` | half 1 `test_brief.py` Ran 11 tests in 2.003s \| **FAILED** rc=1; half 2 Ran 11 tests in 2.599s \| **OK** rc=0 | **PARTIAL** — "arrives whole" holds. **Words left without a test:** "digest read back" — a digest that is not read from the file stays green, so nothing shows the read-back |
| part RUN-3#0 | "seeded failed run (P4-25 shape) publishes nothing" | `packages/arguspilot/publish_gate.py:533` (a `fail` row stops the publish) | `if row["status"] == "fail":` → `if row["status"] == "failed":` (never matches) | `Gate.test_a_seeded_failed_run_publishes_nothing` Ran 1 test in 7.686s \| **FAILED** rc=1 | **HOLDS** |
| part SES-1#1 | "a child's name is `>> ` plus its parent's name" | `packages/arguspilot/session_host.py:230-234` (`title_for`: a child's title is the parent's with one more prefix) | `return NAME_PREFIX + parent_title` → `return parent_title` | `Titles.test_a_child_names_its_parent_by_id_and_title` Ran 1 test in 0.539s \| **FAILED** rc=1 | **HOLDS** (the first cut, at `child_sessions.py:278`, stayed green: the title is made in `title_for`) |
| part STO-6#0 | "outbound write blocked where the project's `data_policy` says so" | `core/outbound_scan.py:142-146` (`require_allowed`: the one refusal the writer's gate calls) | `if verdict.allowed is not True:` → `if False:` | `PolicyPairTest.test_fail_closed_policy_blocks` Ran 1 test in 0.047s \| **FAILED** rc=1 | **HOLDS** |
| part TRK-1#0 | "cycle refused" | `core/readiness.py:572` (`for cycle in _cycles(blockers):` — a cycle blocks its members and hangers) | `_cycles(blockers)` → `_cycles({})` | `Board.test_a_cycle_blocks_members_and_hangers` Ran 1 test in 0.016s \| **FAILED** rc=1 | **HOLDS** |
| per-id table#1 | "every #121 id has an AT" | `core/traceability_report.py:366-370` (`load_dispositions`: an id with no entry is a gap) | `data = _load_json(path, "dispositions")` → `data = {"dispositions": []}` | `CommittedData.test_a_committed_gap_is_named_and_never_counts_as_coverage` Ran 1 test in 0.257s \| **FAILED** rc=1 | **HOLDS** |

## The finished tally for my share (39 = 20 passed + 19 judged)

**HOLDS 10:** `CTL-6#1`, `GOV-4#0`, `LED-3#3`, `MRG-2#0`, `MRG-4#2`, `RUN-3#0`,
`SES-1#1`, `STO-6#0`, `TRK-1#0`, `per-id table#1`.
**PARTIAL 4:** `CTL-7#3` (the model-fault counter), `STO-3#1` (the fabricated
`possible` passes `test_every_root_recorded`), `PLN-3#2` (four of its words are
other rows'), `RUN-2#1` (the digest read-back).
**TEST MISSING 5:** `CTL-5#2` (the serial list dropped at the A/B caller),
`GOV-1#1` (the smoke run's own answer), `MRG-3#1` (the frozen base),
`PLN-1#1` (the challenge/send-back), `PUB-1a#1` (a mis-totalled corpus accepted).
**Passed to the lead, 20** (listed at the top), **no PRODUCT WRONG found.**

Every hollow part's left words are named in its row. Tree after the last run:
clean (`git status --porcelain` empty), at `61886585`.

DONE
