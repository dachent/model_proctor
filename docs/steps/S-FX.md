# Step plan — S-FX (replay fixtures of harness-session behaviour)

Lane: `>> s1/S-FX`. Branch `step/S-FX` cut from `origin/integration/s1` (head `a30aa82`).
Step row: plan 4.3 `S-FX`; consumers: `S11-inc` (incremental replay runner), `S8` (council-cap
replays on recorded reviewer outputs), `S6` (closure replays); plan 5 preamble ("the rest are
built in S-FX"); plan 3.4 (D1 source in-repo, D2 custody for raw extracts); plan 6.3 (archive and
custody status).

## Lane split

One lane (the step's planned shape is 2 waves of 1 and 5; the bootstrap regime runs this step as
a single lane, and the split below is its work packages in order, not parallel lanes):

| WP | Work | Files |
|---|---|---|
| 1 | Projection authority: one whitelist function from an archived record to a neutral row (no text) | `harnesses/kimi-code/replay/behaviour_projection.py` |
| 2 | Schema + entry point: behaviour cases load through the repo's existing replay entry point | `replay_schema.py`, `replay_driver.py` |
| 3 | Extraction script (the fixture generator; the script is the PR) | `harnesses/kimi-code/replay/extract_behaviour_corpus.py` |
| 4 | Reference detector (executable spec for the rules the fixtures pin) | `harnesses/kimi-code/replay/behaviour_reference.py` |
| 5 | Committed corpus: 26 cases, provenance rows only | `harnesses/kimi-code/replay/behaviour/*.json` |
| 6 | Recompute script (every row hash re-derived from the archive) | `harnesses/kimi-code/replay/verify_behaviour_provenance.py` |
| 7 | Tests (failing first) | `harnesses/kimi-code/replay/tests/test_behaviour_*.py` |

## Decisions taken here (defaults, reported not asked — R24)

1. **Rows carry no text.** Every row is `{t_ms, type, role, <enumerated features>, source{file,
   offset, length, sha256}}`. The raw span stays in custody
   (`C:\Dev\scratch\bvharness\custody\s-fx\`). The enumerated features are produced by one
   function (`behaviour_projection.project_record`) so a reviewer can re-derive a label from the
   raw span; `verify_behaviour_provenance.py` re-derives them and fails on drift.
2. **Whitelist, not scrub.** Following `evals/fixtures/wire/redact_wire.py`: the projection builds
   a new row from named fields only; nothing is "cleaned". Anything not named never reaches the
   repo.
3. **Relative clock.** `t_ms` is the delta from the case's first row, so a fixture carries the
   behaviour (a wait, a retry gap) without the operator's wall clock. Provenance keeps the exact
   archive span by offset and hash.
4. **Source file ids, not paths.** `source.file` is a neutral id (`session-main`,
   `session-child-a`, …); the id → archive path map lives in the custody manifest, so no
   workstation path (and no archive root) enters the public tree. Documented in
   `behaviour/README.md`.
5. **One class for every fixture**: `harness_session_behaviour`, with `event_key` naming the
   failure shape (the plan 5 convention). The event key names the lesson family, not a ticket.
6. **Run-failure shapes are synthetic seeds.** No target-project run data is used. Where a case
   pins a run-failure shape that a harness session shows only as a seed (a retry of a
   deterministic failure, a truncated read cited later), the case carries
   `seed: "synthetic"` and the row it is anchored on; the projected rows are the recorded
   harness-session rows, the expected verdict is the synthetic seed. `seed: "recorded"` when the
   archive shows the shape itself.
7. **R24.** No owner confirmation of fidelity is requested. Events this lane cannot decide are
   marked `"undecided": [...]` on the case and listed in the step report; the lead runs the
   other-family fidelity review.

## Acceptance items and the test that proves each

| Acceptance item (plan 4.3 S-FX row) | Test |
|---|---|
| ~25 replay fixtures of harness-session behaviour | `test_behaviour_corpus.test_corpus_size_and_event_keys` (>= 25, >= 8 event-key families) |
| extracted by script, the script is in the PR | `test_behaviour_extract.test_generator_is_byte_stable` (script output == committed bytes, on a synthetic archive) |
| each row with source file, byte offset and sha256 of the source span | `test_behaviour_corpus.test_every_row_carries_provenance` + `test_behaviour_schema` refusals |
| no target-project run data; run-failure cases as synthetic seeds | `test_behaviour_corpus.test_no_target_project_fields` (no run/project keys; `seed` enum) |
| secret count scan | `test_behaviour_corpus.test_no_secret_shaped_strings` (0 hits, count printed) |
| source-project strings neutralised in-repo (raw in custody) | `test_behaviour_corpus.test_no_org_or_project_strings` + `bash scripts/scope_gate.sh` on the merged tree |
| every row hash recomputed from archive | `verify_behaviour_provenance.py --archive-root …` run locally (result in the report); `test_behaviour_provenance` proves the verifier recomputes and catches a flipped byte |
| **R11** in-repo fixtures carry no tool-output or file-content field (hash and offset only) | `test_behaviour_corpus.test_no_content_or_output_field` (deny-list over every row key) |
| **R11** fidelity reviewer reads every in-repo row for secrets and project strings | this lane's own read recorded in the report; reviewer is the lead's other-family pass |
| **R11** fixtures scanned in a local clone before first push | `gitleaks dir` + scope gate outputs recorded in the report |
| **fixtures load through the repo's existing replay entry point** (step brief; S11-inc consumer) | `test_behaviour_corpus.test_every_case_loads_through_replay_driver` |
| **S11-inc consumer**: a stub detector is told from one that works | `test_behaviour_corpus.test_stub_detector_fails_every_positive` and `test_reference_detector_passes` |
| **S8 consumer**: council-cap replays on recorded reviewer outputs | `test_behaviour_corpus.test_council_cases_present` (verdict/cap/provider-limit cases present in the corpus) |

## Not in this step

* The rules themselves (R1 in S2, R3 in S6, R4/R12 in S7a) — this step pins the fixtures and a
  reference detector only, as `reference_predicate.py` does for the kill corpus.
* Fidelity confirmation by the owner (R24).
* The incremental replay runner itself (S11-inc).
