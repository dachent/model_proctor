# S6-A — closure store, verdict reader, residual check

Lane S6-A of sprint 2 (`briefs/S6-A.txt`). Base: `integration/s1` = `1c011f4`.
Packages, in this order: **S6-IF (reduced, ruling S2-2)**, **P04**, **P03**. This
document grows one section per package as each lands.

The step draft is `C:/Dev/scratch/bvharness/lanes/s1/S6-plan-draft.md`; the lead's
rulings that change it are in `briefs/sprint2-rulings.md`. Where the draft and a
ruling differ, the ruling is followed and the difference is named here.

## What the rulings changed for this lane

- **S2-2**: the S6-IF interface lane is dropped — no table, no change to
  `core/state_schema.py`, `core/interfaces.py` or `core/contract_suite.py`. The
  closure record, the acceptance items with their text hashes and the findings are
  **ledger events** (`Ledger.append`, revision CAS, `state_to` NULL) behind
  `packages/arguspilot/closure_store.py`, which takes S6-IF's place in wave 1. The
  store's reads count found / read / failed (CTL-2). S6's scope excludes the
  ledger and the state service: nothing here writes either.
- **S2-3**: new refusal codes live in the module that raises them, with registry
  rows; `interfaces.CODES` is not extended. Each module here therefore has its own
  `CODES` tuple and its own `*Refused` exception, and its codes are listed as rows
  for `docs/controls/pending.json` in the lane report (that file belongs to the
  merge turn).
- **F4 corrected** (S6): `PASS` and `NO OUTPUT CHANGE` close; `FAIL` or
  `NOT_MEASURED` closes only with an owner waiver for every such item;
  `INCOMPLETE` is no verdict — it is repeated and cannot be waived (AB-1: a waiver
  covers an item, never the run).
- **R-S2-1** put `TrackerAdapter.set_field` in S-PLN, so this lane no longer needs
  a frozen addition for the record field.

## S6-IF (reduced) — `packages/arguspilot/closure_store.py`

Two entity types on the one ledger, and no table:

| entity | id | events | the current one |
|---|---|---|---|
| `closure_record` | the ticket key | `issued`, `cleared` | the last `issued` no `cleared` follows |
| `closure_finding` | the finding id | `open`, `closed` | the last event |

