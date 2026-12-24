# S7a-B — the governor kernel (P1) and dispatch (P2)

Lane S7a-B of sprint 2, packages **P1** then **P2**, branch `step/S7a-B` from
`integration/s1` = `1c011f4`. Paths follow ruling R-S2-4: the code is
`packages/arguspilot/gov/`, the tests are `packages/arguspilot/tests/`. Nothing
frozen is touched (`core/state_schema.py`, `core/interfaces.py`,
`core/contract_suite.py`, `core/outbound_gate.py`), and no refusal code is added:
every refusal is one of `interfaces.CODES` (R-S2-3, F7).

## What the lane holds to

- The governor writes only through the state service and the ledger: a spool
  request is applied by `StateCommands.take`, the board by `StateCommands.publish`,
  every fact by `Ledger.append`, and the page by `RemoteWriter` (LED-4).
- Two governors at once are impossible: one named Windows mutex
  (`CreateMutexW`, `bvh-governor-single`) is held for the tick, the OS refuses the
  second holder, and a killed holder releases it with its last handle.
- A tick that fails half-way leaves a state the next tick finishes: the spool is
  P01's kill-safe queue, the page is settled by its key, a spilled page is
  recorded by `pages.drain` at the next tick with a store, and a session-end
  marker is removed only after the capture and the close have both returned.
- A slot is taken before every start and every wake (`CapMeter.request_slot`);
  `capture(final=True)` runs before `close_session`; every time this lane writes
  is zoned UTC (`…+00:00`); the custody folder is one absolute path.

## Files

| File | Package | What it is |
|---|---|---|
| `packages/arguspilot/gov/__init__.py` | P1 | the package's one import surface: `core/` and `gov/` on `sys.path`, the tick cadence, the named seams of the wave (`HOOKS`) |
| `packages/arguspilot/gov/release.py` | P1 | the release manifest read, the files compared with their hashes, the comparison's measured duration and CTL-2 counts, the authorized-revision check |
| `packages/arguspilot/gov/pages.py` | P1 | the one page path: gated tracker, key in the body, comment read back by id, a `page` ledger event; a spilled entry when no store of this schema version can take the row |
| `packages/arguspilot/gov/tick.py` | P1 | `python packages/arguspilot/gov/tick.py --config … --once`: lock, environment, release, store, spool, cap, dispatch, sweep, session-end pair, tick record, board, heartbeat |
| `packages/arguspilot/gov/caps.py` | P2 | slots (one before every start and wake), the disk floor and class quota pause, the idle/unreadable activity rule, the dead tree's slot, the one remote-write holder |
| `packages/arguspilot/gov/hold_eval.py` | P2 | the holds evaluated every tick, released in the same tick, with lead-owned work still dispatched |
| `packages/arguspilot/gov/targets.py` | P2 | the target's config: `data_policy` required and validated, a scan that is not wired refused, no default |
| `packages/arguspilot/gov/dispatch.py` | P2 | ready work, gating, preflight refusal, red main, start and wake, completion read-back, the withdrawn ask |
| `packages/arguspilot/tests/gov_kit.py` | P1 | the tests' shared temporary root, release writer, gated fake tracker, environment guard |
| `packages/arguspilot/tests/test_gov_release.py` | P1 | AC27, the CTL-2 count sentence, the revision refusal |
| `packages/arguspilot/tests/test_gov_tick.py` | P1 | AC11, AC26, row 664's page sentence, the session-end pair, the lock, the ordinary way |

## P1 — which test proves which row

| Row | Test | Red when |
|---|---|---|
| AC11 schema version refused and paged | `test_gov_tick.Schema::test_another_version_refuses_and_pages` | the store opens, or the refusal carries no delivered page (comment id read back) |
| AC26 the record names the revision, bytecode off, no cache prefix | `test_gov_tick.Record::test_the_record_names_the_revision_across_an_update`, `::test_a_cache_prefix_refuses_the_tick` | the record is unnamed or does not follow an update; `sys.dont_write_bytecode` false; a cache prefix accepted |
| AC27 one comparison timed | `test_gov_release.Compare::test_one_comparison_time_is_recorded` | `elapsed_ns` is 0 or absent, or the time is not zoned UTC |
| table 5.1 row 665 (CTL-2 counts) | `test_gov_release.Compare::test_one_readable_file_among_unreadable_fails` | one readable file among unreadable ones passes, or a count hides the failure |
| table 5.1 row 664 (LED-4/LED-1) | `test_gov_tick.Killed::test_a_kill_after_each_write_leaves_one_object_one_row` | the retry writes a second comment, or a row exists without its object |
| release lock, a changed file | `test_gov_tick.Record::test_a_changed_file_stops_and_pages` | a changed file is a pass, or no page is recorded |
| session end | `test_gov_tick.Session::test_capture_final_comes_before_the_close_and_the_copy_is_one_folder`, `::test_a_half_done_marker_is_finished_by_the_next_tick` | the close runs first (the count then mismatches), a relative custody folder, a naive time |
| one governor | `test_gov_tick.Lock::test_two_governors_at_once_is_impossible` | a second instance is granted (a lock file or a promise instead of the kernel's mutex) |
| the ordinary way | `test_gov_tick.Normal::test_the_ordinary_way_end_to_end` | a real request gets no answer file, or the board does not carry the tick |

## What this lane does not decide

- The **page for a schema refusal** cannot pass the incident gate: the gate reads
  the same store, so it answers `lane_blocked`. The page therefore runs the
  outbound **scan** (`outbound_scan.require_allowed`) and says so
  (`checked: scan`). It is recorded in `state/pages.jsonl` and, by
  `pages.drain`, in the ledger at the next tick with a store of this version.
  This is also why the incident source marker (`incidents_source`) must have been
  migrated (S2-P11-B) before any other page can leave: until then the gate
  refuses, which is STO-4 working.
- A cross-process kill of a governor leaves the remote-write lease held until it
  expires (`RemoteWriter`'s own rule); the object is already in the tracker and
  its key finds it, so the next tick confirms the row instead of writing twice.
  In one process the writer releases its own leftovers at the next call.
- `sweep_trash(14)` runs on every tick; the store's sidecar rule means a tick
  with nothing to sweep deletes nothing.
- The step's other rows (AC1, AC2, AC3, AC6-AC9, AC12-AC25, AC29 and rows 616,
  617, 628, 640, 642, 657, 662, 667, 689) belong to P3-P6 of this wave.

## P2 — filled in with the second commit
