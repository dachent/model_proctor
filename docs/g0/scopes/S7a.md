# S7a: Governor core and durable sessions

## What you get
- The out-of-session governor loop: restart on exit by a scheduled-task setting, dispatch on ready work with a lane floor, no-op escalation, a heartbeat written only at the end of a completed tick, and the off-machine dead-man page when it is more than 15 min stale (GOV-1).
- Liveness from progress counters, retry only on classified-transient failures, stop with read-back, and the dynamic concurrency cap from measured resources (GOV-2, GOV-3, GOV-4, GOV-6).
- Model route preflight for every seat including the orchestrator, stale inherited tokens cleared, in-place seat changes detected (GOV-5).
- The Kimi Code worker adapter wired from `model_proctor`: heartbeat/stall_guard, normalize_failure, killauthority, timeout_stack, seat_override/catalog, delegate.
- Per-lane durable `>>` sessions through the `SessionHost` adapter: lease id written at create, children named `>> ` plus the parent's name, prompt and steer by id, lost create replies reconciled (SES-1).

## Work packages
The split into lanes, and the paths of new files, are fixed in the step plan before code starts.
- Governor loop: scheduled-task restart, heartbeat, no-op escalation, dispatch and lane floor; hold predicates evaluated each tick. (GOV-1, AUT-1)
- Dead-man page. (GOV-1)
- Liveness, retry, stop and caps. (GOV-2, GOV-3, GOV-4, GOV-6)
- Model preflight: orchestrator seat, ordered route chains, seat change handling. (GOV-5)
- Kimi Code worker adapter from `model_proctor` (the named modules above). (GOV-5, GOV-6)
- `SessionHost` adapter and durable `>>` sessions. (SES-1)

## Not in this step
- The governor smoke tests: S7b; the merge bar: S5.
- The real-host stop receipt: S3 runs the spike; S7a re-runs it once through the adapter and S11f carries it.
- The CFG-2 settings preflight: S-PLN; S7a refuses dispatch on its verdict.

## Files it may change
- `packages/arguspilot/` (new): governor, session adapter, state-service client.
- `harnesses/kimi-code/delegate/` and `harnesses/kimi-code/runner/` (existing): worker adapter wiring and normalize_failure.
- `harnesses/kimi-code/loop/` (existing): its loop state and journals are replaced by the governor.
- `core/timeout_stack.py` (existing).
- `scripts/install.py` (existing): the installer runs the release-lock script delivered in S1a.
- `packages/arguspilot/tests/` (new).

## Done when
- R4/R12: alarm before the owner's timestamps, on fixture time.
- STO-1: at install, a process without administrator rights is refused when it writes to the real release files (host receipt, carried by S11f).
- GOV-1 (rows 40, 41): an agent's stop of the governor is probed and recorded and it restarts either way; red main opens a lane in one tick.
- GOV-5 (row 47 and OM1-04/17/18): a dead route or a dead orchestrator leg fails preflight; stale token cleared; seat change detected or recorded UNPROVEN.
- GOV-2, GOV-3 (rows 48, 52, 58): "done" without an artifact refused; a 65-min "in progress" flagged within 5 min; RQ5-28 stops after one retry.
- GOV-4 (row 59): stop leaves no turn, no queued prompt and none of the tree's processes; else stop is recorded unproven and S7a is held.
- GOV-6 (row 50): over-cap dispatch refused; the cap follows injected readings.
- STO-1, STO-2 (R9 rows, rows 55, 61): an over-quota write is refused; free space below the 50 GB floor pauses dispatch in one tick; a governor against another schema version refuses and pages; a leftover worktree fails close; a second lease is refused.
- SES-1 (5.1): every started lane has a recorded instance, session id and name; a child's name rule; a lost create reply makes no second session; a stale instance or wrong bearer refused; of two children at the last slot one starts; a wake takes a slot; the contract test fails on drift.
- AUT-1 (OM1-05, 12): hold without a release predicate refused; met predicates release in one tick; non-gated work dispatched during a hold.
- STO-7 (5.1): an invalid `data_policy` or an unwired scan is refused, and dispatch to it is refused.
- CLO-2 (row 3): a local-only lane cannot report complete.
- Gate: none of its own; S5 (GB), S7b and S9 (GC) build on it.

Added by the lessons of December 2026 and the last review (where a line names several steps, this step shows its part):
- GOV-2, GOV-4, GOV-5, GOV-6: a wrapper that exits while its child runs is not complete; a turn ended with an open dependency and no watch is resumed once, its watched twin sleeps until the event; a 429 resumes in the same session, a permanent refusal holds; an exhausted provider gets no new start while a live helper keeps its slot; a stop by image name is refused; a governor call that hangs does not stop other ready work in the next tick; a prompt with a lost reply runs once; a watch that dies silently wakes its lane at the deadline; a Git Bash process number is refused; a lane on an exhausted provider is cancelled, frees its slot and resumes, and a lane on another provider starts meanwhile
- SES-1: on the fake host: one failed read of the instance file is repeated; a prompt swallowed by a restart is sent once more and runs once; a deleted idle session is re-created under a new lease and reported; a first turn on another model than the one asked for stops the lane
- LED-1, LED-2, LED-4, LED-6: the governor is killed after each kind of remote write and before its result row: after the restart one remote object and one completed row exist, and a landed batch is attributed; a failed schema change brings the old release back; a change on ticket A leaves a request for ticket B valid; a copied prompt id with other text is unattributed
- CLO-1, CLO-2, CLO-3, CTL-2: an acceptance text changed while the governor is down withdraws the ask at the next start; a lane with an unpushed last commit is not complete; a council finding closed with a reason does not hold the ticket and is listed in the Done ask; one readable file among unreadable ones fails with the counts

## Depends on / unblocks
- Depends on S2 and S3; unblocks S7b, S5 and S9.

## Risks and your part
- Unless S3 shows a lane's stop on the real host, S7a is held and you are told (GOV-4).
- The release-file lock is a guard against accidents, not against an agent on the same login (3.1); the real host is not restarted for a test.
- Your part: none; a page reaches you only if stop is unproven or a page fires.
