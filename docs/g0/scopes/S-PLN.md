# S-PLN: Mission layer: config, tracker and plan

## What you get
- The CFG-1 config schema and validation, including `data_policy`, a refusal of invalid config (STO-7) and a tighten-only SOP.
- The TRK-1 dependency graph and readiness rules.
- The TRK-2 tracker interface, its conformance suite and a test-only fake.
- PLN-1 to PLN-5: plan home, existing or missing plan, publish and read-back, assignment with RunProctor managed mode, and pause on a material plan change.
- The CFG-2 settings preflight, which reads a project's branch protections and tracker rules and refuses dispatch when a mandatory one is missing (one WP).

## Work packages
The split into lanes, and the paths of new files, are fixed in the step plan before code starts.
Before code starts the step plan answers the open points A02, A06, A11 and A24 of the original contract (issue #121).
The plan gives 2 waves of 3 and 5 lanes and names these packages:
- CFG-1 schema and validation (CFG-1, STO-7).
- TRK-1 graph and readiness (TRK-1).
- TRK-2 interface, conformance suite and fake (TRK-2, STO-6 for its outbound writes).
- PLN-1 plan home (PLN-1).
- PLN-2 existing or missing plan (PLN-2).
- PLN-3 publish and read-back (PLN-3).
- PLN-4 assignment and RunProctor managed mode (PLN-4).
- PLN-5 material-change pause (PLN-5).
- CFG-2 settings preflight (CFG-2).

## Not in this step
- The ask renderer and owner-command renderer: S9 (AUT-8 moved there).
- The governor's dispatch and session work: S7a.
- The council runner that challenges a generated plan: S8.
- The fixture mission: S-E2Ea.

## Files it may change
- New: `contracts/` (the plan puts the config schemas there).
- `harnesses/kimi-code/runner/runner.py` (existing): managed mode, while `init/dispatch/verify/accept/record` keep working.
- New: tracker adapter, conformance suite, fake, plan layer and CFG-2 preflight modules with tests (no paths given).

## Done when
- `CFG-1` (5.1, R038/R042): mixed providers are refused; the fixture target is onboarded from config with no code change.
- `TRK-1` (5.1, R043): a cycle is refused; 403/404 is blocked; all pages are read.
- `TRK-2` (5.1, R092): the conformance suite is written here and green on the fake; S6 runs it on Jira and S5 on Bitbucket.
- `PLN-1..5` (5.1; S-E2Eb): PLN-1 an existing plan reaches RunProctor with the same digest; PLN-2 a missing plan is drafted (the challenge is S-E2Eb's); PLN-3 an unpublished plan is never dispatched and an edit race loses no content; PLN-4 a forged or stale assignment is refused and unmanaged golden tests pass; PLN-5 a material edit pauses the lane and re-verifies the digest, an unrelated edit does not.
- `CFG-2` (5.1; row 418): a mandatory setting absent, stated as not wanted, unreadable or drifted is refused with the setting named; an optional one stated as not wanted is reported with its observed state and the project runs; readable settings whose outcome cannot be shown are refused as UNKNOWN.
- `STO-6` (5.1): an outbound write is blocked where the project's policy fails closed and passes where it permits.
- `STO-7` (5.1): a config with an invalid `data_policy` or an unwired scan is refused.
- Gate: GC.

Added by the lessons of December 2026 and the last review (where a line names several steps, this step shows its part):
- CFG-2, MRG-4: a project whose only fault is on a configured `release/*` branch is refused with the branch named; one failed read does not stop dispatch, and dispatch returns with the first good read after an outage

## Depends on / unblocks
- Depends on S2 and S-IMP.
- Must end before S6, S5 and S9 end.
- Unblocks S-E2Ea, and through it S-E2Eb.

## Risks and your part
- CFG-2: for another project a missing setting is reported and dispatch is refused; it is never turned into an ask that you change that project (2, CFG-2).
- For the harness repo and the test fixtures, the settings are your G0 housekeeping (OA-4, OA-6, OA-10).
- Your part: none in this step.
