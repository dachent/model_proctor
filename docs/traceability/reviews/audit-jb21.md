The labels are the registry's own 1-based ones, as the audit says of itself.

# J-b r21 → r31 — plants for CTL-1#7/#8, and PLN-2#2 again

Base: own detached checkout at `37d15a9d` (`step/S4-train2`); fetch first. I wrote none of these tests. Labels are the registry's 1-based ones. One plant or cut at a time, the named file run **whole**, every plant removed and every file restored, then run green; `git status` empty at the end. Both `PYTHON*` names unset, one process at a time. No commit, no push, no network but the fetch; no machine path or real name below. The Kimi, Claude and Codex skills folders were listed by name before and after the whole run: **identical**. Drivers: `judge/jb22_plants.py`, `jb22_delta_probe.py`, `jb22_pln2.py`, `jb22_pln2b.py`; raw runs in the judge's scratch folder.

## The plants replace the cut, because the rule is the CI check

Both CTL-1 rules live in `core/tests/test_shipped_callers.py` — `walk`, `result_unused`, `refused`, `registry_deltas` — and CI runs that file; there is no product function to cut. So each plant below changes the **shipped tree**, one plant at a time, and the named file is run whole. Plainly, for both parts: **the refusal is a red CI check, not a product refusal** — nothing in the product refuses an unreached or unused-result module at run time.

## Table

| part id | part text | node | plant / cut | red line | verdict |
|---|---|---|---|---|---|
| part CTL-1#7 | "R11: a module reached but with its result unused is refused (no declared delta in the A/B)" | `core/tests/test_shipped_callers.py::TheTree.test_a_module_reached_with_its_result_unused_declares_its_delta` | (c) plant `core/planted_jb21_used.py` with `def value()`, imported and called bare in `packages/arguspilot/ops.py` (a shipped entry point), no delta | `Ran 16 … FAILED (failures=1)` — `FAIL: test_a_module_reached_with_its_result_unused_declares_its_delta (test_shipped_callers.TheTree)` | **PARTLY** |
| part CTL-1#7 | same | same | (d) the same plant plus a control in `docs/controls/registry/` whose `delta` names the module — "must be green" | `Ran 16 … FAILED (failures=1)` — **the same node red**; the probe: without the delta `unused=[core/planted_jb21_used.py] refused=[…]`; with it `unused=[core/planted_jb21_used.py] **refused=[]**` | — (the finding: the delta clears the refusal, not the node) |
| part CTL-1#8 | "test-only module" | `core/tests/test_shipped_callers.py::TheTree.test_every_shipped_module_is_reached_named_or_owed` | (a) plant `core/planted_jb21_orphan.py`, imported by nothing | `Ran 16 … FAILED (failures=1)` — `FAIL: test_every_shipped_module_is_reached_named_or_owed (test_shipped_callers.TheTree)` | **PROVEN** |
| part CTL-1#8 | same | same | (b) the same module imported by a test file only (`core/tests/test_paths.py`) | `Ran 16 … FAILED (failures=1)` — the same node red: a test's import is loading, not calling | **PROVEN** |
| part PLN-2#2 | "generated plan challenged and sent back once in S-E2Eb, on recorded council outputs" | `packages/arguspilot/tests/test_gov_planner.py::Others.test_not_converged_pages_once_with_the_findings_and_holds` | the condition's key reuse `gov/pages.py:158` → `if False:`, the planner's done-guard `gov/planner.py:502-503` → `if False:`, and the hold gate `gov/planner.py:439` → `for one in ():` | `Ran 1 … FAILED (failures=1)` — `FAIL: test_not_converged_pages_once_with_the_findings_and_holds (test_gov_planner.Others)`; `AssertionError: 2 != 1` at `test_gov_planner.py:339`, the second tick's page count | **PROVEN** |

Baselines, whole files: `test_shipped_callers` `Ran 16 … OK`; `test_gov_planner` `Ran 21 … OK`. After the plants were removed and the cuts restored, both files `OK` again; tree clean.

## CTL-1#7 — why PARTLY

The unused-result detection is real and red on the cited node (c). But the part's own words are "**no declared delta**": the exception is the delta. Plant (d) gives exactly that — a declared delta with a reason and a text — and the cited node **stays red**, because its first assertion is the exact measured set (`["core/contract_suite.py"]`), which no delta changes. The probe shows the split plainly: with the delta `refused(...)` is empty (the rule is satisfied) while `result_unused(...)` still lists the planted module. The declared-delta exception is shown only by `Walker.test_a_declared_delta_is_the_exception_and_nothing_else`, which builds its own temporary tree and is **not** a node of #7. So the check cannot be green with a declared delta on the tree it pins: the part is PARTLY.

## CTL-1#8 — PROVEN

Both plants red the cited `test_every_shipped_module_is_reached_named_or_owed`: a module nothing imports, and the same module imported by a test file only (the checker's own rule: an import proves loading, not calling). The check is the CI file, so the refusal is a red CI run; no product refuses anything.

## PLN-2#2 — the repeat and the cited pair

**The repeat.** S5's outermost carrier is the condition's key reuse (`gov/pages.py:158`, `open_condition`): with it off, and with the planner's done-guard and hold gate off so the held request is worked again, the named node falls on its **second** tick, `AssertionError: 2 != 1` — two pages under `bvh:page:planner_not_converged:…`. Restored, the node is `OK` (`Ran 1 test in 9.9 s`), and the file whole is `OK`. The other five carriers S5 lists (`posted`, `spilled_key`, the writer's settled key, its retry look-up; the inner three were already green alone here) are not re-cut: the point of the combined cut is that the outermost key reuse is the carrier, and it reds.

**The cited pair, together.** `Redrafts.test_objections_make_a_second_draft_with_them_then_a_pass_is_dispatched` shows the challenge's *content path*: round one carries no objection, the council's finding appears word for word in the second brief, a PASS follows, one draft per round, and the lane starts. `GeneratedPlan.test_the_sent_back_plan_is_not_dispatched_and_the_revision_is` shows the *count and the record*: the challenge ran on the recorded outputs (`challenge_rc 0`, verdict FAIL or NOT CONVERGED), and of the two published texts exactly one was sent back — the draft; the revision was approved. Together they do show "challenged and sent back once, on recorded council outputs". Each has a cut on record (the registry's note for the part: audit-neon row 58 dropped the objections at `gov/planner.py` and `Redrafts` went red, and made `approved = True` in `core/plan_publish.py` and `GeneratedPlan` went red) — on record, not re-run here. The **named node** I cut adds the page half ("the same page on the next tick"), which the plan's words do not contain; the registry already records that as a limit, not a claim for the clause. So the text is shown by the cited pair; the page-once half is an extra, and my combined cut reds it.

## Counts

- Parts: 3 rows for 3 parts (CTL-1#7 twice for its two plants); plants 4, cut 1
(three carriers); the named file red in three of the plants/cuts and the same node red under (d) where the plant's "must be green" was expected.
- Verdicts: **CTL-1#7 PARTLY** (the delta clears the refusal, not the node),
**CTL-1#8 PROVEN**, **PLN-2#2 PROVEN** (cited pair; page half beyond the text).

`37d15a9dfefb005b8c5e34669aeb5a60105bdfc1`

DONE
