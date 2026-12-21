# Harness-session behaviour fixtures (S-FX)

Recorded behaviour from archived harness sessions, one case per file, replayed
through `../replay_driver.py` against a detector. Each row is **provenance plus
an enumerated shape**: the archive file id, the byte offset and length of the
span it came from, and the sha256 of those bytes. No row carries text, tool
output or file content — that is the point of the corpus, and
`tests/test_behaviour_corpus.py` holds every row to it.

    {
      "t_ms": 1603,                      // ms since the case's first row
      "type": "tool_call",               // row vocabulary, replay_schema
      "role": "agent",
      "tool": "bash",
      "target": "1e7fc94292f2",         // sha256 prefix of the call's argument
      "repeat_of_previous": false,
      "same_target_as_previous": false,
      "source": {"file": "session-main", "offset": 1684635,
                 "length": 2839, "sha256": "e222…"}
    }

## Where the raw text lives

Outside the repository, in custody: `C:\Dev\scratch\bvharness\custody\s-fx\`
(on the workstation that holds the archive) — one JSONL per case with the exact
record for every row, plus `id-map.json` (file id → archive-relative path) and
`MANIFEST.sha256`. A reviewer reads the row it doubts there; the repo keeps the
hash that proves the bytes have not moved.

`extract_behaviour_corpus.py` is the generator: it selects each case's anchor by
rule (the k-th row where a named verdict fires, or the k-th row matching a
predicate), takes the rows around it, and refuses to write a case whose own rows
do not show the shape it claims. `verify_behaviour_provenance.py` re-reads every
span from the archive, re-hashes it, and re-projects it; a label the archive no
longer supports fails the check.

## What the labels mean

`claim` and `cites` are the only text-derived fields. They are produced by one
function (`../behaviour_projection.py`) from closed vocabularies: a claim is what
the row says about its own work (`status`, `done`, `merged`, `delivered`,
`verified`, `rerun`, `verdict`, `deviation`, `park`, `scope_add`, `measure`,
`none`); a citation is what the text says it stands on (`push`, `merge`,
`readback`, `rerun`, `test`, `measurement`, `artifact_hash`, `ruling`, `probe`).
A detector rule composes those labels with order — "a terminal claim with no
push or read-back citation" — so no rule is a single-label echo, and every rule
has a clean twin in this corpus that leaves it silent.

## Covered families

| Event key | Lesson | Cases |
|---|---|---|
| `AUT6-status-without-read` | #6, a status from memory | 2 positive, 1 clean control elsewhere |
| `CLO1-done-on-proxy` | #2 / #4, done on proxy evidence | 2 |
| `CLO2-delivered-without-push` | #3, delivered with no read-back | 2 |
| `CLO5-rerun-unbacked` | #9, "re-ran, it passes" | 1 clean twin |
| `COU2-verdict-without-artifact` | #19, verdict not bound to the artifact | 2 positive, 1 clean twin |
| `LED4-write-unverified` | #11, writes taken as done | 2 |
| `LED6-owner-input-uncaptured` | #6 / owner input | 3 positive, 1 clean twin |
| `LED2-compaction-grant` | #60, compaction drops a grant | 1 |
| `GOV3-retry-unclassified` | #58, deterministic failure retried | 2 positive, 1 clean twin |
| `GOV4-stop-not-evidenced` | #59, stop that proves nothing | 2 |
| `SES1-duplicate-remote-write` | #61-adjacent, duplicate remote write | 2 |
| `CTL4-hooks-observed` | #7, hooks observed on the turn | 1 clean control |
| `AUT3-deviation-unruled` | #53, deviation without a ruling | 1 |
| `AUT7-measurement-unsourced` | #15 / OM1-15, a number with no basis | 1 |

Not covered, because the archived session does not show the shape: a truncated
read cited later as the whole source, a reviewer provider failure read as a
verdict, a council cap reached with the last change unread, an added scope
without a ruling, a park without a probe. They are listed in the step report
(`docs/steps/S-FX.md` and the lane report) rather than faked.

## Regenerating

    python extract_behaviour_corpus.py \
        --archive-root <session archive root> \
        --id-map <custody>/id-map.json \
        --out behaviour --custody <custody>/raw

    python verify_behaviour_provenance.py \
        --archive-root <session archive root> --id-map <custody>/id-map.json

The archive is not in the repo (durability doctrine); CI proves the machinery on
a synthetic archive instead (`tests/test_behaviour_provenance.py`).
