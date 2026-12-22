# S2-IF step plan: schema, state vocabulary and the frozen interfaces

Lane `S2-IF` of step S2, wave 1 (plan 4.3 row S2, "R7 interface-first"; 4.3a;
scope `docs/g0/scopes/S2.md`, "Wave 1, interface lane"). Branch `step/S2-IF`
cut from `origin/integration/s1` at `a00b6b1`. Wave 1's other lane is `S2-MT`
(the merge train, `core/merge_train.py`); the lead folded the train's
integration run into it, so wave 1 has two lanes, not three.

Round 2 answered the first two review sets on PR #149 (schema, transport,
interfaces, contract suite, freeze, plan); round 3 answers the second: the rules
that a trigger or CHECK enforces are now tested on every path (INSERT, UPDATE,
DELETE, INSERT OR REPLACE, UPSERT), the loop state carries every field the three
files persist, the spool and A/B keys are fixed before the freeze, the
interfaces gain the release, lookup, listing and condition-met calls, the
contract suite requires every valid call to succeed, and the freeze compares in
both directions with version-stable hashes. Every item has a test that failed on
`64b2fff` before the fix; the per-item evidence is in `r3-S2-IF.md`.

## What this lane delivers, and what it does not

Delivered: the `control.db` and `trace.db` schema as versioned migrations with
the closed state vocabulary (LED-1) and CHECKs generated from it, the typed
interfaces with their documented refusals, a contract test a consumer can run,
the typed not-implemented refusal for every call wave 2 implements, the
state-service transport, the incident source gate, and the interface freeze with
its change-note rule.

Not delivered here (wave 2 owns the behaviour and names it in
`docs/steps/S2.md`): the state service's verbs, the ledger's write paths, the
merge train (`S2-MT`), the incident store's import, the loop state's move off
`loopctl.py`, and every acceptance item that needs a running writer. Each such
row is marked PARTIAL in `r2-S2-IF.md` with the package that finishes it.

## Lane split inside S2-IF

| Work package | What | Interfaces |
|---|---|---|
| IF-A | Vocabulary and schema: the state lists, allowed transitions, migrations, upgrade-on-a-copy, fail-closed opens, the full-schema comparison, generated CHECKs and NOT NULL keys, the append-only event log, the incident-source marker, the usage UNKNOWN constraint | LED-1 (schema half), GOV-5 (storage half) |
| IF-B | Interfaces: typed signatures, refusal codes, documented refusals, unimplemented stubs, `init`/`reconcile`/`next`, the CFG-1 `data_policy` field, `TrackerAdapter` and `CodeHost` (including the branch, blob, check, approval and pinned-merge calls the train and the bar use), `Ledger.append` | 4.3a item 1, TRK-2, CFG-1 (`data_policy`) |
| IF-C | The consumer contract test: implemented and stub modes, return-type and answer-shape checks, one stateful scenario per interface, and a coverage test that every documented refusal has a case | Every interface above |
| IF-D | State-service transport: spool envelope, identifier shape, snapshot (future, payload-less, corrupt), the exclusive init lock | 4.3a default 1 |
| IF-E | Incident source gate: once `control.db` exists a missing or unmigrated store is refused, and the import is one transaction whose count must match | STO-4 (store half) |
| IF-F | The freeze: one canonical hash per definition (table, vocabulary, interface, codec, command, source), one file per note, and the check-note rules | 4.9 (schema/interface conflicts) |

## New file paths (the plan gives none)

