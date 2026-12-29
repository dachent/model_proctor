# audit-jc8 — the eight parts owed a fresh reading, at origin/step/S3-train11 8dbb9f28

The rows below number each part from 0; the registry numbers from 1. This file's `AB-1#1` is the registry's `AB-1#2`, `AB-1#10` is `AB-1#11`, `CLO-1#2` is `CLO-1#3`, `CLO-1#3` is `CLO-1#4`, `CLO-3#0` is `CLO-3#1`, `CLO-3#1` is `CLO-3#2`, `AUT-2#0` is `AUT-2#1` and `AUT-2#1` is `AUT-2#2`.


My own worktree, each cut reverted, tree at `?? _read/` only, both `PYTHON*` bytecode names unset, one test process at a time.

**All eight: red on my cut**, each at the line named below. Four of them have a sentence wider than the node that answered — listed after the table.

| part | node (the one that answered) | cut at the root | literal result |
|---|---|---|---|
| part AB-1#1 | `test_done_ask.py::Verdict.test_a_done_without_a_verdict_or_a_waiver_is_refused` | `packages/arguspilot/done_ask.py:512` `if not record.verdict_id:` → `if False:` | `Ran 1 test in 0.686s / FAILED (failures=1)` |
| part AB-1#10 | `test_closure_record.py::Current.test_a_record_naming_no_verdict_and_no_waiver_is_not_current` | `packages/arguspilot/closure_record.py:536` `elif not tuple(record.waiver_ids or ()):` → `elif False:` | `Ran 1 test in 0.348s / FAILED (failures=1)` |
| part CLO-1#2 | `test_closure_invalidate.py::Amend.test_an_amended_item_clears_the_record_and_refuses_done` | `packages/arguspilot/closure_record.py:491` `if wanted != given:` (the acceptance text's hash) → `if False and ...` | `Ran … / FAILED (failures=1)` — `test_an_amended_item_clears_the_record_and_refuses_done (test_closure_invalidate.Amend)` |
| part CLO-1#3 | `test_closure_invalidate.py::Down.test_a_text_changed_while_the_governor_was_down_withdraws_the_ask` | the same line | `FAILED (failures=1)` — `test_a_text_changed_while_the_governor_was_down_withdraws_the_ask (test_closure_invalidate.Down)` |
| part CLO-3#0 | `test_closure_residual.py::Residual.test_an_unowned_residual_refuses_close` | `packages/arguspilot/closure_residual.py:730` `... if not one.owned)` → `and False` | `Ran … / FAILED (failures=1)` |
| part CLO-3#1 | `test_closure_invalidate.py::Findings.test_a_finding_absent_from_the_close_request_refuses_close` | `packages/arguspilot/closure_invalidate.py:544` `absent = tuple(...)` → `()` | `Ran … / FAILED (failures=1)` |
| part AUT-2#0 | `test_ops_b_owner_channel.py::OwnerChannel.test_5_a_strangers_go_is_relayed_and_releases_nothing` | `packages/arguspilot/gov/owner_channel.py:1175` `owner_lines.acts_in(comment, author_id=owner)` → `author_id=author` (a stranger's line counts as an act) | `Ran 1 test in 15.446s / FAILED (failures=1)` |
| part AUT-2#1 | `test_gov_scope_gate.py::ScopeText.test_a_scope_document_that_moved_stops_the_start_naming_it` | `packages/arguspilot/gov/scope_gate.py:177` `if not approved:` → `if False and not approved:` (the pin's digest stops deciding) | `Ran 1 test in 11.270s / FAILED (failures=1)`; the positive twin `test_the_scope_text_the_pin_approved_lets_the_item_start` stayed `OK` (11.5 s) |

## Nodes named for a part that did not red under the part's own cut

- **part AB-1#1's second node, `test_closure_record.py::Verdict` (class)** stayed `OK` under two cuts at the record's verdict rule: `closure_record.py:536`'s waiver branch, and `:725` `if bool(sprint) == bool(verdict_id):` → `if False:` (`Ran 3 tests in 0.536s / OK`). The class's `test_no_verdict_is_refused` refuses through another carrier (the verdict reader's own not-usable answer), so it does not show the `_verdict` branch. The sentence of AB-1#1 is shown by the `done_ask` node above; the class is a second carrier of "a Done with no usable verdict is refused", not of this line.
- **part AUT-2#0's other two nodes** (`test_2_a_go_after_the_placing_line_releases_it`, `test_11_a_shared_account_takes_nothing_and_writes_one_answer`) stayed `OK` under the author cut — expected: they carry the other half of the rule (an owner's GO that does release; a shared login that answers once). They are not shown by my line.

## Parts whose sentence is wider than the node that answered

1. **part AB-1#1** — "Done without A/B verdict **or waiver** refused": the node shows the refusal without a verdict; that an owner's per-item waiver lets the Done through is not in it (`test_closure_record::Verdict.test_a_waived_verdict_issues_with_its_waiver_ids` is the node for that half, and it did not red under the record's waiver cut — so the waiver half rests on the record's issue path, not on the current check).
2. **part AB-1#10** — the same sentence with the `Current` node; its "or waiver" half has the same gap.
3. **part CLO-1#2** — "cleared **and Done refused, the current record twin closes**": the node shows the cleared-and-refused half; the twin (`test_the_current_record_twin_closes`) is the positive and stays green under the cut by design.
4. **part CLO-1#3** — "**at the next start**": the `Down` node shows the withdrawal in the store; the governor's own next-start path is named by `test_gov_closing_way.py::TextMoved` and `test_gov_dispatch.py::Complete`, which I did not cut here.
5. **part AUT-2#0** — "**R1 alarm**; non-owner ruling rejected": the alarm half has no node in this part's list; the nodes show the channel's acceptance rules only.

## To repair

- **part AB-1#1 / AB-1#10**: the waiver half has no node that reds at the rule (`closure_record`'s waiver branch is reached only by `Current`); add a case that issues with a waiver and then amends the item, or name `test_a_waived_verdict_issues_with_its_waiver_ids` in the row. **S.**
- **part AUT-2#0**: the "R1 alarm" half needs its own node or a written live-only line. **S.**
- **part CLO-1#3**: cut the two governor-path nodes (`TextMoved`, `Complete`) at `check`'s withdrawal to show "at the next start". **S.**

DONE
