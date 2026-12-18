# S1b: Sweeper, scan engine and launch locks

## What you get
- A sweeper with caps and `\\?\` long-path handling (STO-1).
- A no-write dry-run sandbox (STO-1).
- Home seeding, the detach spec and the verifier environment fixed (STO-4).
- One scan engine serving both the transcript/env scanner (STO-4) and `outbound_scan` (STO-6).
- Pinned Superpowers skills in the child home per role (RUN-4).
- `versions.lock.json` and the preflight check that refuses launch on a mismatch (RUN-1).

## Work packages
The split into lanes, and the paths of new files, are fixed in the step plan before code starts.
The plan gives this step one wave of 5 lanes and names this work:
- Sweeper with caps and long paths (STO-1).
- No-write dry-run sandbox (STO-1).
- Home seeding, detach spec and verifier env (STO-4).
- One scan engine behind both scanners (STO-4, STO-6); the plan says this is one WP.
- Superpowers child-home pins (RUN-4).
- `versions.lock.json` plus preflight (RUN-1).

## Not in this step
- The governor process and its scheduled task: S7a.
- The dynamic cap meter: S2 (the disk-floor test here uses injected readings).
- The bar: S5. Child-session creation: S7a.

## Files it may change
- `scripts/install.py` (existing): home and skill seeding, install roots.
- `harnesses/kimi-code/delegate/delegate.py` (existing): the detach spec.
- `harnesses/kimi-code/runner/runner.py` (existing): the verifier environment.
- New: `versions.lock.json` at the repo root; sweeper, sandbox and scan-engine modules with tests (no paths given).

## Done when
- `STO-4` (row 34): a synthetic key in the host transcript opens an incident, custody is blocked, and the lane whose output holds the key stays blocked until you close it with a record; a ticket key or other known false pattern opens no incident.
- `STO-4`, `STO-6`, `STO-7` (row 35): an outbound write is blocked where the project's `data_policy` fails closed and passes where it permits; a config naming an unwired scan is refused.
- `RUN-4` (5.1): pinned skills are seeded in the child home per role.
- `RUN-1` (5.1, R115): a lock mismatch refuses launch.
- `STO-1`, `GOV-6` (R9 row): a governor write over a class quota is refused; an agent-written class over quota pauses dispatch in one tick; free space below the 50 GB floor pauses dispatch in one tick.
- Gate: GA.

Added by the lessons of December 2026 and the last review (where a line names several steps, this step shows its part):
- AUT-1, AUT-7, STO-4: an action wrongly marked as yours is released with a reason, one that is yours is asked; a measurement that answers by the candidate's name is refused; a ticket key in a log opens no incident, a seeded key blocks its lane and no other

## Depends on / unblocks
- Depends on S1a.
- Unblocks S2 (finish-to-finish), S10 and S-E2Ea.

## Risks and your part
- An incident stays open and its lane stays blocked until you close it with a record (STO-4), so a test incident is an owner act.
- A machine below the 50 GB disk floor pauses dispatch (GOV-6).
- Long-path entries exist in the source archive; the sweep must handle them.
- Your part: close an incident with a record if one is opened.