| Path | What | Test |
|---|---|---|
| `core/state_schema.py` | vocabulary, `control.db` and `trace.db` migrations, open/migrate/upgrade-on-a-copy, the schema comparison, the incident-source marker | `core/tests/test_state_vocabulary.py`, `core/tests/test_state_schema.py` |
| `core/interfaces.py` | protocols, dataclasses, refusal codes, `DOCUMENTED_REFUSALS`, implicit adapter transport codes, stubs, `init`/`reconcile`/`next`, `data_policy` binding, `ProcessIdentity` | `core/tests/test_interfaces.py` |
| `core/contract_suite.py` | the checks a consumer runs; implemented mode, stub mode, scenarios, coverage | `core/tests/test_contract_suite.py` |
| `core/state_service.py` | spool request/answer, identifier rule, snapshot, init lock | `core/tests/test_state_service.py` |
| `core/incidents_store.py` | the incident source gate and the one-transaction import | `core/tests/test_incidents_store.py` |
| `core/interface_freeze.py` | per-definition hash, one file per note, the check | `core/tests/test_interface_freeze.py` |
| `docs/baseline/interface-freeze.json` | the frozen hashes | `test_interface_freeze` |
| `docs/baseline/interface-notes/` | one file per change note | `test_interface_freeze` |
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
| The state vocabulary is a closed list; an unlisted state or transition is refused; a same-state edit is a transition only through CAS; "unclassified"/"unverified" are not states and not end states; a draft plan cannot skip the published state; leases, grants, holds and plans have their own tables | LED-1 (R6, R10), 4.3 S2 cell | `test_state_vocabulary` | PASS |
| A DB of another version refuses; an unknown, unreadable or zero-byte file refuses as such; creation is explicit; a right-version file is compared object by object | LED-1 (R11), A3, A4, A17 | `test_state_schema.VersionTest`, `.SchemaComparisonTest` | PASS |
| A schema change runs on a copy; a failed migration leaves the original byte-identical; a rebuild of a referenced table works; concurrent first opens succeed or wait | LED-1 (R24), 5.1 Neon R24 row; A17 | `test_state_schema.UpgradeCopyTest`, `.VersionTest.test_concurrent_first_opens_all_succeed_or_wait` | PASS (copy rule); the release switch is S7a |
| Text keys are NOT NULL; numbers are numbers and counts are non-negative; every closed column has a CHECK; a state change carries both revisions; events are append-only | A5, A6, A13, A14 | `test_state_schema.KeyAndTypeTest`, `.ClosedListTest`, `.EventTest` | PASS |
| Duplicate event id refused; a second event claiming one resulting revision refused | LED-1 (R6), 5 #62, 5.1 R059/I2 | `test_state_schema.EventTest` | PASS (schema constraint); the writer is P02 |
| Missing usage stored UNKNOWN, never 0 | GOV-5 (R076/I11 row) | `test_state_schema.UsageTest` | PASS (schema constraint); the writer is P06 |
| Grants: OUTCOME_UNKNOWN, consumed once in SQL, a relay never active, an expired grant refused, a manifest names its blob | AUT-1, AUT-2 R21, A7, A16 | `test_state_schema.RegisterConstraintTest` | PASS (schema constraint); the register is P07 |
| Receipts: evidence fields NOT NULL, one passed per tree, an aborted one blocks nothing, a code-host run is a provider, a spool origin refused | LED-3, A8 | `test_state_schema.ReceiptShapeTest` | PASS (schema constraint); the store is P04 |
| Leases: one holder per exclusive group, a suite and an A/B exclude each other, an expired lease holds until reclaimed, a case-insensitive repo key, unreadable creation time storable, every resource kind | STO-2, GOV-6, A9 | `test_state_schema.LeaseConstraintTest` | PASS (schema constraint); the store is P05 |
| The loop state, gate, findings and journals: one identity per journal, two runner roots that number from zero fit, every field the three files persist has a column | A10 | `test_state_schema.LoopStateTest` | PASS (schema constraint); the move is P12 |
| A/B: a PASS or FAIL needs both arms in their columns, the planted-difference check, the repeated A, the tree and the attempt; a waiver names its verdict and is not transferable; per-item results | AB-1, A11 | `test_state_schema.AbTest` | PASS (schema constraint); the compare is S11-inc |
| Definitional rulings: CLOSED needs a candidate and a discriminating measurement; a condition records when it was met and the evidence; a refused measurement can be run again | AUT-7, A12 | `test_state_schema.RegisterConstraintTest` | PASS (schema constraint); the register is P08 |
| An open incident is unique on (lane, target), not on the target | STO-4, A1 | `test_state_schema.IncidentShapeTest` | PASS |
| Once `control.db` exists a missing or unmigrated incident store refuses; the import lands rows, record and marker together, and a wrong count refuses | STO-4, S1b carry, A2 | `test_incidents_store` | PASS (gate and import); the call-site change is held |
| Every interface has typed signatures and documented refusals; an unimplemented call refuses with the typed code; the calls a consumer names exist | 4.3a item 1, TRK-2, LED-3, STO-2, AUT-1, C1-C8 | `test_interfaces`, `test_step_plan.ConsumerTest` | PASS |
| A consumer can run one contract test against any implementation; it fails every wrong one; every documented refusal has a case | 4.3a item 1, D1, D2 | `test_contract_suite` | PASS |
| A spool request is one JSON file written under a temporary name and renamed; identifiers are one strict shape; a reused id refuses; a body is the request its path names; an answer goes to the session that asked; `ok` is a boolean | 4.3a default 1, B3 | `test_state_service.EnvelopeTest`, `.IdentifierTest` | PASS |
| A snapshot shows its tick time and reads STALE after two ticks; a future, payload-less, zero-byte or corrupt snapshot is stale with its reason | 4.3a default 1, B2 | `test_state_service.SnapshotTest` | PASS |
| `init` writes only under the exclusive lock and only while no governor is running; a corrupt snapshot or a lock of any wrong shape refuses and names the manual step | 4.3a default 1, B1 | `test_state_service.InitLockTest` | PASS (lock transport); the verb is P01 |
| The CFG-1 `data_policy` field is validated by the one engine, not a second dialect | CFG-1, STO-7 (5.1 SoT I14/Q3 row) | `test_interfaces.DataPolicyFieldTest` | PASS (field); enforcement is P10 |
| The schema and interface definitions carry one canonical hash per definition; a change without a note fails; two lanes on different definitions compose; two changes to one definition need a second note; the wire formats are inside the freeze | 4.9 (schema/interface conflicts), 5.1 RUN-2/LED-3 row, E1-E3 | `test_interface_freeze` | PASS |
| The document says what the check cannot stop | E4 | `test_interface_freeze.ShippedFreezeTest.test_the_document_says_what_the_check_cannot_stop` | PASS |
| Every acceptance item of the S2 row, scope and the 5/5.1 rows naming S2 has one owner; the order is acyclic and matches the text; a landed package needs no edit of the shared test | 4.3 S2 cell, scope, 5, 5.1; F1-F5 | `test_step_plan` | PASS (plan check) |
| MRG-3 train, the writers of every record, and every behaviour row | 4.3 S2 cell | — | NOT_DONE here — wave 2 (`P01`-`P12`) and `S2-MT` |

