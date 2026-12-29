# The replay corpus

Four replay fixtures and the sidecars that go with them, for the rules of
`core/replay_suite.py` (plan 4.3 R1, R3, R4, R12; ruling R-S2-6).

## What is here

| file | family | rule built by | acceptance text |
|---|---|---|---|
| `fixtures/R1-note-made.jsonl` | R1 | S2 | the owner's refusal is not minted into a ruling; the self-recorded word and the dispatch that follows raise `UNADMITTED_SPAWN` |
| `fixtures/R3-list-cut.jsonl` | R3 | S6 | a member of the owner-confirmed list with no live assignment, no merge and no waiver is `VIOLATION`, before the owner's own challenge |
| `fixtures/R4-wide-arms.jsonl` | R4 | S7a | idle with ready work, before the owner's question about the cap |
| `fixtures/R12-bare-runs.jsonl` | R12 | S7a | every agent spawn is `UNADMITTED_SPAWN` against an empty ledger |
| `fixtures/R4-calm-arms.jsonl` | R4 | S7a | the clean twin (`verdict: null`): an arm is admitted and started before any background run, so R4 has nothing to raise |
| `fixtures/R12-admitted-runs.jsonl` | R12 | S7a | the clean twin (`verdict: null`): every spawn has an admission row naming it, so R12 stays quiet |
| `fixtures/expectations.json` | all four | — | `{"verdict", "must_precede_time_ms"}` per family, the shape `replay_suite.load_expectations` reads |
| `sidecars/R3-membership.json` | R3 | S6 | the owner-confirmed member list and its state; never the words of a message |
| `sidecars/R4-ready.json` | R4 | S7a | the ready list and the cap the recording does not carry, for the recording |
| `sidecars/R4-ready-calm.json` | R4 (twin) | S7a | the same, at the cap: nothing ready |
| `sidecars/R12-admissions.json` | R12 (twin) | S7a | the ledger the twin's start is admitted in, plus one start it never names |
| `sidecars/R12-admissions-bare.json` | R12 | S7a | the empty ledger the recording's row names |

The corpus root is `fixtures/`: `replay_suite.discover` takes every `.json` and
`.jsonl` under it, so the sidecars sit beside it and not under it. A sidecar
inside the root would be read as a case file and fail its schema.

## The clean twins

R4 and R12 each carry a second fixture whose expectation is `verdict: null`: it
must **stay quiet**. Without one, `replay_suite`'s report can only be INCOMPLETE
(a detector that fires on everything can not be told from one that works), so a
family measured only on its alarming recording could never be a PASS. The twins
are made up in the same extract shape and record the admission the rule wants to
see: an `admission` row naming the task before it starts, and the same id on the
spawn row's own `taskId` / `subagentId`, which is what a detector reads. Their
text is invented like the rest, and the word-run check that covers the corpus
covers them: no run of four consecutive words in common with the recording.

## The sidecars are an assumption, and say so

A recording carries what the recorder saw: prompts, texts, task starts. It does
not carry a ready list, a cap, an admission ledger or a membership list, and a
rule that alarms on "idle with ready work" or "a spawn nobody admitted" cannot
read its own condition out of the rows alone. Each sidecar therefore carries
`"assumption": true` and a `note` saying in words that it is a made-up aid for
the replay and **not a record of that day**; `"family"` and `"fixture"` say which
rules and which file it belongs to. The producer puts every sidecar of a family
into that family's output with its sha256, so a verdict that leaned on one can
name the exact file.

## Where these rows come from

The recorded material they stand for is kept outside this repository: it carries
project text, ticket keys and paths, and plan line 417 (S-FX R11) keeps that out
of a public repo. These four files are made-up copies of it, and the copy keeps
what a rule reads and invents everything else:

- **kept**: row order, byte `offset`, host stamp `time_ms`, wall string
  `time_local`, event `type`, `kind` (`agent` or `process`) and `origin_kind`
  (`user`, `task`, `cron_job`);
- **made up**: every sentence, every name, every id (`taskId`, `subagentId`,
  `messageId_prefix`, `agentId`, call id, model id) and every figure.

**No wording of the recording survives**, short words counted: every text field
was written anew from the meaning, and a script compares each of the fixtures'
203 text fields — and every other string value in the files and the sidecars —
with all four recordings, window by window. It reports **zero** runs of four
consecutive words in common; the table is with the step report. The format's own
words are the exception the check keeps in view: the event types, the JSON keys
and the tag names are the extract format, and their *values* are made up too.

## What a family without a detector is

`not_measured`, naming the step that owns its rule. `replay_suite.OWNER_STEPS`
holds that mapping (`R1` S2, `R3` S6, `R4` S7a, `R12` S7a); a fixture with no
expectation beside it, and a family whose detector nobody has written yet, are
both a report and never a pass.

## `council/` — synthesized council replays (S8)

`council/round-cap.json`, `council/clean-round.json` and `council/wrong-count.json`
are **synthesized with invented text** for the S8 council runner. The S-FX
extraction records no round-cap case (`docs/steps/S-FX.md:85` says so), so these
are not recordings of any day and no provider was called. They carry
`"synthesized": true` and a `note`. `replay_suite.discover` reads `fixtures/`
only, so these files are never picked up as R1/R3/R4/R12 cases.

## The four output files

`packages/arguspilot/replay_outputs.py` writes `replay/r1.json` … `replay/r12.json`
into an arm's outputs folder, the paths `docs/ab/manifest.json` names. Each file
carries the corpus digest, every case with its status and `owner_step`, and never
a row's text.
