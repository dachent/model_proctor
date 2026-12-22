# Test baseline

Per-suite counts that CI must not fall below (`baseline.json`, compared by `scripts/check_baseline.py`). The table here is informational.

<<<<<<< HEAD
First measured by a CI run (GitHub Actions `windows-latest`, run 44667533765) on `main` at `22f118e`: 810 tests, 4 skipped, 0 failed. Raised for tests added by Plan 1 T3/T4; reduced when the codex and zcode harnesses (124 tests) were removed in the Kimi-only scrub (Plan 1 T6a); raised again at S1a for that step's tests (path resolver, outbound-scan stub, agent-file allowlist, release lock); raised again by S-FX-2's second source family; raised at S1b for the scan engine and its policy pair, the incident store, the sweeper (caps, TTL, `\?\`), the quota/floor decisions, the dry-run sandbox, the launch preflight and the pinned skills, plus the two carried S1a fixes, the credential-free home seed, the scanned detach spec and the verifier environment allowlist; raised at S2-IF for the `control.db` and `trace.db` schema and its state vocabulary, the interfaces with their contract suite, the state-service transport, the incident-source gate and the interface freeze, and raised again in round 2 for the schema's constraints and comparison, the transport's identifier and snapshot rules, the expanded interfaces and contract suite, the per-definition freeze and the step-plan checks; raised again in round 4 for the rewrite-guard matrix (every guarded table, on every unique key, by every verb, through the shipped connection and a bare one), the guarded legal paths, the loop column types, the grant revival rules, the journal CHECK order, the A/B repeat rule, the incident import's fidelity rules, the complete success-call set and the SQLite ledger and lease-store doubles; raised at S2-P02 for the ledger (its revision rule and the four-verb guard matrix, the hash chain, the row writers, the G0 manifest import and the A/B waiver record), the anchor post with its read-back, the backup through the SQLite backup API, the failed schema change, the guarded-table rebuild recipe, the two-process write proofs and the two carried defects pinned for S2-IF-2; raised again at S2-P02 round 2 for the type grid and the read-back hash, the one unit per writer and its kill points, the state machine walked over every entity, the plan digest's council rule, the manifest pin and its reader, the A/B comparability rules, the anchor whose truth is the tracker's, the atomic backup and the restoring rules, and the guarded-table rebuild on every table.; raised again by the round-4 review follow-up for `UPDATE OR REPLACE` on a bare connection, the closed incident, verdict, candidate and grant rules, the one UTC spelling of `expires_at`, the transition-table refusal, the signature-cache test, and the SQLite receipt-store and authority-register doubles; raised at S2-P02 for the ledger only (the anchor and the backup moved to their own PR B): the revision rule, the hash chain, the row writers and their one unit, the type grid, the state machine over every entity, the G0 manifest pin and its reader, the plan digest's council rule, the A/B comparability rules, the two-process write proofs and the round-3 commit, pin and digest fixes; raised again in the follow-up's second round for the grant state table on every pair, the one-use-per-source rule, the closed candidate and measurement rules, the calendar-valid UTC check, the rebuild recipe for every guarded table, the ab_items guard, the strict adapter doubles and the note-count proof.
=======
First measured by a CI run (GitHub Actions `windows-latest`, run 44667533765) on `main` at `22f118e`: 810 tests, 4 skipped, 0 failed. Raised for tests added by Plan 1 T3/T4; reduced when the codex and zcode harnesses (124 tests) were removed in the Kimi-only scrub (Plan 1 T6a); raised again at S1a for that step's tests (path resolver, outbound-scan stub, agent-file allowlist, release lock); raised again by S-FX-2's second source family; raised at S1b for the scan engine and its policy pair, the incident store, the sweeper (caps, TTL, `\?\`), the quota/floor decisions, the dry-run sandbox, the launch preflight and the pinned skills, plus the two carried S1a fixes, the credential-free home seed, the scanned detach spec and the verifier environment allowlist; raised at S2-IF for the `control.db` and `trace.db` schema and its state vocabulary, the interfaces with their contract suite, the state-service transport, the incident-source gate and the interface freeze, and raised again in round 2 for the schema's constraints and comparison, the transport's identifier and snapshot rules, the expanded interfaces and contract suite, the per-definition freeze and the step-plan checks; raised again in round 4 for the rewrite-guard matrix (every guarded table, on every unique key, by every verb, through the shipped connection and a bare one), the guarded legal paths, the loop column types, the grant revival rules, the journal CHECK order, the A/B repeat rule, the incident import's fidelity rules, the complete success-call set and the SQLite ledger and lease-store doubles; raised at S2-P02 for the ledger (its revision rule and the four-verb guard matrix, the hash chain, the row writers, the G0 manifest import and the A/B waiver record), the anchor post with its read-back, the backup through the SQLite backup API, the failed schema change, the guarded-table rebuild recipe, the two-process write proofs and the two carried defects pinned for S2-IF-2; raised again at S2-P02 round 2 for the type grid and the read-back hash, the one unit per writer and its kill points, the state machine walked over every entity, the plan digest's council rule, the manifest pin and its reader, the A/B comparability rules, the anchor whose truth is the tracker's, the atomic backup and the restoring rules, and the guarded-table rebuild on every table.; raised again by the round-4 review follow-up for `UPDATE OR REPLACE` on a bare connection, the closed incident, verdict, candidate and grant rules, the one UTC spelling of `expires_at`, the transition-table refusal, the signature-cache test, and the SQLite receipt-store and authority-register doubles; raised at S2-P02 round 4 for the PASS/NO-OUTPUT-CHANGE waiver and tree rules, the rulings in the pin, the digest's whitespace and zero-reviewer holes, the writers' documented refusals and the three surviving mutants; raised at S2-P02 for the ledger only (the anchor and the backup moved to their own PR, #154): the revision rule, the hash chain, the row writers and their one unit, the type grid, the state machine over every entity, the G0 manifest pin and its reader, the plan digest's council rule, the A/B comparability rules, the two-process write proofs and the round-3 commit, pin and digest fixes; raised again in the follow-up's second round for the grant state table on every pair, the one-use-per-source rule, the closed candidate and measurement rules, the calendar-valid UTC check, the rebuild recipe for every guarded table, the ab_items guard, the strict adapter doubles and the note-count proof.
>>>>>>> step/S2-P02

| Suite | Ran | Skipped | Failed |
|---|---|---|---|
| packages/arguspilot/tests | 34 | 0 | 0 |
<<<<<<< HEAD
| core/tests | 885 | 0 | 0 |
=======
| core/tests | 859 | 0 | 0 |
>>>>>>> step/S2-P02
| evals/tests | 26 | 1 | 0 |
| harnesses/kimi-code/delegate/tests | 252 | 0 | 0 |
| harnesses/kimi-code/loop/tests | 53 | 0 | 0 |
| harnesses/kimi-code/replay/tests | 145 | 1 | 0 |
| harnesses/kimi-code/runner/tests | 157 | 0 | 0 |
| harnesses/kimi-code/wirewatch/tests | 15 | 0 | 0 |
| scripts/tests | 135 | 2 | 0 |
<<<<<<< HEAD
| **Total** | 1702 | **4** | **0** |
=======
| **Total** | 1676 | **4** | **0** |
>>>>>>> step/S2-P02

(The previous table printed a total of 770 with no `packages/arguspilot` row: the
row was added by S-IMP and the total was not, which is corrected here.)

## Skip reasons
- `evals/tests`: machine-local delegate roster not present.
- `harnesses/kimi-code/replay/tests`: production kill predicate absent, lands with #106 (TOOL-035).
- `scripts/tests` (2 skips; the log shows one distinct reason): elevated context, Administrators:F grants write by design; the assertion is about the non-elevated worker threat model.

## Notes
- No pre-existing failures at first measurement.
- Lowering a count is a deliberate, reviewed change to `baseline.json` (CODEOWNERS).
