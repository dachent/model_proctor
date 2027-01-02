Registry numbering (a mapping line added when the registry read this file; no review word is changed): this file labels its rows one lower, so `GOV-1#4` is the registry's `GOV-1#5`; `PLN-3#4` is the registry's `PLN-3#5`.

# audit-jc5 — S5 r21's four codes and three nodes, the closing parts, the named MRG parts

Read at `c84a60f2` (n69), my own worktree, each cut reverted, `git status` back to `?? _read/`, both `PYTHON*` names unset, one test process at a time.

**Counts: 12 runs, 12 reds.** Owner_count's four codes (4/4), LED-4#7's new node (red with a limit), PLN-3#4, GOV-1#4, CLO-1#2, CLO-1#3, CLO-3#0, CLO-3#1. COU-4 and MRG-4 have **no named part** at this head; MRG-1 and MRG-5's five named parts still carry **no node**.

## (1) The four codes of `core/owner_count.py` (S5 r21, rows in `docs/controls/pending.json`)

O32 cut each rule; my cuts are at the code itself — the row's claim is "this refusal carries this code", so the code string is the claim's root. Each node red with its code changed only:

| code | my cut (`core/owner_count.py`) | literal result |
|---|---|---|
| `scan_required` | `:1483` `"scan_required"` → `"policy_refused"` | `Ran 1 test in 0.254s / FAILED (failures=1)` — `Codes.test_scan_required_is_the_code_of_a_close_with_no_screener` |
| `staging_unusable` | `:684` `"staging_unusable"` → `"custody_unwritable"` | `Ran 1 test in 0.237s / FAILED (failures=1)` — `Codes.test_staging_unusable_is_the_code_of_a_root_that_cannot_hold_it` |
| `staging_unreadable` | `:929` `"staging_unreadable"` → `"staging_changed"` | `Ran 1 test in 0.269s / FAILED (failures=1)` — `Codes.test_staging_unreadable_is_the_code_of_a_staged_file_that_changed` |
| `staging_held` | `:820` `"staging_held"` → `"staging_unusable"` | `Ran 1 test in 0.271s / FAILED (failures=1)` — `Codes.test_staging_held_is_the_code_of_a_file_another_close_holds` |

All four AGREE, and the rows' claim that they cannot leave `pending` (no `__main__`, `entry_point_problem` refuses one) is the code as it stands — the finding is O32's and it is right.

## (2) LED-4#7's new node

`test_gov_settle.py::KindsSettle::test_the_age_window_is_reached_without_a_competing_lease`. **AGREE with a limit.**

| cut | result |
|---|---|
| `core/remote_writes.py:1100` the `_answer_required(...)` gate → `if False and ...` (the settle never reaches `_unanswered`) | `Ran 1 test in 4.421s / OK` — a second doubt path gives the same answer |
| `:85` `SETTLE_SECONDS = 120` → `30` (a narrower window) | `Ran 1 test in 4.041s / OK` — the fixture's write is younger than 30 s |
| `:85-86` `SETTLE_SECONDS = 0`, `SETTLE_MINIMUM = 0` (no window at all) | `Ran 1 test in 4.258s / FAILED (failures=1)` |

So the node is bound by the **breadth** of the window and by the age branch (O32's cut), but not by the single path that reaches `_unanswered`: a narrower window keeps it green because the write is seconds old. The rule is shown; the node does not distinguish "the age rule held" from "a doubt was raised elsewhere" unless the window is zeroed. A fixture with a write older than a *narrowed* window would close that.

## (3) PLN-3#4

`test_tick_kill.py::KillAfterTheWrite::test_a_kill_inside_the_page_write_leaves_one_comment_one_row`. My cut: `core/remote_writes.py:998` `adapter.lookup_by_key(intent.key)` → `found = []` (the look-up answers nothing, without raising) → `Ran 1 test in 12.965s / FAILED (failures=1)`. **AGREE** — the restart's confirm needs the key's object, so the node now really holds the look-up (the r38 cuts at `begin`'s key dedupe were green; this one is not).

## (4) GOV-1#4

`test_gov_tick.py::Restart::test_a_restarted_governor_continues_the_ledger_and_closes_once`. My cut: `packages/arguspilot/gov/deadman.py:102` the record's `"stage": str(stage)` → `"stage": "tick"` (the beat's content, not its existence) → `Ran 1 test in 6.455s / FAILED (failures=1)`. **AGREE** — the node reads the beat's content now, and the `assertTrue(dict)` weakness of the old node is gone.

## (5) The closing parts (RECEIPT r35/r36)

| part | node | my cut | literal result | verdict |
|---|---|---|---|---|
| part CLO-1#2 | `test_closure_invalidate.py::Amend.test_an_amended_item_clears_the_record_and_refuses_done` | `packages/arguspilot/closure_record.py:491` `if wanted != given:` (the acceptance text's hash) → `if False and ...` | `Ran 1 test in 0.545s / FAILED (failures=1)` | AGREE |
| part CLO-1#3 | `Down.test_a_text_changed_while_the_governor_was_down_withdraws_the_ask` | the same line | `FAILED (failures=1)` | AGREE — one rule, two nodes: the text's hash is the amend's and the down-change's own fact |
| part CLO-3#0 | `test_closure_residual.py::Residual.test_an_unowned_residual_refuses_close` | `packages/arguspilot/closure_residual.py:730` `if not one.owned)` → `and False` | `Ran 1 test in 0.433s / FAILED (failures=1)` | AGREE |
| part CLO-3#1 | `test_closure_invalidate.py::Findings.test_a_finding_absent_from_the_close_request_refuses_close` | `packages/arguspilot/closure_invalidate.py:543` `absent = tuple(...)` → `()` | `Ran 1 test in 0.384s / FAILED (failures=1)` | AGREE |

One cut I tried first stayed green and is worth recording: `_moved`'s verdict branch (`closure_invalidate.py:286`) → `if False` leaves the Amend node **OK** — the amend moves through the text hash (`is_current`), not through the verdict branch. A reader who cut only that would wrongly conclude the node proves nothing.

## (6) COU-4, MRG-1, MRG-4, MRG-5

- **COU-4**: every part carries `checked_by` at this head — nothing is named again.
- **MRG-4** (bar/refs.py, drift): the same — every part checked.
- **MRG-1#1, MRG-1#2, MRG-5#1, MRG-5#4**: still no node and no note at this head; nothing to red, the gaps of audit-jc3 stand.
- **MRG-5#0**: no node, and the note now says the sentence is a platform act with its own way to see it (`git push` from the agent-bot account, the host's audit log) — LIVE ONLY, as it should be.

## To repair

1. **LED-4#7's node needs a fixture whose write is older than a narrowed window** (or the window zeroed is the only proof). **S–M.**
2. **MRG-1#1/#2, MRG-5#1/#4**: four parts still without a node or a written limit. **S** each.

DONE
