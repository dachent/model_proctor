# S1a: Paths, scan stub and release lock

## What you get
- `paths.resolve()` as the only write-path source, replacing the hard-coded roots in `model_proctor` code (STO-1).
- The `outbound_scan`/scanner call interface as a fail-closed stub that refuses every outbound write until S1b wires the engine (STO-6).
- The path roots set up and probed, and the release-lock script, the one ACL of the plan, which the governor's installer runs in S7a (STO-1). The lock is a deny entry for the login and counts as set only when a write attempt has been refused.
- The rule that harness agent rules live only in the repo-root `AGENTS.md`, enforced by CI and by the write allowlist for global and target agent files (CTL-8).
- Probe records that print each channel as refused or possible, per operation and transport (3.1).

## Work packages
The split into lanes, and the paths of new files, are fixed in the step plan before code starts.
The plan gives this step one wave of 2 lanes.
- Path resolver, with the scan stub, the roots probe and the release-lock script: the plan says these are one WP (STO-1, STO-6).
- Global and target agent files outside the allowlist (CTL-8).
- The two packages match the two lanes.

## Not in this step
- The scan engine behind the stub: S1b.
- The sweeper and the dry-run sandbox: S1b.
- The state service and `control.db`: S2.
- The governor and its installer, which runs the release-lock script: S7a.

## Files it may change
- `harnesses/kimi-code/runner/runner.py`, `scripts/install.py`, `harnesses/kimi-code/hooks/proctor_advancement_gate.ps1` (existing; they hold hard-coded roots and install paths).
- `AGENTS.md` (existing): the rule the allowlist enforces.
- New: a path-resolver module, a release-lock script and tests (the plan gives no paths).

## Done when
- `STO-1` (row 64): `paths.resolve()` refuses out-of-root writes for every worker, and the direct write is probed and recorded as refused or possible.
- `STO-3` (row 12): an agent delete or overwrite in custody is refused through the state service; the direct write is probed and recorded.
- `STO-1` (R9 row): an agent write into the governor runtime is probed; a planted `.pyc` is never imported by the governor; a global install is denied.
- `STO-6` (5.1, stub leg): an outbound write is refused by the stub.
- `CTL-8` (5.1): a write to a global agent file is denied; an added `CLAUDE.md` turns CI red (with S4).
- Gate: GA.

Added by the lessons of December 2026 and the last review (where a line names several steps, this step shows its part):
- STO-1: a process tries to write a control file (works), a locked file (refused) and a locked file that also carries OWNER RIGHTS full control (refused); the report states what happened each time; the same three tries are repeated on the real release files when the governor is installed (S7a, carried by S11f), and that run decides: the CI runner is elevated, so a different result there is recorded and does not fail the step

## Depends on / unblocks
- Depends on S0.
- Unblocks S1b, S2 and S2-IF.

## Risks and your part
- Under one login Windows does not refuse a determined agent: a probe may report possible. It is printed as an unassured path and does not fail the step (3.1).
- The release lock is a guard against accident, not against the same login (3.1).
- Your part: none.
