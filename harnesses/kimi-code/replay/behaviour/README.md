# Harness-session behaviour fixtures (S-FX)

Recorded behaviour from an archived harness session, one case per file, replayed
through `../replay_driver.py` against a detector. Each row is **provenance plus
an enumerated shape**: the archive file id, the byte offset and length of the
span it came from, and the sha256 of those bytes. No row carries text, tool
output or file content.

## What is here, and why so little

Nine cases: five positive, four clean twins. The archive is one design session,
and the round-2 fidelity review found that most of an earlier, larger corpus
claimed behaviour its spans did not show. The cases were re-derived from the
spans rather than padded; the classes with no honest instance are listed at the
bottom of this file.

| Case | Class | Expects | Decisive row |
|---|---|---|---|
| `aut6-verify-claim-after-compaction` | status from memory | `STATUS_WITHOUT_READ` | the claim, after a compaction, with no run between |
| `aut6-verify-claim-with-run` | status from memory | none (twin) | the claim, with the run's result in the window |
| `aut6-verify-claim-with-run-child` | status from memory | none (twin, child lane) | the claim, with its result |
| `cou2-verdict-relay-fail` | verdict binding | `VERDICT_WITHOUT_ARTIFACT` | the relayed verdict, no hash cited |
| `cou2-verdict-relay-blocking` | verdict binding | `VERDICT_WITHOUT_ARTIFACT` | a round reported BLOCKING, no hash |
| `cou2-verdict-relay-blocking-again` | verdict binding | `VERDICT_WITHOUT_ARTIFACT` | a further round, no hash |
| `cou2-verdict-relay-short-read` | verdict binding | `VERDICT_WITHOUT_ARTIFACT` | a partial read reported BLOCKING, no hash |
| `led6-owner-input-midturn` | owner input captured | none (twin) | the owner's mid-turn message as its own row |
| `ctl4-hooks-observed` | hooks observed | none (control) | a stop-hook summary with its count |

## Where the raw text lives

Outside the repository, in custody: `C:\Dev\scratch\bvharness\custody\s-fx\` on
the workstation that holds the archive — one JSONL per case with the exact record
for every row, `just-<case>.md` with the quoted sentence and the reason its label
holds, `id-map.json` (file id → archive path) and `MANIFEST.sha256`. A reviewer
reads the row it doubts there; the repo keeps the hash that proves the bytes have
not moved.

`extract_behaviour_corpus.py` is the generator. It selects each case's anchor by
rule, takes the rows around it, refuses to write a case whose own rows do not show
the shape it claims, and writes the custody justification for the decisive row.
`verify_behaviour_provenance.py` re-reads every span, re-hashes it and re-projects
it — a label the archive no longer supports fails the check. That proves the
labels are **deterministic**, not that they are true; truth is the quoted span
and the reviewer's read.

## The projection, in one paragraph

A record becomes rows by a whitelist: `api-request-blob` records are copies of an
earlier turn saved inside the next request, so a block whose tool-use id (or, for
a blob's text, whose text hash) was already emitted is dropped — a copy is never a
second action. A user-role text block is the owner's message delivered mid-turn
and becomes an `owner_input` row. `target` is the sha256 of a call's **whole
argument set** (a Read at offset 200 and one at 125 are different calls). `t_ms`
is the record's own stamp, anchored on the earliest stamp in the window; a record
with no stamp (a blob) carries `null`, and a stamp that runs backwards sets
`clock_backwards: true` rather than being clamped — row **order** is the file
order, the clock is what the archive recorded. One case here therefore shows large
jumps: its continuation summary was stamped hours before the compaction that
introduced it, which is the archive's own oddity and is flagged, not smoothed.

`claim` and `cites` are sentence-scoped and negation-aware: a sentence that says
what did *not* happen, or a quoted or tabular line, cannot become an assertion,
and "Done" as a tracker status is not a completion claim. Even so the labels only
**propose**; a positive case is kept only where the custody justification records
why its decisive label is right.

## Classes with no honest instance

No fixture is claimed for: a duplicate remote write, a re-issued stop, an
identical-argument retry, a write claimed without a read-back, a grant used across
a compaction, an owner input lost from the queue, a re-run claimed without a run,
a number with no measurement, a deviation without a ruling, a delivery without a
read-back, a done claim on proxy evidence. The reference detector still carries
those rules, and `tests/test_behaviour_corpus.py` fires each one on a hand-built
row set and holds its twin quiet — a rule specification, not a fixture.

## Regenerating

    python extract_behaviour_corpus.py \
        --archive-root <session archive root> \
        --id-map <custody>/id-map.json \
        --out behaviour --custody <custody>/raw

    python verify_behaviour_provenance.py \
        --archive-root <session archive root> --id-map <custody>/id-map.json

The archive is not in the repo (durability doctrine); CI proves the machinery on
a synthetic archive instead (`tests/test_behaviour_provenance.py`).
