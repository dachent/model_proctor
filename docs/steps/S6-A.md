# S6-A — closure store, verdict reader, residual check

Lane S6-A of sprint 2 (`briefs/S6-A.txt`). Base: `integration/s1` = `1c011f4`.
Packages, in this order: **S6-IF (reduced, ruling S2-2)**, **P04**, **P03**. This
document grows one section per package as each lands.

The step draft and the lead's rulings that change it are the sprint's brief and
ruling files, kept outside this repository. Where the draft and a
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
or `waiver_ids`, the acceptance items each with its own `text_hash`, the ruling's
source id, and `record_hash` over exactly those — both lists sorted, and each item
with its `receipt_id` and `observed`, so a swapped receipt or observable is a
different record (N1). **Every read recomputes the hash**: a stored hash that
does not recompute is `record_undecodable`, never a record. The hash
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
field would have. Every event is decoded in one place (`_record`, `_finding`), and
every field is checked there: an event holding only `{"action": "issued"}` is
undecodable, not a record with empty fields, and a payload whose `items` is a
string or a number is refused there rather than raising out of the reader (B7).

`issue_record`, `clear_record`, `record_finding` and `close_finding` build the
value they return **inside their own unit**, so a second writer's record is never
returned as this caller's, and a read-back that fails rolls the whole write back
(B8). A store that is busy surfaces as the ledger's `InterfaceRefused` with
`lock_held` — the frozen word — not as a `ClosureRefused`, and wave 2 must catch
both (N8).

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
the lane's own mutation log (outside the repository)):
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
the lane's own mutation log (outside the repository)):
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

## P03 — `packages/arguspilot/closure_residual.py`

The residual set is read from the stores, never from the closer's list (CLO-3
R11). Seven sources, each read through the module that owns it:

| source | read through | residual |
|---|---|---|
| open incidents | `incidents_store.open_incidents` | one incident per row (STO-4: closed by the owner with a record) |
| unsettled remote writes | `RemoteWriter.pending` | one intent in INTENDED / WRITTEN / OUTCOME_UNKNOWN (LED-4) |
| held leases | `LeaseStore.held` | one lease (STO-2) |
| an unaccepted restore | `resume.unaccepted_restore` | the drill id (LED-1) |
| open findings | `closure_store.open_findings` | a finding with no open owning ticket (CLO-3) |
| the lane's remote branch | `git status --branch` + `git ls-remote origin <branch>` | the last commit is not on the remote (CLO-2) |
| a healed claim | `CodeHost.read_run` + `runs_for_commit` | a red check claimed green without a new run on **that** tree (CLO-5) |

**Ownership.** A residual is owned only when it names a ticket that exists and is
not `DONE`. An incident, a lease, an unaccepted restore, an unpushed commit and
an unhealed claim name no such ticket, so **each one refuses the close on its
own** (`residual_unowned`, one refusal row per residual). A finding closed by the
lead with a reason is not a residual at all (CLO-3 R24).

**Counts (CTL-2).** `found` / `read` / `failed` over the sources; a source that
failed refuses with the counts (`sources_incomplete`), and a source that was not
given refuses (`sources_not_given`) — a check that cannot read the run history or
the remote branch cannot certify the set. Files the close request rests on are
read through `gate_base.read_required`, so one readable file among unreadable ones
fails with the counts.

**What wave 2 may rely on:**

```python
closure_residual.check(conn, ticket, path, repo=None, host=None, claims=(),
                       evidence=(), read_branch=None) -> Result
closure_residual.remote_branch(repo)              # (head, branch, remote_sha)
closure_residual.healed(host, repo, check, failed_run_id)  # (bool, run id)
```

`Result` carries `residuals`, `refusals` (one per unowned residual), `sources`
and `counts`; `usable` is `not refusals`. `read_branch` is the remote read-back a
caller that has already made it can hand in; the CLI makes it with git.