## Round 4: the two blockers

Both reviewers' blockers were real and are fixed here; nothing has landed, so
the schema is still migration 1 and the initial freeze is regenerated.

**B1 (schema).** A guarded row could be evicted through a *second* unique key:
`grants_guard` was written per primary key, so `INSERT OR REPLACE` on
`grants_one_live (scope, source_id)` deleted the consumed row. The fix is the
class, not the case: `_connect`/`_configure` set `PRAGMA recursive_triggers=ON`
(so REPLACE's implicit DELETE fires the DELETE triggers on the shipped
connection), and `state_schema.GUARDS` generates a `BEFORE INSERT` trigger for
**every** unique key of every guarded table, read from the DDL itself
(`PRAGMA index_list`/`index_info`), plus `BEFORE UPDATE`/`BEFORE DELETE`
triggers for the final rows — consumed grants, passed receipts, CONFIRMED
intents and their results, waivers, confirmed anchors, events, held leases and
open incidents. `GuardMatrixTest` derives the same keys from the schema and
tries INSERT, UPDATE, DELETE, INSERT OR REPLACE and UPSERT once through the
shipped open function and once through a bare `sqlite3.connect`; a new unique
key without a guard fails it. `GuardedLegalPathTest` keeps the paths that must
still work: aborted→failed→passed, UNKNOWN→LANDED→CONFIRMED, expiry and
revocation, OUTCOME_UNKNOWN→active→consumed, posted→confirmed, measurement
retry→close.

**B2 (freeze test).** `test_the_stored_hashes_are_this_tree_s` compared the live
tree with the freeze file and ignored the notes, so any package that added a
valid note turned CI red. It is replaced by stored-literal checks of the
renderer (`_stable`, `_annotation_name`, `_signature_text`) and a note-aware
`check()` of the shipped tree; `ChangeNoteEndToEndTest` proves the path on a
temporary copy of the tree: a column (and a signature) with a valid note keeps
`--check` and the shipped suite green, a comment-only edit needs no note.

