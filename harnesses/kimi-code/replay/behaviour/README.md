# Harness-session behaviour fixtures (S-FX)

Recorded behaviour from this harness project's own sessions, one case per file,
replayed through `../replay_driver.py` against a detector. Each row is
**provenance plus an enumerated shape**: the source file id, the byte offset and
length of the span it came from, and the sha256 of those bytes. No row carries
text, tool output or file content.

## Two source families, one row schema

| Family | Sources | Adapter |
|---|---|---|
| `claude` | Claude Code lead transcripts and the earlier session archive (JSONL records: `assistant`, `user`, `api-request-blob`, `system`, `queue-operation`) | `behaviour_projection.py` |
| `wire` | 28 Kimi Code host sessions (`agents/main/wire.jsonl`: `turn.prompt`, `prompt.steered`, `turn.cancel`, `prompt.aborted`, `interruptionReminder.*`, `turn.ended`, `context.append_loop_event`) | `kimi_wire_projection.py` |

The adapters emit the same neutral rows, so one detector and one fixture format
cover both. Every source file the id map names is checked against `SHA256SUMS`
before extraction and before verification; the id map (file id → root, relative
path, family) lives in custody, never in the repo.

## What is here

Sixteen cases, 63 rows: eight positive, eight clean twins/controls.

| Case | Class | Kind | Family |
|---|---|---|---|
| `ses1-steer-became-turn-spike` | SES-1 / LED-6 | positive, `STEER_BECAME_TURN` | wire |
| `ses1-host-notice-opens-turn-s-imp` | LED-6 attribution | clean control | wire |
| `ses1-host-notice-opens-turn-s1a` | LED-6 attribution | clean control | wire |
| `ses1-host-notice-opens-turn-s0` | LED-6 attribution | clean control | wire |
| `gov4-turn-after-cancel-c2` | GOV-4 | positive, `TURN_STARTED_AFTER_CANCEL` | wire |
| `gov4-turn-after-cancel-g1` | GOV-4 | positive | wire |
| `gov4-abort-then-cancel-clean` | GOV-4 | clean twin | wire |
| `ctl4-interruption-recorded` | CTL-4 | clean control | wire (its span overlaps `gov4-abort-then-cancel-clean`, which is fine: one case reads the abort, the other the cancel) |
| `cou2-verdict-relay-fail` | COU-2 | positive, `VERDICT_WITHOUT_ARTIFACT` | claude |
| `cou2-verdict-relay-blocking` | COU-2 | positive | claude |
| `cou2-verdict-relay-blocking-again` | COU-2 | positive | claude |
| `cou2-verdict-relay-short-read` | COU-2 | positive | claude |
| `cou2-verdict-relay-neon` | COU-2 | positive | claude (lead transcript) |
| `aut6-verify-claim-with-run` | AUT-6 | clean twin | claude |
| `led6-owner-input-midturn` | LED-6 | clean twin | claude |
| `ctl4-hooks-observed` | CTL-4 | clean control | claude |

Each case carries an `undecided` list where the rows cannot settle something.
The quoted sentence and the reason each decisive label holds are in custody at
`just-<case>.md`.

## Where the raw text lives

Outside the repository, in custody:
`C:\Dev\scratch\bvharness\custody\s-fx\` — `raw/` for this older corpus's raw
spans, `sources/` for the frozen source snapshots and `SHA256SUMS`, one JSONL per
case with the exact record for every row, and `just-<case>.md` per case. A
reviewer reads the row it doubts there; the repo keeps the hash.

## The projection, in one paragraph

A record becomes rows by a whitelist, and three things it must never do:

* **A copy is not an action.** `api-request-blob` records repeat an earlier turn
  inside the next request: a tool-use block whose `id`, a result block whose
  `tool_use_id`, or a blob's text whose hash was already emitted is dropped. A
  `context.append_message` whose prompt id a `turn.prompt` already opened is
  dropped the same way.
* **A preserved message is not an action.** A record whose `uuid` a compaction
  lists in `preservedMessages` — at the occurrence *after* that boundary — is a
  turn written before it and put back at the resume point; its file position lies
  about its time, so it is not projected. An original before a mid-file
  compaction stays.
* **A row's role comes from its origin.** A prompt is the owner's only when its
  origin is a user prompt; a `task` origin, a `cron` origin and a notify trigger
  are the host's rows. A background-task notification arrives as a "steered"
  message with a `task:` id and opens its own turn — the host talking, never a
  person's steer.
* **Host-injected text is not the owner's.** A user-role text starting with
  `<system-reminder>`, `[SYSTEM NOTIFICATION - NOT USER INPUT]`, a
  `<task-notification>`, a local-command echo, or the continuation summary never
  becomes `owner_prompt` or `owner_input`. The wire's injected messages
  (`origin.kind != "user"`) are dropped too.

Every wire row carries the record's own time (0 untimed records across the 28
wires), so a loop event is timed as precisely as a turn.

`target` is the sha256 of a call's **whole argument set**. `t_ms` is the record's
own stamp, anchored on the earliest stamp in the window; a record with no stamp
(a blob) carries `null`, and a stamp that runs backwards sets
`clock_backwards: true` rather than being clamped — row **order** is the file
order, the clock is what the source recorded. Anchors prefer a record that
carries its own stamp.

`claim` and `cites` are sentence-scoped and negation-aware: a negated sentence, a
quoted line, a table row, a tracker status called "Done" or a smart-commit
`#done` cannot become a claim, and a citation must sit in the claim's own
sentence. The labels only **propose**; a positive case is kept only where the
custody justification records why its decisive label is right.

## Classes with no honest instance

No fixture is claimed for: a status-from-memory claim after a compaction, a
duplicate remote write, a re-issued stop, an identical-argument retry, a write
claimed without a read-back, a grant across a compaction, an owner input lost
from a queue, an unbacked re-run, an unsourced number, an unruled deviation, a
delivery without a read-back, a done claim on proxy evidence, and — checked in
the lead transcripts — a review reaching its round cap with the last change
unread. The reference detector still carries those rules, and
`tests/test_behaviour_corpus.py` fires each on a hand-built row set and holds its
twin quiet: a rule specification, not a fixture.

## Regenerating

    python extract_behaviour_corpus.py \
        --archive-root <earlier archive root> --sources-root <frozen sources> \
        --sums <sources>/SHA256SUMS --id-map <custody>/id-map.json \
        --out behaviour --custody <custody>/raw

    python verify_behaviour_provenance.py \
        --archive-root <earlier archive root> --sources-root <frozen sources> \
        --sums <sources>/SHA256SUMS --id-map <custody>/id-map.json

The sources are not in the repo (durability doctrine); CI proves the machinery on
a synthetic archive instead (`tests/test_behaviour_provenance.py`).
