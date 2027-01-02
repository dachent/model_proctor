Registry numbering (a mapping line added when the registry read this file; no review word is changed): this file labels its rows one lower, so `GOV-6#1` is the registry's `GOV-6#2`; `GOV-6#4` is the registry's `GOV-6#5`; `STO-2#7` is the registry's `STO-2#8`, `STO-2#0` is the registry's `STO-2#1`; `STO-2#2` is the registry's `STO-2#3`.

# audit-ja6 — the three redundancy cases under all layers, and the five uncut parts

Tree: my clone, detached at `origin/step/S3-train11` = `46507ee6`, clean before and
after every run; my cut at the root, the named node run alone through
`review/m83.sh` (both PYTHON names unset), `git checkout --` after each, tree
checked. Table: `judge/audit-ja6.py` (`python audit-ja6.py run <part>`).

**Counts: HOLDS 7, NOT MEASURED 1 (STO-2#5: a third layer refuses where the two
named ones are off).**

## The three redundancy cases, all layers at once

| part | plan's words | shipped carrier (mine) | my cut — all layers | result, literally |
|---|---|---|---|---|
| part GOV-6#1 | "over-cap dispatch refused" | `core/cap_meter.py:949-977` — `request_slot`'s **three** cap checks: the reading allows no start, the used count at the cap, and the count after the insert | all three conditions → `if False:` | `Slots.test_a_slot_request_above_the_cap_is_refused` Ran 1 test in 0.323s \| **FAILED** rc=1 | **HOLDS** — with any one check left the node stayed green (audit-ja5), so the clause is three-layered and all three carry it |
| part GOV-6#4 | "over-cap dispatch refused" (the cap after a start) | the same three checks | the same | `K4CapAfterStart` Ran 1 test in 19.454s \| **FAILED** rc=1 | **HOLDS** |
| part STO-2#5 | "second remote-write lease refused" | `core/state_schema.py:675-678` (the unique partial index `leases_one_holder`) and `core/lease_store.py:1360-1378` (`_other_folders`: the clash reader) | the index made non-unique (name changed, `UNIQUE` dropped) **and** `_other_folders` → `return []` | `RemoteWrite.test_a_second_holder_is_refused` Ran 1 test in 0.230s \| **OK** rc=0 (tree restored) | **NOT MEASURED** — with both named layers off the store still refuses a second holder; a third layer is in the write path (the insert's own `_conflict`/held read) and I did not find it. Not a hole: the clause is held, by a layer these two cuts do not reach |

## The five uncut parts

| part | plan's words | shipped carrier (mine) | my cut | result, literally |
|---|---|---|---|---|
| part STO-2#0 | "two runs started at once: one gets the lease, one is refused" | `packages/arguspilot/run_lease.py:264-269` (`_acquire`: after the reclaim pass, a living holder is `LEASE_HELD`) — the launcher a user starts | the final `raise RunRefused(ifc.LEASE_HELD, …)` → `return None` (the run proceeds unleased) | `Launcher.test_two_runs_at_once_through_the_launcher` Ran 1 test in 67.259s \| **FAILED** rc=1 | **HOLDS** |
| part STO-2#2 | "S10: the same through the shipped launcher, and a delegate's targeted run is refused while a full run holds the lease" | the same line | the same | `Launcher.test_a_targeted_run_is_refused_while_a_full_run_holds_the_tree` Ran 1 test in 62.811s \| **FAILED** rc=1 | **HOLDS** |
| part STO-2#6 | "second lease refused" | the same line | the same | `Launcher.test_two_runs_at_once_through_the_launcher` Ran 1 test in 62.357s \| **FAILED** rc=1 | **HOLDS** |
| part STO-2#4 | "a lease past its end time pages" | `core/lease_store.py:2479-2481` (`overdue()`: a held lease past its end yields a `lease_overdue` page row) | the `pages.append(base)` of the overdue branch dropped (the row is built, never reported) | `Overdue.test_a_lease_past_its_end_yields_a_page_row` Ran 1 test in 55.199s \| **FAILED** rc=1 | **HOLDS** |
| part STO-2#7 | "leftover worktree fails close" | `core/lease_store.py:1380-1386` (`_leftover`: a worktree lease whose folder is on disk is named) | the `os.path.lexists` branch → `return None` (no folder is ever a leftover) | `Leftover` Ran 7 tests in 1.473s \| **FAILED** rc=1 | **HOLDS** — the three nodes J-c counted (the store's, the dispatch's close, the caps writer's) fall together |

## What this reading settles

The three parts I left as redundancy are resolved: GOV-6#1 and #4 **hold** once
all three of `request_slot`'s cap checks come off, so the clause is genuinely
three-layered; STO-2#5 is **not measured** — a third layer in the store's write
path refuses a second holder with the unique index made non-unique and the clash
reader emptied, so the clause is held by something my two cuts do not reach. The
five uncut STO-2 parts **hold** at the launcher's `_acquire` (three nodes, 62-67 s
each), the store's `overdue()` page row, and `_leftover` (7 tests). No `HOLE` and
no `PRODUCT WRONG` found in this batch.

Tree after the last run: clean (`git status --porcelain` empty), at `46507ee6`.

DONE