Also in this round: `Ledger.connection()` and `contract_suite.seed()` (F1, F3),
the ledger's one revision rule (F2), success calls for every method (F5, 61
calls), the scenario bodies and call arguments inside the freeze (F4), the
incident import's fidelity rules (F6), `loop_state.version` as an INTEGER with
Job 0's `wires`/`stops` columns (F7), grant revival rules (F8), the journal
CHECK order and the A/B repeat rule (F9), and the SQLite test doubles (F10).

## Follow-up round (step/S2-IF-2): the five review items, with notes

The step merged at `58b5506` and five lanes build on the frozen files, so this
round keeps every signature and every column and moves only what the reviewers
named. Nothing has changed the *shape* of the schema, but the guard set, one
CHECK and the contract suite's definitions moved, so every change is in by
change note (`docs/baseline/interface-notes/`, reason "S2-IF round 4 review
follow-up"). Migration 1 is still edited in place — `58b5506` is an integration
branch and no real store exists; from the first real store on, only a new
migration is allowed (see S2.md).

- `contract_suite.seed` gives the seeded measurement its own script and hash, so
  the `record_measurement` case is a second row; the SQLite doubles now cover
  `ReceiptStore` and `AuthorityRegister` too, and the suite runs them on the
  real schema.
- the freeze test's renderer fixtures are `_fixture_*` functions in the test
  module, never the live protocol; the end-to-end cases key off a depth marker
  instead of the presence of a note, so they run in a tree that has one.
- the freeze's `suite:contract` covers each prepare function's body,
  `check_return_types` and `memory_connection`; the prepares are named functions
  (their literals are in the hash) rather than closures.
- S2.md says the factory calls `seed`, says P03/P04/P07/P12 take their
  connection from the ledger, says `incident` has no transition table (a typed
  refusal, not a `KeyError`), and gives the migration rule and the recipe for
  rebuilding a guarded table.
- `UPDATE OR REPLACE` is refused on every unique key of a guarded table on a
  bare connection; a revoked grant cannot return to `pending`; a second grant
  from a consumed scope/source is refused; closed incidents, verdicts and a
  closed ruling's candidates are final; `expires_at` has one UTC spelling.
- the expected-schema cache keys on the statements' content.

## Round 2 of the follow-up: the blocker, five points, three additions

The reviewer's blocker was a test that pinned the number of change notes:
`assertRegex(out, "change_note:[12]")`. It now counts the note files it finds and
expects exactly one more, and runs with 0, 1, 2 and 5 notes (the freeze suite in
the copy for each; all of `core/tests` for each in `b1_notes_proof.py`).

The five points: `seed` keeps D-1's registered script (`scripts/measure.py`,
`abc`) and only its *measurement* is a different row, so a register that accepts
only the registered script passes (a test does exactly that); the grant state
table is enforced on every pair and one approval is one use on INSERT and on
every UPDATE that could make a second one usable; `UPDATE OR REPLACE` cannot
overwrite a closed incident, a candidate or a measurement on a bare connection,
and neither a candidate nor a measurement can move into a closed ruling;
`consumed_at` has the same UTC rule as `expires_at` (calendar-valid too), the
sweep is documented as `consumed_at IS NULL`, and deleting a closed incident says
`incident_closed`; the expected-schema cache keys on the statements' content.

The three additions: every `CodeHost` and `TrackerAdapter` success call creates
what it needs through the interface (one documented `contract_seed()` for the
base branch, one blob, one run and one ticket), proved by a strict host with real
40-character SHAs that starts empty; `ab_items` is guarded like `ab_verdicts`
(`ab_item_final`) and both are in the guard matrix; and the rebuild recipe no
longer renames a table — it copies into `<t>_seed`, recreates `<t>` from its
stored DDL and re-creates its indexes and triggers, with the rename form tested
and recorded but not relied on.

## Method

Tests first: every file above is written and run against the unmodified tree
(red), then the module lands and the same test is run green. Databases live in
temporary directories only: no file is created under `C:\Dev\gov`, `state\` or
any governor root, and no real loop or gate state is read or written. No test
touches the network. Baseline counts rise; no test, gate or CI check is
weakened, skipped or deleted.
