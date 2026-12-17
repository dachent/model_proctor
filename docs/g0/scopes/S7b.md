# S7b: Governor smoke tests

## What you get
- Short smoke runs, minutes each, in 3 lanes: kill, hang (suspend) and restart, including a kill during a write; stall and the off-machine dead-man page with injected work for the lane floor; backup and restore through the running governor, cap enforcement and a short write-volume test (GOV-1, GOV-6).
- A fix wave after the smoke run, then a detached re-run of the failed cases and the kill, hang and restart cases on the fixed head, as one CI unit.
- A WAL ceiling fixed in config before the write-volume test, with at least 2,880 committed tick transactions (one day at the 30 s cadence) against a held reader.
- Three page types observed delivered once: dead-man, missed progress, open scan incident.

## Work packages
The split into lanes, and the paths of new files, are fixed in the step plan before code starts.
- Smoke lane 1: kill, hang, restart, kill during a write. (GOV-1, LED-1)
- Smoke lane 2: stall and the dead-man page, with injected work for the floor. (GOV-1)
- Smoke lane 3: backup and restore through the governor, cap enforcement, write-volume test. (GOV-1, GOV-6, LED-1)
- Fix wave (3 lanes), with its own review. (GOV-1)

## Not in this step
- A 4 h soak: your ruling D-14 removed it. Behaviour over hours is watched on your first live sprint by the monitor (4.10).
- The restriction-drift page and the request count: S5. A 429 over a real hour: a monitor item (4.10).
- Tests that need the real host or an owner act.

## Files it may change
- `packages/arguspilot/` (new): smoke-test code and tests.
- `packages/arguspilot/tests/` (new).

## Done when
- GOV-1 (row 36): the smoke run with injected work; R4.
- GOV-1 (row 51): floor 3 held with 12 injected items and no idle > 2 ticks over the run.
- GOV-1 (row 40): a suspended governor, and one with restart disabled, paged by the off-machine dead-man within 15 min plus one schedule interval; delivery observed; an owner-killed governor restarts with no page.
- LED-1 (S7b row): a kill during a write leaves `integrity_check` passing and no CAS state half-applied.
- R096 (5.1): the governor kill during a write, hang and stale restore run through the governor; a restore of the last backup resumes with no duplicate remote write.
- GOV-6 (S7b row): a dispatch above the computed cap is refused while lanes run.
- GOV-1 (S7b row): the WAL stays under the ceiling, or the held reader is ended and paged, and the WAL returns under the ceiling after release; fewer than 2,880 transactions is NOT_MEASURED.
- GOV-1 (S7b row): each of the three page types is delivered once, on the test project's page issue.
- Gate GC: the smoke tests pass and the affected cases are green on the head that contains the S7b fixes.

## Depends on / unblocks
- Depends on S7a.
- Unblocks GC and S-E2Eb.

## Risks and your part
- The dead-man bound comes from V1 k (the shortest schedule interval); delivery needs a working page channel.
- A fault that only appears after hours is not tested before GD; the monitor covers it on the live sprint (4.10).
- Your part: none; page deliveries in the test are observed on the page channel.
