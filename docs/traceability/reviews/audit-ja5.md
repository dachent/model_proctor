Registry numbering (a mapping line added when the registry read this file; no review word is changed): this file labels its rows one lower, so `AUT-7#1` is the registry's `AUT-7#2`; `COU-3#1` is the registry's `COU-3#2`.

# audit-ja5 — the named parts, first half, at 46507ee6

Tree: my clone, detached at `origin/step/S3-train11` = `46507ee6`, clean before and
after every run; my cut at the root, the named node run alone through
`review/m83.sh` (both PYTHON names unset), `git checkout --` after each, tree
checked. Table: `judge/audit-ja5.py` (`python audit-ja5.py run <part>`). The list
is the registry's `named` parts of my ATs at this head: GOV-6 (5), STO-2 (8),
AB-1 (2), CLO-1 (3), CLO-3 (1), COU-3 (1), AUT-7 (1) = **21**.

**Counts: HOLDS 13, NOT MEASURED 8 (three under a single-layer cut that stayed
green — redundancy; five not cut in this turn).**

## HOLDS (13)

| part | plan's words | shipped carrier (mine) | my cut | result, literally |
|---|---|---|---|---|
| part GOV-6#0 | "cap follows injected readings" | `core/cap_meter.py:687-688` (`new_starts = min(...)` over the reading's terms) → the tick's cap | `new_starts = 0` | `Readings.test_injected_readings_change_the_cap_in_one_tick` Ran 1 test in 0.311s \| **FAILED** |
| part GOV-6#2 | "dead tree frees slot" | `core/lease_store.py:1243-1245` (`_liveness`: a non-running pid is `dead`, so its slot is reclaimed) | `if not running:` → `return "alive"` | `Slots.test_a_dead_tree_frees_its_slot` Ran 1 test in 2.049s \| **FAILED** |
| part GOV-6#3 | "cap follows injected readings" (the S7a leg, the disk floor in one tick) | `core/quota.py:122` (`decide_tick`: at or below the floor the tick pauses) | `elif free_bytes <= floor:` → `elif free_bytes < 0:` | `Readings.test_the_disk_floor_pauses_in_one_tick` Ran 1 test in 0.292s \| **FAILED** |
| part STO-2#1 | "an expired lease with a living or unreadable child is held and with none is reclaimed" | `core/lease_store.py:1246-1247` (an unreadable process template is `unreadable`, therefore held) | `return "unreadable"` → `"dead"` | `Reclaim.test_a_living_or_unreadable_child_holds` Ran 1 test in 0.346s \| **FAILED** |
| part STO-2#3 | "R24: a process that got the number of a dead one does not hold the lease" | `core/lease_store.py:1250` (`alive` only when the creation time matches) | `return "alive" if current == process.created_at else "dead"` → `return "alive"` | `Record.test_a_reused_number_does_not_hold_the_lease` Ran 1 test in 84.229s \| **FAILED** |
| part AB-1#1 | "Done without A/B verdict or waiver refused" | `packages/arguspilot/done_ask.py:483-488` (`_closing_verdict`) | the guard → `if False: pass` | `Verdict.test_a_done_without_a_verdict_or_a_waiver_is_refused` Ran 1 test in 0.433s \| **FAILED** |
| part AB-1#10 | "Done without verdict or waiver refused" (the record's own currency) | `packages/arguspilot/closure_record.py:530-532` (`is_current`) | `elif not tuple(record.waiver_ids or ()):` → `elif False:` | `Current.test_a_record_naming_no_verdict_and_no_waiver_is_not_current` Ran 1 test in 0.320s \| **FAILED** — **the hole I found in audit-ja4 is closed**: the new node reds under the same cut |
| part CLO-1#1 | "Done without governor record flagged" | `done_ask.py:1380-1382` (`flagged = "done_without_record"`) | `if record is None:` → `if False:` | `Record.test_a_done_without_a_record_is_flagged` Ran 1 test in 0.430s \| **FAILED** |
| part CLO-1#2 | "R11: a record made stale by an amended acceptance item is cleared and Done refused, the current-record twin closes" | `closure_record.py:485-487` (`is_current`: the acceptance text hash) | `if wanted != given:` → `if False:` | `Amend.test_an_amended_item_clears_the_record_and_refuses_done` Ran 1 test in 0.652s \| **FAILED** |
| part CLO-1#3 | "an acceptance text changed while the governor is down withdraws the ask at the next start" | the same line | the same | `Down.test_a_text_changed_while_the_governor_was_down_withdraws_the_ask` Ran 1 test in 0.630s \| **FAILED** |
| part CLO-3#1 | "R11: a finding in the review record but absent from the close request refuses close" | `packages/arguspilot/closure_invalidate.py:536-537` (`refuse`: `found.absent` → `FINDING_MISSING`) | `if found.absent:` → `if False:` | `Findings.test_a_finding_absent_from_the_close_request_refuses_close` Ran 1 test in 0.904s \| **FAILED** |
| part COU-3#1 | "P6-25 park without positive control refused" | `packages/arguspilot/publish_gate.py:560-562` (a claim with no positive control is `publish_claim_unproven`) | `if not _string(receipt_path):` → `if False:` | `PositiveControl.test_a_park_claim_without_a_positive_control_is_refused` Ran 1 test in 7.973s \| **FAILED** |
| part AUT-7#1 | "self-comparing measurement refused" (both nodes) | `core/definitional.py:588-592` (the same parameters under two names must answer the same, `RUN_NAMES` — the clause's own "cannot be told apart") | `if canonical(seen[0]) != canonical(seen[1]):` → `if False:` | `Measurement.test_a_measurement_that_answers_by_the_candidate_name_is_refused` Ran 1 test in 10.271s \| **FAILED** — with the third-name node red under the `CROSS_NAME` cut (audit-ja3), **both halves now hold**; the candidate-name carrier is the repeat-under-two-names check, not the ask's |

