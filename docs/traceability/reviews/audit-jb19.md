The parts in the registry's own numbering: the audit's labels are 0-based, so its `CFG-2#1` is the registry's `CFG-2#2`, `LED-2#2` -> `LED-2#3`, `LED-3#1` -> `LED-3#2`, `STO-3#1` -> `STO-3#2`, `STO-3#2` -> `STO-3#3`.

# J-b r19 → r29 — fresh readings at S4-train1

Base: own clone detached at `0ab1077e` (`origin/step/S4-train1`); fetch first; merge-base with `f4f8945f` is **`f4f8945f`**. Reader only: one cut at a time at the rule's root, the named test file run **whole**, restored, run green, `git status` empty after every batch. `PYTHONDONTWRITEBYTECODE` and `PYTHONPYCACHEPREFIX` unset; one test process at a time. No network but the fetch, no `kvget`, no commit, no push; no machine path and no real name below. I wrote none of these tests.

The real skills folders were listed by name before and after the whole run (the Kimi, Claude and Codex skill folders): **identical**, no difference. Driver: `judge/jb20_cuts.py`, `jb20_cuts2.py`, `jb20_cuts3.py`; raw runs in the judge's scratch folder.

## Baselines (whole files, before any cut)

| file | result |
|---|---|
| `test_bar_evaluator` | `Ran 41 … OK` |
| `test_bar_b` | `Ran 33 … OK` |
| `test_state_commands` | `Ran 90 … OK` |
| `test_receipt_store` | `Ran 61 … OK` |
| `test_paths` | `Ran 63 … OK` |

## CFG-2#1 — "the governor's verdict is shown necessary against the approval rule as the repo has it, no count assumed (S5)"

Nodes: `test_bar_b.py::Override.test_the_outcome_row_names_the_override_and_its_account`, `::Override.test_the_shipped_check_verb_prints_it`, `test_bar_evaluator.py::Rule.test_the_rule_is_read_not_assumed`.

**Half 1, the rule is read (no count assumed).** Cut `packages/arguspilot/bar/bar_evaluator.py:487` `if rule is not None and rule.state == "read" and count is None:` → `if False:`. `test_bar_evaluator` whole: `Ran 41 … FAILED (failures=2)` — `FAIL: test_the_rule_is_read_not_assumed (test_bar_evaluator.Rule)` and `FAIL: test_an_unknown_setting_is_not_an_absent_rule (test_bar_evaluator.Jobs)`. `test_bar_b` whole: `Ran 33 … OK`. Restored; both `OK`.

**Half 2, the vote counted once (PR 207).** Two cuts, because the clause has two halves:

