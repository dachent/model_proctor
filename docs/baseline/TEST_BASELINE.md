# Test baseline

Per-suite counts that CI must not fall below (`baseline.json`, compared by `scripts/check_baseline.py`). The table here is informational.

First measured by a CI run (GitHub Actions `windows-latest`, run 44667533765) on `main` at `22f118e`: 810 tests, 4 skipped, 0 failed. Raised for tests added by Plan 1 T3/T4; reduced when the codex and zcode harnesses (124 tests) were removed in the Kimi-only scrub (Plan 1 T6a); raised again at S1a for that step's tests (path resolver, outbound-scan stub, agent-file allowlist, release lock); raised again by S-FX-2's second source family; raised at S1b for the scan engine and its policy pair, the incident store, the sweeper (caps, TTL, `\?\`), the quota/floor decisions, the dry-run sandbox, the launch preflight and the pinned skills, plus the two carried S1a fixes, the credential-free home seed, the scanned detach spec and the verifier environment allowlist; raised at S2-IF for the `control.db` and `trace.db` schema and its state vocabulary, the interfaces with their contract suite, the state-service transport, the incident-source gate and the interface freeze, and raised again in round 2 for the schema's constraints and comparison, the transport's identifier and snapshot rules, the expanded interfaces and contract suite, the per-definition freeze and the step-plan checks; raised again in round 4 for the rewrite-guard matrix (every guarded table, on every unique key, by every verb, through the shipped connection and a bare one), the guarded legal paths, the loop column types, the grant revival rules, the journal CHECK order, the A/B repeat rule, the incident import's fidelity rules, the complete success-call set and the SQLite ledger and lease-store doubles; raised again by the round-4 review follow-up for `UPDATE OR REPLACE` on a bare connection, the closed incident, verdict, candidate and grant rules, the one UTC spelling of `expires_at`, the transition-table refusal, the signature-cache test, and the SQLite receipt-store and authority-register doubles; raised again in the follow-up's second round for the grant state table on every pair, the one-use-per-source rule, the closed candidate and measurement rules, the calendar-valid UTC check, the rebuild recipe for every guarded table, the ab_items guard, the strict adapter doubles and the note-count proof; raised again for the partial-index guard fix, the lease-store's `overdue` with its codes, the seeded head and registered script, the rebuild recipe with rows and child rows, and the faster note-count test; raised again for the ancestry-faithful host calls, the note-base guard, the note test that checks the count it reports, and the double's overdue grace; raised again for one open PR per ref pair, the merge-base note ledger tested through `check` and the CLI, the skip test that cannot be skipped, and the note stamp that keeps name order equal to write order, and the whole-second cut that keeps two notes in one second apart, and the spool's retry for a file a replace holds (reader, writer and await). Raised at S2-P04 round 4 for the sparse-checkout fix (`-c core.sparseCheckout=false` in the one git helper) and its three tests; counted on the merged tree after `integration/s1` 5646b99; raised again by S4 for the control registry's literal markers and one-file-per-module layout, the seed runner's interpreter-bound entry point and clean twin, the gate base, calibration and quarantine decisions, the agent-rule placement check, the hooks check's isolation and job object, and the rule register's pinned base values. Raised at S2-IF-5 (rounds 1 and 2) for the per-call refusal lists and the real-store table that checks them, the reserved `cap_exceeded` and `receipt_exists` codes, migration 2 (`usage` keys, its append-only guards and one test per mechanism), the host approval sources that replaced `C-N`, and the two receipt `receipt_exists` paths; counted on the tree that merges `integration/s1` 6c9dcbe; raised once more in round 3 for the weak-store test and the helper-vocabulary check; raised at S2-P09 for the LED-6 owner-input capture, the independent count, the custody copy and the evidence pass (77 tests).

Checks that need an installed tool are not in these counts, and they do not
skip: `core/tests/real_gitleaks_check.py` runs the pinned gitleaks where it is
installed and fails where it is not, by hand
(`python core/tests/real_gitleaks_check.py -v`). The two answers it reads are
proved on a fake, on any machine, by `core/tests/test_s4_preflight_binary.py`.

| Suite | Ran | Skipped | Failed |
|---|---|---|---|
| core/tests | 4332 | 0 | 0 |
| evals/tests | 26 | 1 | 0 |
| harnesses/kimi-code/delegate/tests | 288 | 0 | 0 |
| harnesses/kimi-code/loop/tests | 97 | 0 | 0 |
| harnesses/kimi-code/replay/tests | 145 | 1 | 0 |
| harnesses/kimi-code/runner/tests | 173 | 0 | 0 |
| harnesses/kimi-code/wirewatch/tests | 15 | 0 | 0 |
| packages/arguspilot/tests | 3362 | 0 | 0 |
| scripts/tests | 256 | 2 | 0 |
| **Total** | 8694 | **4** | **0** |

(The previous table printed a total of 770 with no `packages/arguspilot` row: the
row was added by S-IMP and the total was not, which is corrected here.)

## Skip reasons
- `evals/tests`: machine-local delegate roster not present.
- `harnesses/kimi-code/replay/tests`: production kill predicate absent, lands with #106 (TOOL-035).
- `scripts/tests` (2 skips; the log shows one distinct reason): elevated context, Administrators:F grants write by design; the assertion is about the non-elevated worker threat model.

## Notes
- No pre-existing failures at first measurement.
- Lowering a count is a deliberate, reviewed change to `baseline.json` (CODEOWNERS). Each raise was recounted on the merged head rather than taken from either side; the latest is S4 wave 2 part A round 4 at 1849 for `core/tests` on the tree that carries `integration/s1` 86d1d45, from discovery's own count and CI's `Ran N tests`: the pending file and its twenty-four tests, the coded CLIs with their seeds, the killed-child test's `late.txt` rule (a pid is not evidence on Windows), and round 4's four base-reader cases with the registry's two pinned keys. Recounted at S2-P08 round 4 on the tree that merges `integration/s1` 8da29f0 (S2-P06-B) by discovery: 1814 in `core/tests` without this package's file plus 62 = 1876, total 2693.