**Known limits.** (1) Incidents are read for every lane: an incident blocks its
lane, and this check has no lane for the ticket, so an incident anywhere refuses
the close (fail-closed, named in the detail). (2) The healed leg runs for a claim
the caller passes; a red check nobody claims is caught by the findings source, not
by this leg. (3) `RemoteWriter.drift` (the remote listing) needs a tracker
adapter, which P01 ships; it is not read here. (4) A branch that is not on the
remote is a residual; whether the remote branch has an open PR at that commit is
CLO-2's other half, read through `CodeHost.validate_delivery` at S5.

**Acceptance (draft rows this package carries).** Row 14 (5 #9, CLO-5) is
`Healed.test_a_healed_claim_without_the_same_check_rerun_is_refused`; row 19
(5 #27, #28, CLO-3) is `Residual.test_an_unowned_residual_refuses_close`; row 26
(5.1 Neon R24, CLO-2) is `Unpushed.test_a_lane_with_an_unpushed_last_commit_is_not_complete`;
row 28 (5.1 Neon R24, CTL-2) is
`Counts.test_one_readable_file_among_unreadable_ones_fails_with_the_counts`; row
30 names rows 19, 26 and 28.

Tests (`packages/arguspilot/tests/test_closure_residual.py`, 28 tests): `Residual.*`,
`Unpushed.*`, `Healed.*`, `Counts.*`, `Cli.*`, `Ordinary.*`. Two tests read a real
git repository with a bare origin (built once per process and copied per test);
the others are injected through `read_branch` so a run does not pay a git process
per case — on this machine a single git call costs about 1.5 s.

Guard mutants (each broken once, each red; output kept in
the lane's own mutation log (outside the repository)): an
unowned residual refuses, ownership is an open ticket, each of the seven sources is
a residual, the remote read-back, a branch with no remote, healed needs the same
tree, healed needs the same check, a failed source refuses with the counts, a
source not given is not a pass, the evidence inputs are read.

## Pending control rows the merge turn adds

`docs/controls/pending.json` is S6-IF's in the draft's split; with S6-IF reduced,
this lane does not write it and lists what it needs instead. Four rows, all
`owner_step: "S6"`, all `state` implied pending:

| id | requirement | module | codes | acceptance test |
|---|---|---|---|---|
| `s6-a-closure-store-record` | CLO-1 | `packages/arguspilot/closure_store.py` | `closure_argument_missing`, `closure_store_unreadable`, `record_stale`, `record_unissued`, `record_undecodable`, `record_incomplete` | `test_closure_store.py::Record::test_a_stale_revision_writes_nothing` |
| `s6-a-closure-store-findings` | CLO-3 | `packages/arguspilot/closure_store.py` | `finding_exists`, `finding_unknown`, `finding_closed`, `finding_reason_missing` | `test_closure_store.py::Findings::test_a_finding_is_opened_and_closed_with_a_reason` |
| `s6-a-closure-verdict` | AB-1 | `packages/arguspilot/closure_verdict.py` | `store_unreadable`, `verdict_missing`, `verdict_undecodable`, `manifest_missing`, `items_missing`, `item_not_compared`, `items_all_same`, `item_unwaived`, `item_undeclared_change`, `waiver_not_owner`, `incomplete_is_no_verdict` | `test_closure_verdict.py::Incomplete::test_incomplete_cannot_be_waived` |
| `s6-a-closure-residual` | CLO-3 | `packages/arguspilot/closure_residual.py` | `store_unreadable`, `sources_incomplete`, `sources_not_given`, `residual_unowned` | `test_closure_residual.py::Residual::test_an_unowned_residual_refuses_close` |

The reason for each is the same shape as the store-backed rows sprint 1 already
carries: the module is a library and its shipped CLI reads a `control.db`, so a
registry seed's file fixtures cannot build the store the refusal needs; the
refusal is the code the row names, and the acceptance test above drives it.
