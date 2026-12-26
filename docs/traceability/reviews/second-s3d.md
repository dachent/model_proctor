# Reading of the six named parts, and the lease reclaim

One section per part, in the reader's own words, with the registry part the reading checks; the lease question follows. Written by the lane's script from the reading.

## Reading of AB-1#2 — "R14 (sprint A/B): a stale A, a changed test file with no declaration, and a re-run after a FAIL give no PASS"

- words: **AGREE with a limit.** `core/tests/test_ab_acceptance.py::Attempts::test_green_beside_red_on_one_head_is_a_flip` builds four scenes of one head — a failure then a success, a success then a failure, a green beside a separate failed run, and failure→lost→green — and each is `same_tree_flip` (`self.fails(name, "same_tree_flip")`), so the third item of the clause is shown through the sprint runner's own verdict. **The limit:** the clause names three things; the stale A and the undeclared change are other nodes of the same AT (`stale_a` in this file's `Admission`, and `G1CountsPerArm`'s `undeclared_change`), not this one. **What it would not catch:** a flip whose red run is outside the host's first page, or a red run of *another* workflow beside a green one (the class's "other workflow" scene is deliberately not a flip — the pinned check has its own node).
- part: AB-1#3

## Reading of AB-1#13 — "stand beside the script's verdict"

- words: **AGREE with a limit.** `core/tests/test_sprint_ab.py::Brief::test_the_brief_carries_the_trusted_verdict_beside_the_scripts` renders the brief from a record with a PASS candidate and asserts: the "what decides" line naming the pinned check and the owner's look, the `## Pinned check (its own saved summary)` section with `run-9 attempt 1`, the `## What this verdict takes on trust` section holding every `sprint_ab.TRUSTED` line, the `## Verdict` section with PASS, and the payload's `trusted`. So the trusted part and the script's own verdict do stand in one brief, each named. **The limit:** the record is hand-made and the trusted lines are constants, so the node shows the brief's *shape*; a run whose pinned facts were absent would render the same sections, and nothing here refuses that (the runner's own refusal is another part). **What it would not catch:** a brief whose trusted text survives while the facts it speaks of are gone.
- part: AB-1#14

## Reading of CTL-1#6 — "R11: a module reached but with its result unused is refused (no declared delta in the A/B)"

- words: **AGREE.** `core/tests/test_shipped_callers.py::TheTree::test_a_module_reached_with_its_result_unused_declares_its_delta` scans the shipped tree: exactly one module (`core/contract_suite.py`) is called with every call's value dropped, no delta problem, nothing refused; the sibling shows the one declared delta naming its module, its registry file, the control and its reason. Red without the rule: a second such module enters the set and the equality fails; a declared delta whose module uses its result again is `delta_problems` non-empty. **What it would not catch:** the scan's own blind spots — a call through `getattr`, a module reached only as a value (the helper's docstring says a module with no call is not in this rule), or a call in a file outside the scanned set; the rule is measured over what `calls_of` can resolve.
- part: CTL-1#7

## Reading of LED-2#4 — "the governor is killed after each kind of remote write"

- words: **AGREE with a limit.** Two nodes. `packages/arguspilot/tests/test_gov_smoke_legs.py::Legs::test_every_writer_kind_is_killed_as_a_process_or_named` partitions `remote_writes.KIND_TABLE` into measured (`page`, killed as a real governor process), named as a world fact this smoke lacks (`comment`, `field_write`, `approval`, `status_write`), and no-tick kinds, with the three sets disjoint, their union the table, and each named kind answering its own reason — so a kind added to the table is red. `core/tests/test_remote_writes.py::KillAfterTheWrite::test_each_kind_killed_after_its_write_leaves_one_object_and_one_row` kills every kind at the writer and asserts one object, `OUTCOME_UNKNOWN`, then one confirmed row. **The limit:** the *process* kill is one kind; the other four tick kinds are named as unreached. **What it would not catch:** a process killed inside a `comment`, `field_write`, `approval` or `status_write`, and a restart that duplicates one of those writes.
- part: LED-2#5

## Reading of LED-4#6 — "the governor is killed after each kind of remote write"

- words: **AGREE with a limit**, the same two nodes as LED-2#4 (the two ATs quote one clause of the same plan row). The grounds and the limit are the same: every kind at the writer, one kind as a real process. **What it would not catch:** the same four kinds at process level, and the settle window on a kind other than the page.
- part: LED-4#7

## Reading of PLN-3#0 — "covered boundaries: governor kill during a write, hang, kills at fixed fixture states (R16"

- words: **AGREE with a limit.** `test_gov_smoke_legs.py::Legs::test_the_remote_kill_leaves_one_comment_and_the_lookup_settles_it` runs the kill-after-the-comment leg as real governor processes and asserts one comment, one key, and the restart's lookup settling the write (no second comment); `::test_the_hang_holds_its_lease_and_a_second_governor_refuses` suspends a tick, shows a second governor refused, and the lease expired at the second when the first resumes once. **The limit:** the third boundary — "kills at fixed fixture states" — is the long smoke's own (60 kills, the clock), a command rather than these nodes. **What it would not catch:** a kill at each named fixture state, and a hang on a runner without the kit's machine.
- part: PLN-3#1

## Reading of `reclaim(dead_owner=True)`

- words: and `remote_writes.holding` — can a LIVING owner's lease be cleared?

The two halves: `remote_writes.holding` (`core/remote_writes.py:496-533`) takes the repo's own remote-write lease; for every other holder it calls `self._leases.reclaim(lease_id, (), dead_owner=True)` and turns any refusal into `LEASE_HELD` naming the owner, then acquires its own (`:520`). The record's death test is the store's (`core/lease_store.py:1645-1715`). Case by case:

1. **A pid reused.** Refused/held by construction: `_state_of` (`lease_store.py:1133-1151`) compares the recorded creation time with the running pid's; a number now held by a younger process reads `dead` (the recorded owner really is gone), and a running pid whose recorded time is missing or malformed reads `unreadable` and is **held**. A living owner cannot collide with its own number. Shown by `core/tests/test_lease_store.py::Reclaim::test_a_reused_number_with_a_living_child_holds` (the number names a younger process, an older child is alive → held) and `::Identity::test_a_reused_pid_is_not_alive`.
2. **A process row missing.** Refused: with `dead_owner` and no recorded row, `lease_store.py:1685-1690` raises `LEASE_CHILD_UNREADABLE` — "records no process, so its death cannot be shown" — and `holding` turns that into `LEASE_HELD`. **No test names this branch** (`git grep "records no process"` finds the product only); the nearest node is `Reclaim::test_a_living_or_unreadable_child_holds`'s *supplied* unreadable identity, which exercises `_refuse_living` instead. The branch is conservative (it refuses), so the absence is a record gap, not a risk.
3. **A child living while the parent is dead.** Refused: `_children_alive` (`:1740-1751`) walks the recorded processes' descendants from the process table, and a grandchild whose parent has exited is still found (its recorded parent pid is on its row); a living descendant raises `LEASE_CHILD_ALIVE` naming it, and an unreadable snapshot raises `LEASE_CHILD_UNREADABLE`. Shown by `Reclaim::test_a_living_descendant_holds`: the parent exits, the grandchild sleeps, the reclaim is refused naming the grandchild's pid, and only after the grandchild dies does the reclaim pass.
4. **The owner on another machine — the limit.** The record carries no machine: `leases` and `lease_processes` name owner id, scope, pid, creation time and role only (`core/state_schema.py:658-686`), and `_state_of` asks the **local** process table (`:1141-1151`). A foreign record's pid that is free on this machine reads `dead`, so a store restored on a second machine can clear a lease whose owner is alive on the first, and `holding` would then take it — two writers on one repo. On one store, one machine (the memory's own rule, one state root per governed machine) the case cannot arise, and this machine cannot show it: said here as a limit, not a finding. The narrow repair, if the restore path is to be covered: a lease row records the machine it was taken on (or the store's own id), and `reclaim(dead_owner=True)` refuses a row from another one with `LEASE_CHILD_UNREADABLE` — the record that cannot be shown, never assumed.
5. **A lease taken between the read and the reclaim.** Refused: the store re-reads the lease row, its end time and its process rows inside `BEGIN IMMEDIATE` and re-observes on any difference (`lease_store.py:1694-1712`), and three changes raise `LEASE_NOT_HELD` "nothing was written" (`:1713-1715`). A new holder's lease has another id and is not in `holding`'s snapshot, and `acquire_remote_write` then refuses `LEASE_HELD` (`:519-527`). Shown by `Reclaim::test_a_lease_changed_during_the_walk_is_not_reclaimed` and `::test_a_child_recorded_during_the_walk_is_not_reclaimed_past`.

One more, outside the five: `holding` releases only *its own* leftovers (`_release_own_leftovers`, `:474-479`), and the owner id carries the lane, pid, creation time and a random part (`:468-472`), so no second process of the same account can release a live holder's lease through that path.
DONE