## NOT MEASURED (3 under a single-layer cut: redundancy, not a hole)

| part | carrier | my cut | result | why it is not a HOLE |
|---|---|---|---|---|
| part GOV-6#1 | `core/cap_meter.py:924-926` (`request_slot`: `CAP_EXCEEDED` when the slot is held) | the raise → `return slot` (grant anyway) | `Slots.test_a_slot_request_above_the_cap_is_refused` Ran 1 test in 0.352s \| **OK** | the refusal is enforced twice: the meter's own raise **and** the lease store's `acquire_slot` cap. With the meter's gone the store still refuses, so the node cannot tell which layer answers — redundancy, not a hole; a both-cut is needed to show the clause |
| part GOV-6#4 | the same raise | the same | `K4CapAfterStart` Ran 1 test in 28.334s \| **OK** | same two layers (the cap after a start is the store's too) |
| part STO-2#5 | `core/lease_store.py:1866-1868` (`acquire_remote_write` → `acquire`, whose clash check and index refuse a second holder) | the process list emptied (`processes` → `()`) | `RemoteWrite.test_a_second_holder_is_refused` Ran 1 test in 0.237s \| **OK** | the second-holder rule has the clash check, a per-row unique index and two triggers' `WHEN` (the note's own account); one cut leaves the others |

## NOT MEASURED (5 not cut in this turn)

`STO-2#0` (two runs at once through the launcher), `STO-2#2` (the same through the
launcher, and a targeted run refused while a full run holds the tree), `STO-2#4`
(a lease past its end pages), `STO-2#6` (second lease refused), `STO-2#7`
(leftover worktree fails close — J-c read it). Their carriers are
`packages/arguspilot/run_lease.py` (`Launcher`, `Overdue`, `Record`) and
`core/lease_store.py` (`Leftover`); the turn ran out before their cuts, and a
verdict without the run would be a guess. They are named for the next reader.

## What this reading settles

The two holes I carried into it are closed by nodes S7b-1 wrote: **AB-1#10** reds
on `Current.test_a_record_naming_no_verdict_and_no_waiver_is_not_current` under the
`is_current` cut, and **AUT-7#1** reds on its candidate-name node under the
repeat-under-two-names cut, so both halves hold. The CLO parts (1#1, 1#2, 1#3,
3#1), COU-3#1 and the Done/AB pair are held at their shipped carriers at this
head. The three redundancy cases and the five uncut STO-2 parts are the honest
remainder.

Tree after the last run: clean (`git status --porcelain` empty), at `46507ee6`.

DONE
