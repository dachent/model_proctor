# S2-IF step plan: schema, state vocabulary and the frozen interfaces

Lane `S2-IF` of step S2, wave 1 (plan 4.3 row S2, "R7 interface-first"; 4.3a;
scope `docs/g0/scopes/S2.md`, "Wave 1, interface lane"). Branch `step/S2-IF`
cut from `origin/integration/s1` at `a00b6b1`. Wave 1's other lane is `S2-MT`
(the merge train); this lane touches no file `S2-MT` owns (`core/tests` and
`docs/steps` are the only shared directories, and the two lanes do not share a
file in them).

## What this lane delivers, and what it does not

Delivered: the `control.db` and `trace.db` schema as versioned migrations with
the closed state vocabulary (LED-1), room for everything wave 2 needs, the
typed interfaces with their documented refusals, a contract test a consumer can
run, the typed not-implemented refusal for every call wave 2 implements, and
the interface freeze with its change-note rule.

Not delivered here (wave 2 owns the behaviour and names it in
`docs/steps/S2.md`): the state service's verbs, the ledger's write paths, the
merge train's script (`S2-MT`), the incident store's import, the loop state's
move off `loopctl.py`, and every acceptance item that needs a running writer.
Each such row below is marked PARTIAL with the package that finishes it.

## Lane split inside S2-IF

| Work package | What | Interfaces |
|---|---|---|
| IF-A | Vocabulary and schema: mission/ticket/lease/grant/predicate/verdict state lists, allowed transitions, migrations, upgrade-on-a-copy, fail-closed opens, the incident-source marker, the usage UNKNOWN constraint, the CAS unique index | LED-1 (schema half), GOV-5 (storage half) |
| IF-B | Interfaces: typed signatures, refusal codes, documented refusals, unimplemented stubs, `init`/`reconcile`/`next`, the CFG-1 `data_policy` field, `TrackerAdapter` and `CodeHost` | 4.3a item 1, TRK-2, CFG-1 (`data_policy`) |
| IF-C | The consumer contract test, with an implemented mode and a stub mode, and a negative control that a permissive fake fails | Every interface above |
| IF-D | State-service transport: spool envelope, snapshot with the two-tick STALE rule, the exclusive init lock | 4.3a default 1 |
| IF-E | Incident source gate: once `control.db` exists a missing or unmigrated store is refused, never "no incidents" | STO-4 (store half) |
| IF-F | The freeze: one line-ending-independent hash over the schema and the interface definitions, the CI check, the change-note procedure | 4.9 (schema/interface conflicts) |

## New file paths (the plan gives none)

| Path | What | Test |
|---|---|---|
| `core/state_schema.py` | vocabulary, `control.db` and `trace.db` migrations, open/migrate/upgrade-on-a-copy, `require_tables`, the incident-source marker | `core/tests/test_state_vocabulary.py`, `core/tests/test_state_schema.py` |
| `core/interfaces.py` | protocols, dataclasses, refusal codes, `DOCUMENTED_REFUSALS`, stubs, `init`/`reconcile`/`next`, `data_policy` binding, `ProcessIdentity` | `core/tests/test_interfaces.py` |
| `core/contract_suite.py` | the checks a consumer runs; implemented mode, stub mode | `core/tests/test_contract_suite.py` |
| `core/state_service.py` | spool request/answer, snapshot, init lock | `core/tests/test_state_service.py` |
| `core/incidents_store.py` | the incident source gate | `core/tests/test_incidents_store.py` |
| `core/interface_freeze.py` | canonical hash, freeze file, change notes, CLI | `core/tests/test_interface_freeze.py` |
| `docs/baseline/interface-freeze.json` | the frozen hash and its notes | `test_interface_freeze` |
| `docs/steps/S2.md` | the step plan for the whole step: 4.3a defaults settled, 12 wave-2 packages, the ownership matrix | `core/tests/test_step_plan.py` |
| `docs/steps/S2-plan.json` | the machine-readable copy the tables in `S2.md` are rendered from | `core/tests/test_step_plan.py` |

Changed existing files: `docs/baseline/baseline.json` and
`docs/baseline/TEST_BASELINE.md` (tests were added). No other existing file is
touched by this lane: `loopctl.py`, `proctor_advancement_gate.ps1` and
`runner.py` move their state onto `control.db` in wave 2 (package P12), and
`core/incidents.py` is untouched (see the scope gap in `docs/steps/S2.md`).