The record event carries what CLO-1 R24 names: `acceptance_text_hash` (the
ledger's canonical text hash, so CRLF and LF agree), `landed_commit`, `verdict_id`
or `waiver_ids`, the acceptance items each with its own `text_hash`, and
`record_hash` over exactly those (`record_hash`, `canonical_record`). The hash
covers what the record was issued for, never when or by whom — so P05 can compare
a record with the ticket as it is now, and P07 can find a record stale by another
hash rather than by trust.

The CAS is the ledger's: every call takes `expected_revision`, and the revision is
read **inside** the write's unit, so a caller's check before the transaction can
never be the one that decides. A moved revision is `record_stale` and writes
nothing. A cleared record is `record_unissued` for a second clear; a ticket with
no record reads as an empty, legitimate read (the Done gate is P06's, not the
store's).

A read returns a `Reading` with `found`, `read` and `failed`; an event whose
payload cannot be decoded is `failed` and the read **refuses** with the counts
(`record_undecodable`) — it is never "no record", which is the shape a cleared
field would have.

What wave 2 may rely on (frozen for this sprint):

```python
ClosureStore(ledger)                       # over the ledger's connection
store.read_record(conn, ticket)            # Reading(rows=[Record]|[], counts)
store.current(conn, ticket)                # Record | None, refuses when unreadable
store.revision(conn, ticket)               # the expected_revision for this ticket
store.issue_record(conn, ticket, acceptance_text, landed_commit,
                   expected_revision, verdict_id=None, waiver_ids=(),
                   items=((item, text, receipt_id, observed), ...))
store.clear_record(conn, ticket, reason, expected_revision)
store.record_finding(conn, finding_id, ticket, source, summary,
                     owner_ticket=None)
store.close_finding(conn, finding_id, by, reason, expected_revision)
store.findings(conn, ticket=None)          # Reading of every finding
store.open_findings(conn, ticket=None)     # the ones that still hold something
```

`Record.items` are `{item, text_hash, receipt_id, observed}`; `text_hash` is
stamped by the store and a caller's disagreeing hash is refused (one hash rule).

**Acceptance (draft rows this package carries).** Row 13 (CLO-1, CTL-1) needs
every module registered or pending: this module ships a CLI and raises ten codes;
its pending rows are in the lane report (`docs/controls/pending.json` is the merge
turn's file, S6-IF's alone per the draft). No registry file is written because a
live control's seed has to drive the shipped entry point to a named refusal with a
clean twin that exits 0 — and both need a `control.db`, which a seed's file
fixtures cannot build (the same reason `core/grant_register.py` and the other
store-backed controls sit in `pending.json` instead of `docs/controls/registry/`).

Tests (`packages/arguspilot/tests/test_closure_store.py`, 32 tests, 5.2 s):
`Record.*`, `Items.*`, `Incomplete.*`, `Clear.*`, `Counts.*`, `Findings.*`,
`Cli.*`, `Ordinary.test_the_normal_way`.

Guard mutants (each broken once, each red; output kept in
`C:/Dev/scratch/bvharness/lanes/s1/S6-A/probe/mutants-closure-store.txt`):
the revision compare, the failed-read refusal, the items requirement, the
verdict-or-waiver requirement, the caller-hash agreement, the closed-finding rule,
the close reason.

## P04 — `packages/arguspilot/closure_verdict.py`

One reader, three questions, and the F4 table in one place (`judge`):

- **reportable** — the manifest both arms ran. A verdict whose A run carries no
  manifest hash, whose B arm has none for the three two-armed verdicts, or whose
  arms ran different manifests is `manifest_missing` and reports nothing (5 #17,
  AR1-46's shape).
- **usable** — `PASS` / `NO OUTPUT CHANGE` close by their items; `FAIL` /
  `NOT_MEASURED` close only with the owner's waiver for exactly every item that
  is not `same`; `INCOMPLETE` never closes and **no waiver reaches it** (a waiver
  covers an item, never the run).
- **per item** — path, result, whether the verdict declared it, the waiver that
  covers it.

The reader re-walks the items rather than trusting the writer, because the writer
is another module and a verdict row is individually plausible: a changed item
inside a `PASS` needs its declaration (or its waiver), a `NO OUTPUT CHANGE` with
a changed item is refused, a `FAIL` whose every item is `same` explains nothing,
and a waiver whose owner source is empty is nobody's act (AUT-2).

What wave 2 may rely on (frozen for this sprint):

```python
closure_verdict.assess(conn, verdict_id) -> Answer   # usable, reportable, items, reasons
closure_verdict.assess_sprint(conn, sprint)          # the sprint's latest, or verdict_missing
closure_verdict.latest_verdict(conn, sprint)         # the row, or None
closure_verdict.judge(verdict, items, waivers, declared)  # the table alone
```

`Answer` is a value, not a boolean: `usable`, `reportable`, `manifest`, `items`,
`reasons` (code + detail each), `counts` (items found / read / failed) and
`codes`. A question that cannot be answered from the store **refuses**
(`VerdictRefused`) instead of returning an answer: a sprint with no verdict is
`verdict_missing`, and a store that will not open is `store_unreadable`.

**Acceptance (draft rows this package carries).** Row 3 (`Done` without a verdict
or a waiver refused) and row 29 (`AG/SoT D32 I16`) are the Done gate's rows —
P06's `test_done_ask.py` closes them and consumes this reader; the reader's own
half is `Fail.*`, `NotMeasured.*` and `Incomplete.test_incomplete_cannot_be_waived`.
Row 16 (5 #17: a verdict without a manifest is not reportable) is
`Manifest.test_a_verdict_without_a_manifest_hash_is_not_reportable` with its
clean twin.

Tests (`packages/arguspilot/tests/test_closure_verdict.py`, 30 tests, 5.3 s):
`Pass.*`, `NoChange.*`, `Manifest.*`, `Fail.*`, `NotMeasured.*`, `Incomplete.*`,
`Items.*`, `Waiver.*`, `Latest.*`, `Cli.*`, `Ordinary.test_the_normal_way`.
Verdicts are recorded through the real writer (`Ledger.record_verdict`); the
shapes the writer refuses are written directly, which is the store the reader
must not trust.

Guard mutants (each broken once, each red on the named test; output kept in
`C:/Dev/scratch/bvharness/lanes/s1/S6-A/probe/mutants-closure-verdict.txt`):
INCOMPLETE never closes, the manifest is required, the two arms must share one
manifest, a waiver covers exactly its item, an undeclared change refuses a PASS, a
FAIL of all-`same` items explains nothing, a waiver needs its owner, every
compared path has an item, an item names a compared path, the latest verdict of
the sprint.


## Touch points

- `packages/arguspilot/closure_store.py` (new, S6-IF reduced)
- `packages/arguspilot/closure_verdict.py` (new, P04)
- `packages/arguspilot/tests/test_closure_store.py`, `test_closure_verdict.py` (new)
- `docs/steps/S6-A.md` (this file)
