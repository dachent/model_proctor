The parts are the registry's own 1-based labels, as the audit says of itself; no numbering change was needed.

# J-b r20 → r30 — two fresh readings at S4-train2

Base: own detached checkout at `1d75f198` (`step/S4-train2`); fetch first. I wrote none of these tests. One cut at a time at the rule's root, the named file run **whole**, restored, run green, `git status` empty after each. Both `PYTHON*` names unset; one test process at a time. No commit, no push, no network but the fetch; no machine path and no real name below. The Kimi, Claude and Codex skills folders were listed by name before and after the whole run: **identical**. Driver: `judge/jb21_cuts.py`; raw runs in the judge's scratch folder.

## Table

Part ids are the registry's 1-based labels as the report prints them.

| part id | part text | node | cut (file:line, what) | red line | verdict |
|---|---|---|---|---|---|
| part CTL-1#7 | "R11: a module reached but with its result unused is refused (no declared delta in the A/B)" | `core/tests/test_shipped_callers.py::TheTree.test_a_module_reached_with_its_result_unused_declares_its_delta` | (a) `test_shipped_callers.py:421-422` `result_unused`'s return → `[]` (the measurement names nothing); (b) `test_shipped_callers.py:478-481` `refused`'s return → `[]` (nothing is refused for an undeclared unused result) | (a) `Ran 16 … FAILED (failures=4)` — `FAIL: test_a_module_reached_with_its_result_unused_declares_its_delta (test_shipped_callers.TheTree)` (+ three Walker nodes); (b) `Ran 16 … FAILED (failures=1)` — `FAIL: test_a_declared_delta_is_the_exception_and_nothing_else (test_shipped_callers.Walker)`; the **named TheTree node stayed green** | **PARTLY** — see below |
| part PLN-4#1 | "rows in S-PLN" (a pointer; its note names the clause "a forged or stale assignment is refused" and the two Minted nodes) | `packages/arguspilot/tests/test_gov_mint.py::Minted.test_an_assignment_a_lane_signed_itself_is_refused`; `::Minted.test_an_old_assignment_is_refused` | forged: `core/assignment.py:448` `if not hmac.compare_digest(_sign(key, body), signature):` → `if False:` (any signature parses as the governor's); stale: `core/assignment.py:626` `if moment >= expires:` → `if False:` (an expired assignment is not refused) | forged: `Ran 5 … FAILED (failures=1)` — `FAIL: test_an_assignment_a_lane_signed_itself_is_refused (test_gov_mint.Minted)`; stale: `Ran 5 … FAILED (failures=1)` — `FAIL: test_an_old_assignment_is_refused (test_gov_mint.Minted)` | **PROVEN** |

Baselines, whole files: `test_shipped_callers` `Ran 16 … OK`; `test_gov_mint` `Ran 5 … OK`. Every cut restored: both files `OK` again, tree clean.

## Why CTL-1#7 is PARTLY

The rule's carrier is the test file itself — the analyzer (`result_unused`, `delta_problems`, `refused`, `shipped_modules`, the registry-delta reader) lives in `core/tests/test_shipped_callers.py`, and CI runs it; there is no product function for this control to call. The clause has two halves:

- **"a module reached but with its result unused"** — cut (a) reds the named
node: the measurement is the node's own subject, and it pins the exact set (`["core/contract_suite.py"]`) with the instruction not to widen the rule.
- **"is refused (no declared delta)"** — cut (b) leaves the named node **green**:
it asserts `refused(...) == []` on a tree where nothing is refused, so the refusal list can be emptied and the node does not notice. The refusal half is shown by `Walker.test_a_declared_delta_is_the_exception_and_nothing_else`, which is a node of the **next** part (CTL-1#8 at the registry's 1-based labels), not of #7. A cut that stays green is the finding: the named node measures the set, it does not show the refusal.

The review on record for #7 (`second-s3d.md`) is older than this test source; on this head the measurement half holds and the refusal half is cited to the wrong part.

## Why PLN-4#1 is PROVEN

The registry text for the part is a row pointer, and its note names the clause through the two Minted nodes. Both nodes drive the **shipped** verifier — the runner's `verify-assignment` command, `cmd_verify_assignment` → `core/assignment.verify` → `parse` — not a helper:

- forged, `assignment.py:448` (the HMAC comparison): a text signed with a lane's
own key parses as the governor's, and the node's `assertEqual(code, 4)` / `grant_missing` fails;
- stale, `assignment.py:626` (the expiry): a future clock no longer refuses the
expired assignment, and the node's `assertEqual(code, 4)` / `grant_expired` fails.

Two halves, two cuts, each red on its own node; both green after restore.

## Counts

- Parts: 2; cuts: 4 (two per part); three red on their named node, one green on
the named node (the CTL-1#7 refusal half) — stated as the finding.
- Verdicts: **CTL-1#7 PARTLY**, **PLN-4#1 PROVEN**.

`1d75f198ed231272920e22739567e15677bdb558`

DONE
