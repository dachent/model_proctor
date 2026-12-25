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
| open incidents of this lane | `incidents_store.open_incidents` | one of the ticket's lane, or of a lane the store cannot name (STO-4) |
| unsettled remote writes | `RemoteWriter.pending` | one intent in INTENDED / WRITTEN / OUTCOME_UNKNOWN (LED-4) |
| held leases of this lane or its session | `LeaseStore.held` | one lease this lane holds, by **scope or owner** (STO-2) |
| an unaccepted restore | `resume.unaccepted_restore` | the drill id (LED-1) |
| open findings | `closure_store.open_findings` | a finding with no open owning ticket besides this one (CLO-3) |
| the ticket's branch | `git` on the worktree | uncommitted work; a head no remote has; a head the landed commit does not contain (CLO-2) |
| the runs of the landed commit | `CodeHost.runs_for_commit` | a red check with no later green run of the same check on the same tree (CLO-5) |

**Green is one word.** `GREEN` and `RED` are taken from `core/merge_train.py`; a
run is clean only on `GREEN` with at least one job name. Every other word — a
word nobody knows, `failed` (not this repository's word for red), a run with no
job, no run at all — is a residual or `not_given`, never a pass.

**The ticket.** `Ledger.bind_run` writes the two facts a close reads
(`runs.session_id`, `tickets.branch`); S7a-B's dispatch calls it. The lane is the
one of the session slot of the ticket's **latest** run and of no earlier run: a
latest run with no session is `not_given`, refused. A key the ledger does not hold,
in its own letters, is `ticket_unknown`.

**Ownership.** The ticket being closed owns nothing; a residual is owned only by
another ticket that exists and is not `DONE`. One refusal per unowned residual.

**The landed commit is required** (`landed_commit`, 40 lower-case hex, checked
before any read): a close is certified at the commit it landed (L3). Every run
read must carry that sha; a run of another tree is a failed source, never an
answer (L4). A moment is UTC with `Z` and is parsed; anything else is unknown and
heals nothing (L5).

**The branch.** The local head is `refs/heads/<the ledger's branch>`, never the
worktree's HEAD. **With a landed commit the only pass is: the landed commit
contains the local head, and the remote head of that branch too when the branch
still exists** (L1) — a pushed branch the landed commit does not contain is
unpushed work. The landed commit itself is fetched first and then, if the remote
refuses it, every head (L2); a missing branch is an answer, not an error, so the
every-day merge (into `main` or `integration/s2`, branch kept or deleted) passes in
a worktree that was never fetched. A git that cannot answer is `cannot tell` — a
**failed** source with its reason, never "not contained". Git runs with
`GIT_TERMINAL_PROMPT=0` and the clean environment of `core/ab_git`, so a remote that
wants a password cannot hang the close (L7).

**The caller's own writes.** `own_intents` names exact intent ids the caller is
settling in its own unit; they come back as `Result.settling` — `(intent_id, kind,
state)` — and are not residuals. An id that is not an open write **of this ticket**
is refused `intent_not_open`: settling another ticket's write would hide it.

**The two network reads.** `read_branch` and `read_runs` are handed in:
**P06 calls `check()` inside its own unit, makes both reads before that unit,
hands them in, and reads them again after it.** Without them this function makes
the reads itself (once each) and a read that cannot answer is a failed source.

```python
check(conn, ticket, path, landed_commit, repo=None, host=None, claims=(),
      evidence=(), read_branch=None, read_runs=None, run_repo=None,
      own_intents=())
```
`repo` is the worktree path git reads; `run_repo` is the `owner/name` the code
host names a repository by — two arguments for two things. The exact signature for
S6-C is in `lanes/s1/S6-A-seam.md` (outside this repository).

**Known limits.** (1) A lease counts for this lane when its scope or its owner is
this lane or the ticket's session; a lease held by another lane is not this
close's residual. (2) `RemoteWriter.drift` needs P01's tracker adapter and is not
read; the open-PR half of CLO-2 is `CodeHost.validate_delivery` (S5). (3) The CLI
has no code host, so its run source is `not_given` and it refuses; the close path
with a host is P06's.

## Pending control rows the merge turn adds

`docs/controls/pending.json` is S6-IF's in the draft's split; with S6-IF reduced,
this lane does not write it and lists what it needs instead. Four rows, all
`owner_step: "S6"`, all `state` implied pending:

| id | requirement | module | codes | acceptance test |
|---|---|---|---|---|
| `s6-a-closure-store-record` | CLO-1 | `packages/arguspilot/closure_store.py` | `closure_argument_missing`, `closure_store_unreadable`, `record_stale`, `record_unissued`, `record_undecodable`, `record_incomplete` | `test_closure_store.py::Record::test_a_stale_revision_writes_nothing` |
| `s6-a-closure-store-findings` | CLO-3 | `packages/arguspilot/closure_store.py` | `finding_exists`, `finding_unknown`, `finding_closed`, `finding_reason_missing` | `test_closure_store.py::Findings::test_a_finding_is_opened_and_closed_with_a_reason` |
| `s6-a-closure-verdict` | AB-1 | `packages/arguspilot/closure_verdict.py` | `store_unreadable`, `verdict_missing`, `verdict_undecodable`, `manifest_missing`, `items_missing`, `item_not_compared`, `items_all_same`, `item_unwaived`, `item_undeclared_change`, `waiver_not_owner`, `incomplete_is_no_verdict` | `test_closure_verdict.py::Incomplete::test_incomplete_cannot_be_waived` |
| `s6-a-closure-residual` | CLO-3 | `packages/arguspilot/closure_residual.py` | `store_unreadable`, `ticket_unknown`, `sources_incomplete`, `sources_not_given`, `residual_unowned` | `test_closure_residual.py::Residual::test_an_unowned_residual_refuses_close` |

The reason for each is the same shape as the store-backed rows sprint 1 already
carries: the module is a library and its shipped CLI reads a `control.db`, so a
registry seed's file fixtures cannot build the store the refusal needs; the
refusal is the code the row names, and the acceptance test above drives it.
