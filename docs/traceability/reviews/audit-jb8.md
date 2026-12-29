# audit-jb8 — J-b's fresh reading of seven parts at 8dbb9f28

The rows below number each part from 0; the registry numbers from 1. This file's `CFG-1#0` is the registry's `CFG-1#1`, `CFG-2#1` is `CFG-2#2`, `CFG-2#4` is `CFG-2#5`, `CFG-2#5` is `CFG-2#6`, `TRK-1#0` is `TRK-1#1`, `TRK-1#1` is `TRK-1#2` and `TRK-1#2` is `TRK-1#3`.


Tree: my own copy, detached at `origin/step/S3-train11` = `8dbb9f28`, `git status --porcelain` empty before and after every cut; both `PYTHON*` names unset; one test process at a time through `review/m83.sh`; every cut restored. Runs: `jb8_cuts.py` (a path line is redacted for this public copy) (same file, same line, replayable).

The fresh reading was owed because O36 r40 (`a76a3b66`) removed the length bound from `KEY_PATTERNS`/`KEY_ALPHABET` and moved the settings read. Each cut below is at the shipped root, not at the node.

## The seven

| part | cut (shipped root) | node, literal | verdict |
|---|---|---|---|
| part CFG-1#0 | `core/project_config.py:452` `if isinstance(tracker["kind"], (list, tuple)):` → `if False:` | `test_project_config.py::Tracker` `Ran 3 tests in 0.050s` `FAILED (failures=1)` | **RED** — the two-provider list is accepted; the node names `tracker.kind` "exactly one provider". |
| part CFG-2#1 | `packages/arguspilot/bar/bar_evaluator.py:387` `if len(without) >= count:` → `if False:` | `test_bar_b.py::Override` `Ran 3 tests in 0.879s` `FAILED (failures=2)`; `test_bar_evaluator.py::Rule` `Ran 9 tests in 0.015s` `FAILED (failures=3)` | **RED** — with the necessity branch off, the outcome row no longer names the override/`met_without`, and the rule node's count cases fall. |
| part CFG-2#4 | `core/settings_preflight.py:794` the optional row's observed state → `"enforced"` | `test_settings_preflight.py::Optional` `Ran 2 tests in 0.343s` `FAILED (failures=1)` | **RED** — the "stated preference" tuple is wrong. |
| part CFG-2#5 | `core/settings_preflight.py:717` `if view.state == "unknown":` → `if False:` | `Mandatory::test_unreadable_after_retries` `Ran 1 test in 0.186s` `OK`; `Mandatory::test_a_configured_ref_no_read_answers_is_refused` `Ran 1 test in 0.199s` `OK`; `test_gov_settings_gate.py::Reading` `Ran 5 tests in 35.761s` `FAILED (failures=1)` — the failure is `test_a_setting_whose_outcome_is_not_shown_is_unknown_and_refuses` | **RED at the tick, GREEN at both preflight nodes.** The sentence is shown by the tick's `Reading.test_a_setting_whose_outcome_is_not_shown_is_unknown_and_refuses`; the two cited preflight nodes never reach the readable-but-unknown branch (they pass with it cut). No `Mandatory` method names that state — the tick node is the carrier. |
| part TRK-1#0 | `core/readiness.py:572` `for cycle in _cycles(blockers):` → `for cycle in ():` | `test_readiness.py::Board` `Ran 7 tests in 0.024s` `FAILED (failures=2)` | **RED** — the cycle's members and the hanger's named cycle both fall. |
| part TRK-1#1 | `core/readiness.py:531-533` (`row is not None and reason == BLOCKER_NOT_READ` → `if False:`; `return BLOCKER_UNKNOWN` → `return None`) | `test_readiness.py::test_an_unreadable_blocker_blocks_its_dependent` `Ran 1 test in 0.010s` `FAILED (errors=1)` — `IndexError` at `test_readiness.py:227` `answer.blocked[0]`; `test_wire_readiness.py::Blocked` `Ran 4 tests in 29.756s` `FAILED (failures=1)` | **RED** — with the unreadable blocker read as complete the dependent is no longer blocked, so the core node finds no `blocked` row at all (its assertion line is not reached), and the tick node's one case falls. |
| part TRK-1#2 | `core/readiness.py:380` `if agreeing >= 2:` → `if agreeing >= 1:` | `test_readiness.py::Scan` `Ran 13 tests in 0.057s` `FAILED (failures=7, errors=1)` | **RED** — one read settles the board; the paging/agreement cases fall. |

## Parts whose sentence is wider than what the node shows

- **part CFG-2#5** — "an outcome that cannot be shown is UNKNOWN and **refuses dispatch**": the two cited `Mandatory` nodes are **green** with the unknown branch cut; only the tick's `Reading` node shows it. The sentence is wider than its preflight half, and the registry's pair does not carry it.
- **part TRK-1#1** — "403/404 blocked": both nodes use one generic unreadable blocker; no node names a 403 or a 404, so the codes in the sentence are wider than the reason the nodes assert.
- **part TRK-1#2** — "all pages read": the node shows the core scan's page loop and the two-read agreement; the *adapter's* paging (the real tracker's pages) is not the node's — the board it scans is the fixture's.
- **part TRK-1#0** — "cycle refused": the nodes show the readiness board naming the cycle's members and the hanger; no node shows a dispatch being refused.
- **part CFG-2#1** — "against the approval rule **as the repo has it**, no count assumed": the nodes read a fixture's rule; "as the repo has it" (the repository's own settings) is not shown.
- **part CFG-2#4** — "…and the project runs": the node shows the preflight's report and the optional row; "the project runs" is wider than the report.
- **part CFG-1#0** — "mixed providers refused": the node shows a list-valued `tracker.kind`; "mixed" across the config (two provider blocks) is wider, and r40's key-alphabet change is exercised by other nodes in the same class, not this one.

## Summary

All seven cut rules still redden a named node on the shipped path (CFG-2#5 only at its tick node; TRK-1#1's core red is an `IndexError` where the rule's effect — the dependent no longer blocked — leaves the assertion nothing to read). Six of the seven sentences are wider than what their nodes show; CFG-2#5's preflight pair does not show the branch it is cited for.

DONE