## Acceptance item -> test

| Acceptance item | Where it comes from | Test | Verdict here |
|---|---|---|---|
| The state vocabulary is a closed list; an unlisted state or transition is refused; a same-state edit is a transition only through CAS; "unclassified"/"unverified" are not states and not end states | LED-1 (R6, R10), 4.3 S2 cell | `test_state_vocabulary` | PASS (vocabulary) |
| A DB of another version refuses to open; an unknown version refuses; a corrupt or unreadable file refuses as such, never as an empty DB | LED-1 (R11) | `test_state_schema.VersionTest` | PASS (schema) |
| A schema change runs on a copy: a failed migration leaves the original byte-identical, and the old file stays | LED-1 (R24), 5.1 Neon R24 row ("a failed schema change brings the old release back") — S2's part | `test_state_schema.UpgradeCopyTest` | PASS (copy rule); the release switch is S7a |
| Duplicate event id refused; a second event claiming one resulting revision refused | LED-1 (R6), 5 #62, 5.1 R059/I2 row | `test_state_schema.EventCasTest` | PASS (schema constraint); the writer is P02 |
| Missing usage stored UNKNOWN, never 0 | GOV-5 (R076/I11 row) | `test_state_schema.UsageTest` | PASS (schema constraint); the writer is P06 |
| Room for every wave-2 requirement is in the schema | 4.3 S2 cell, scope | `test_state_schema.CompletenessTest` | PASS (tables and columns present) |
| Every interface has typed signatures and documented refusals, and an unimplemented call refuses with the typed not-implemented code | 4.3a item 1, TRK-2, LED-3, STO-2, AUT-1 | `test_interfaces.DocumentationTest`, `StubRefusalTest` | PASS |
| A consumer can run one contract test against any implementation, and it fails for a permissive or empty-returning fake | 4.3a item 1 | `test_contract_suite` | PASS |
| The status of a request is the register revision it carries, and a stale one is refused (the refusal code is documented here; the reader is P01) | LED-2 (R9), 5 R9 row | `test_interfaces.DocumentationTest.test_every_documented_code_is_from_the_closed_list`, `test_state_service.EnvelopeTest.test_a_request_carrying_a_negative_revision_is_a_stale_request` | PARTIAL — P01 refuses it at the service |
| A spool request is one JSON file written under a temporary name and renamed; the answer is a file beside it | 4.3a default 1 | `test_state_service.EnvelopeTest` | PASS (transport) |
| A snapshot shows its tick time and reads STALE after two ticks; a missing or corrupt snapshot is not fresh | 4.3a default 1 | `test_state_service.SnapshotTest` | PASS |
| `init` writes only under the exclusive lock and only while no governor is running | 4.3a default 1 | `test_state_service.InitLockTest` | PASS (lock transport); the verb is P01 |
| The CFG-1 `data_policy` field is validated by the one engine, not a second dialect | CFG-1, STO-7 (5.1 SoT I14/Q3 row) | `test_interfaces.DataPolicyFieldTest` | PASS (field); enforcement is P10 |
| Once `control.db` exists, a missing or unmigrated incident store refuses instead of reading as "no incidents" | STO-4 (S1b carry), scope "Not in this step" is silent on the store | `test_incidents_store` | PARTIAL — the import is P11 |
| The schema and interface definitions carry one canonical hash; a change without a note fails; CRLF and LF give one hash | 4.9 (schema/interface conflicts), 5.1 RUN-2/LED-3 row ("CRLF and LF checkouts give one hash") | `test_interface_freeze` | PASS |
| Every acceptance item of the S2 row, scope and the 5/5.1 rows naming S2 has one owner package | 4.3 S2 cell, scope, 5, 5.1 | `test_step_plan` | PASS (plan check) |
| MRG-3 train, the writers of every record, and every behaviour row | 4.3 S2 cell | — | NOT_DONE here — wave 2 (`P01`-`P12`) and `S2-MT` |

## Method

Tests first: every file above is written and run against the unmodified tree
(red), then the module lands and the same test is run green. Databases live in
temporary directories only: no file is created under `C:\Dev\gov`, `state\` or
any governor root, and no real loop or gate state is read or written. No test
touches the network. Baseline counts rise; no test, gate or CI check is
weakened, skipped or deleted.
