Registry numbering (a mapping line added when the registry read this file; no review word is changed): this file labels its rows one lower, so `MRG-3#4` is the registry's `MRG-3#5`.

# audit-ja2 — the parts nobody had judged (r19)

Tree: my own copy at `origin/step/S3-train10` = `61886585`, `PYTHONPATH`/`PYTHONHOME`
unset, `review/m83.sh`, one method per process, `git checkout --` after each cut
(tree clean after every run). Table: `judge/audit-ja.py`, the `r19` entries.

**Passed to the lead — my own earlier approvals, named as asked:** `CTL-2#0`
(audit-1, r12: "empty and long-path input fail with count" — I cut
`test_gate_base.py`'s empty/long-path refusals and signed HOLDS), `CTL-5#5`
(reread-J-a3, r15: both halves), `LED-4#1` (reread-J-a3, r15: both halves),
`MRG-2#2` (audit-1: the cheapest-first node), `CTL-7#1` (audit-1: the
foreign-rule-file node), `LED-3#1` (audit-1: the spool-supplied receipt). The
Lead's "one you approved yourself" is among these six; `CTL-2#0` is the one in
this batch he named. `CLO-4#0` is J-b's own test, not mine: judged below.

## The eleven

| part | plan's words | shipped carrier (mine) | cut | result, literally | verdict |
|---|---|---|---|---|---|
| part CTL-5#0 | "same-tree flip quarantined" | `core/quarantine.py:185-187` (`same_tree_flip` when no serial entry) — read by the A/B gate `core/sprint_ab.py:511` | `if entry is None:` → `if False:` (a flip with no serial entry falls to `undecided`) | `Flip` Ran 4 tests in 0.050s \| **FAILED** rc=1 | **HOLDS** |
| part CTL-8#1 | "global-file write denied" | `core/paths.py:289` (`resolve`: an agent rule file other than the repo's own root is `agent_rule_file`) — the write-path source every role uses | the `agent_rule_file` refusal → `return target` | first the worker branch (`:287`) alone: `AllowlistTest` Ran 5 tests in 0.169s \| **OK**; then the allowlist refusal: Ran 5 tests in 0.152s \| **FAILED** rc=1 | **HOLDS** (the global rule file's own refusal is what the node reads; the worker variant is beside it) |
| part GOV-5#0 | "dead route fails preflight" | `packages/arguspilot/gov/seats.py:324-326` (`preflight`: a leg whose model is not in the live catalog is `dead_leg`) | `elif leg.model not in roster:` → `elif False:` | first `problems = _host_gate(...)` → `[]`: `Route.test_a_dead_route_fails_preflight` Ran 1 test in 0.237s \| **OK**; then the roster branch: Ran 1 test in 0.195s \| **FAILED** rc=1 | **HOLDS** (the dead route the node plants is the catalogue leg, not the host gate) |
| part GOV-6#5 | "injected free space below the 50 GB floor pauses dispatch in one tick" | `core/quota.py:122-124` (`decide_tick`: at or below the floor a `disk_floor` reason pauses) | the reason's term renamed `"disk_floor"` → `"disk_floor_spare"` (the tick's pause reads the term) | `TickTest` Ran 13 tests in 0.055s \| **FAILED** rc=1 | **HOLDS** |
| part LED-2#1 | "a failed schema change brings the old release back" | `core/state_schema.py:2548-2549` (`upgrade_with_copy` migrates a **copy**, the original stays byte-identical) | `copy = path.with_name(...)` → `copy = path` (migrate the original in place) | `SchemaChange.test_the_old_file_stays_after_a_failed_migration` Ran 1 test in 0.717s \| **OK** rc=0 | **TEST MISSING** — with the migration running on the original the node is still green, because the broken migration fails before it writes: the node's "old file unchanged" holds either way and cannot tell the copy from the original. **Words left without a test:** "brings the old release back" as a copy/restore rule — nothing shows the old file would have survived a migration that *does* write before it fails |
| part LED-6#3 | "OM1 replay: evidence pass reported incomplete with the 44 uncovered messages and the undumped window" | `core/owner_coverage.py:421-423` (the plan's recorded uncovered ids are marked on the report) | `report.recorded_uncovered = [...]` → `[]` | `PlanNames.test_the_plan_recorded_uncovered_ids_are_marked` Ran 1 test in 0.034s \| **FAILED** rc=1 | **HOLDS** for the marking; the words' "44 uncovered messages and the undumped window" are the replay corpus's own numbers, not this node's (the record is the test's data — its own note says so) |
| part MRG-3#4 | "the failing PR ejected and the rest merged" | `core/merge_train.py:1980-1982` (`_bisect_and_eject` on a red composition) — but the named node's eject is the **conflict-apply** one (`test_wire_d::LandThroughTheTick`: pr/2 cannot be applied) | `if red:` → `if False:` (no red ejection) | the named node `LandThroughTheTick.test_a_conflicting_pr_is_ejected_and_the_rest_lands` Ran 1 test in 36.500s \| **OK** rc=0; the **right** node with the same cut, `test_third_pr_ejected_with_its_dependent_and_the_rest_land` Ran 1 test in 24.528s \| **FAILED** rc=1 | **CITATION** — the red-ejection rule is not what the cited node drives (a conflicting PR is ejected at the apply step); the node that does red under the cut is `core/tests/test_merge_train.py::test_third_pr_ejected_with_its_dependent_and_the_rest_land` |
| part STO-4#1 | "synthetic key in host transcript -> incident, custody blocked" | `core/outbound_gate.py:192-197` (`lane_refusal`: an open incident blocks the lane; the dispatch asks it at `gov/dispatch.py:1106`) | `if not mine: return None` → `if True: return None` | first the gate's own `_lane_on` branch: `Scan.test_a_synthetic_key_opens_one_incident_and_blocks_the_lane` Ran 1 test in 6.708s \| **OK**; then `lane_refusal`: Ran 1 test in 6.018s \| **FAILED** rc=1 | **HOLDS** (the block the node reads is the dispatch's `lane_refusal`, not the gate's write path) |
| part CLO-4#0 | "reconcile flags drift in one tick" (J-b's own node — I judge it) | `packages/arguspilot/closure_drift.py:323` (`_judge`: the done category) and the tick's stage `gov/tick.py` | `if category == "done":` → `if False:` (no done-category drift is ever flagged) | `DoneDrift.test_a_tracker_closed_word_beside_a_ledger_done_is_done_outside` Ran 1 test in 6.182s \| **FAILED** rc=1 | **HOLDS** (a cut different from the one in my r17 row: the category branch, not the two-word equality) |
| part LED-4#9 | "after the restart one remote object and one completed row exist" | `core/remote_writes.py:1084-1086` (`answer_required` and no read-back → `_unanswered`, never confirmed) | `if _answer_required(...) and not str(...).strip():` → `if False:` (a withdrawal is settled without the host's answer) | `TheWithdrawalKill.test_bitbucket_never_confirms_a_withdrawal_it_did_not_hear_back_from` Ran 1 test in 1.401s \| **FAILED** rc=1 | **HOLDS** |
| part PLN-3#0 | "covered boundaries: governor kill during a write, hang, kills at fixed fixture states (R16" | `core/remote_writes.py:1121-1122` (the lookup lands the killed write at the settle) | `return self._land(stored, reading.found, current, ...)` → `_doubt(...)` | `Legs.test_the_remote_kill_leaves_one_comment_and_the_lookup_settles_it` Ran 1 test in 20.579s \| **FAILED** rc=1 | **HOLDS** — the same line J-b cut for his PLN-3#1 row; the second named node (the hang) was not cut here, and the words "kills at fixed fixture states" are the replay suite's, another row's |

## Counts

Eleven judged: **HOLDS 9** (`CTL-5#0`, `CTL-8#1`, `GOV-5#0`, `GOV-6#5`, `LED-6#3`,
`STO-4#1`, `CLO-4#0`, `LED-4#9`, `PLN-3#0`),
**CITATION 1** (`MRG-3#4` → `test_third_pr_ejected_with_its_dependent_and_the_rest_land`, red under the same cut),
**TEST MISSING 1** (`LED-2#1`, words named), **PRODUCT WRONG 0**. Six named as my
own earlier approvals: `CTL-2#0`, `CTL-5#5`, `LED-4#1`, `MRG-2#2`, `CTL-7#1`,
`LED-3#1`.

Tree after the last run: clean (`git status --porcelain` empty), at `61886585`.

DONE
