# Harness-session behaviour fixtures (S-FX)

Recorded behaviour from an archived harness session, one case per file, replayed
through `../replay_driver.py` against a detector. Each row is **provenance plus
an enumerated shape**: the archive file id, the byte offset and length of the
span it came from, and the sha256 of those bytes. No row carries text, tool
output or file content.

## What is here, and why so little

Seven cases: four positive, three clean twins/controls. Two fidelity reviews cut
this corpus down twice; what is left is what a read of the raw span supports. The
classes with no honest instance are listed at the bottom of this file.

| Case | Class | Expects | Decisive row |
|---|---|---|---|
| `cou2-verdict-relay-fail` | verdict binding | `VERDICT_WITHOUT_ARTIFACT` | the relayed verdict, no hash cited |
| `cou2-verdict-relay-blocking` | verdict binding | `VERDICT_WITHOUT_ARTIFACT` | a round reported BLOCKING, no hash |
| `cou2-verdict-relay-blocking-again` | verdict binding | `VERDICT_WITHOUT_ARTIFACT` | a further round, no hash |
| `cou2-verdict-relay-short-read` | verdict binding | `VERDICT_WITHOUT_ARTIFACT` | a partial read reported BLOCKING, no hash |
| `aut6-verify-claim-with-run` | status from memory | none (twin) | the claim, with the run's result in the window |
| `led6-owner-input-midturn` | owner input captured | none (twin) | the mid-turn message as its own row |
| `ctl4-hooks-observed` | hooks observed | none (control) | a stop-hook summary with its count |

Each case carries an `undecided` list where the rows cannot settle something
(whether a hash was given outside the window; whether the mid-turn block is the
owner's text or the host's notice around it).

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
it — and refuses a row whose offset is not a projected row. That proves the labels
are **deterministic**, not that they are true; truth is the quoted span and the
reviewer's read.

## The projection, in one paragraph

A record becomes rows by a whitelist, and three things it must never do:

* **A copy is not an action.** `api-request-blob` records repeat an earlier turn
  inside the next request: a tool-use block whose `id`, a result block whose
  `tool_use_id`, or a blob's text whose hash was already emitted is dropped.
* **A preserved message is not an action.** A record whose `uuid` appears in a
  compaction's `preservedMessages` is a turn written *before* the compaction and
  put back at the resume point; its file position lies about its time, so it is
  not projected at all.
* **Host-injected text is not the owner's.** A user-role text starting with
  `<system-reminder>`, carrying `[SYSTEM NOTIFICATION - NOT USER INPUT]`, a
  `<task-notification>`, a local-command echo, or the continuation summary never
  becomes `owner_prompt` or `owner_input`. The real mid-turn message ("the user
  sent a new message while you were working") does, as an `owner_input` row.

`target` is the sha256 of a call's **whole argument set** (a Read at offset 200 and
one at 125 are different calls). `t_ms` is the record's own stamp, anchored on the
earliest stamp in the window; a record with no stamp (a blob) carries `null`, and a
stamp that runs backwards sets `clock_backwards: true` rather than being clamped —
row **order** is the file order, the clock is what the archive recorded.

`claim` and `cites` are sentence-scoped and negation-aware: a sentence that says
what did *not* happen, a quoted line, a table row, a tracker status called "Done"
or a smart-commit `#done` cannot become a claim, and a citation must sit in the
claim's own sentence. Even so the labels only **propose**; a positive case is kept
only where the custody justification records why its decisive label is right.

## Classes with no honest instance

No fixture is claimed for: a status-from-memory claim made *after* a compaction
(every candidate row turned out to be a preserved copy), a duplicate remote write,
a re-issued stop, an identical-argument retry, a write claimed without a read-back,
a grant used across a compaction, an owner input lost from a queue, a re-run
claimed without a run, a number with no measurement, a deviation without a ruling,
a delivery without a read-back, a done claim on proxy evidence. The reference
detector still carries those rules, and `tests/test_behaviour_corpus.py` fires each
one on a hand-built row set and holds its twin quiet — a rule specification, not a
fixture.

## Regenerating

    python extract_behaviour_corpus.py \
        --archive-root <session archive root> \
        --id-map <custody>/id-map.json \
        --out behaviour --custody <custody>/raw

    python verify_behaviour_provenance.py \
        --archive-root <session archive root> --id-map <custody>/id-map.json

The archive is not in the repo (durability doctrine); CI proves the machinery on
a synthetic archive instead (`tests/test_behaviour_provenance.py`).