| cut | literal red |
|---|---|
| `bar_evaluator.py:497-498` `without = [one for one in counted if one not in set(cfg.get("governor_accounts") or ())]` → `without = list(counted)` (the host's listing of the governor's own vote is counted again before the `+1`) | `test_bar_evaluator` `Ran 41 … FAILED (failures=1)` — `FAIL: test_a_green_head_with_its_rule_met_is_approved (test_bar_evaluator.Pass)`; `test_bar_b` `OK` |
| `bar_evaluator.py:499` `if len(without) + 1 < count:` → `+ 2` (the governor's vote counted twice) | `test_bar_evaluator` `Ran 41 … FAILED (failures=1)` — `FAIL: test_two_needed_and_none_given_is_short_even_with_the_governor (test_bar_evaluator.Rule)`; `test_bar_b` `OK` |

Both restored, both files `OK`.

**Verdict: PROVEN.** The rule read and the vote counted exactly once are both real and both red. **Citation finding:** the two nodes that show the counted-once halves (`Pass.test_a_green_head_with_its_rule_met_is_approved`, `Rule.test_two_needed_and_none_given_is_short_even_with_the_governor`) are **not in the part's `test` list**, and the cited `Override` nodes never red under either count cut.

## LED-2#2 — "a change on ticket A leaves a request for ticket B valid"

Node `core/tests/test_state_commands.py::Revisions.test_a_change_on_ticket_a_leaves_b_valid`. Cut `core/grant_register.py:696` `total += _highest_seq(conn, "ticket", ticket_key, "revision")` → `None` (the revision taken over all tickets, not this one). `test_state_commands` whole: `Ran 90 … FAILED (failures=1)` — `FAIL: test_a_change_on_ticket_a_leaves_b_valid (test_state_commands.Revisions)`. Restored; `Ran 90 … OK`. **Verdict: PROVEN.**

## LED-3#1 — "agent cannot write receipts"

Nodes `core/tests/test_receipt_store.py::Spool.test_a_request_supplying_a_result_is_refused`, `core/tests/test_paths.py::PathResolveTest.test_custody_delete_and_overwrite_refused`.

| cut | literal red |
|---|---|
| `core/receipt_store.py:637` `if receipt.origin == "spool":` → `if False:` (a spool request may supply its result) | `test_receipt_store` `Ran 61 … FAILED (failures=2)` — `FAIL: test_a_request_supplying_a_result_is_refused (test_receipt_store.Spool)` and the frozen-contract node (`interface='ReceiptStore', call='issue', why='a spool request never supplies one'`); `test_paths` `OK` |
| `core/paths.py:303-304` the agent’s `if key in _GOV_ONLY:` → `if False:` (an agent may write the governor's roots, receipts included) | `test_paths` `Ran 63 … FAILED (failures=15)`, including `FAIL: test_custody_delete_and_overwrite_refused (test_paths.PathResolveTest) (op='write')` (and `overwrite`, `delete`, `rename`) and `FAIL: test_state_writes_refused_for_the_agent (test_paths.PathResolveTest)`; `test_receipt_store` `OK` |

Both restored, both files `OK`. **Verdict: PROVEN**, both halves. Small citation note: the receipts *root* half is the state-root node (`test_state_writes_refused_for_the_agent`), which the part does not cite; the cited custody node is custody, not receipts, and reds under the same cut.

## STO-3#1 — "the direct file write probed and recorded (R20, 3.1) (R9: overwrite added)"

Nodes `core/tests/test_paths.py::DirectWriteProbeTest.test_every_root_recorded`, `::DirectWriteProbeTest.test_a_refused_write_is_recorded_as_refused`. Cut `core/paths.py:415-416` `if not path.is_dir():` → `if True:` (every probe records `unknown` and writes nothing). `test_paths` whole: `Ran 63 … FAILED (failures=3)` — `FAIL: test_a_refused_write_is_recorded_as_refused (test_paths.DirectWriteProbeTest)`, `FAIL: test_a_root_recorded_possible_really_wrote (…)`, `FAIL: test_every_root_recorded (…)` — both named nodes among the reds. Restored; `Ran 63 … OK`. The shipped carrier is the probes stage (`gov/probes.channel_probe` → `paths.probe_write`); the node drives the same function directly. **Verdict: PROVEN.**

## STO-3#2 — "governor deletion without a manifest diff refused"

Node `core/tests/test_paths.py::CustodyManifestTest` (class). Cut `core/paths.py:316-318` the delete/rename custody condition → `if False:`. `test_paths` whole: `Ran 63 … FAILED (failures=3)` — `FAIL: test_a_diff_for_another_entry_does_not_open_this_delete (test_paths.CustodyManifestTest)` (and two more of the class). Restored; `Ran 63 … OK`.

The known limit is **still so at this sha**: the only product caller of `paths.resolve` is the loop controller, as `ROLE_OWNER`; no product file passes `ROLE_GOVERNOR`, and no shipped writer into custody calls `resolve` (the copy and place paths write the file system directly). The branch is reached only by tests that call `resolve` themselves. **Verdict: PARTLY** — the rule holds at its root and the node reds, but it is a check with no shipped caller.

## Counts

- Parts: 5; cuts: 8; every cut red on at least one named node (the two
counted-once cuts red un-cited siblings, stated above); every file green after restore; `git status` empty at the end.
- Verdicts: CFG-2#1 **PROVEN** (citation finding), LED-2#2 **PROVEN**, LED-3#1
**PROVEN** (citation note), STO-3#1 **PROVEN**, STO-3#2 **PARTLY** (no shipped caller).

`0ab1077e6f0a0704aaa25f30735410c052ade0db` (merge-base with `f4f8945f`: `f4f8945fa8`)

DONE
