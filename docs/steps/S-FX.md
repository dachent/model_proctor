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
   raw span; `verify_behaviour_provenance.py` re-derives them and fails on drift. It proves the
   labels are **deterministic**; each positive case also carries a custody justification
   (`just-<case>.md`: the quoted sentence and why the label holds), written after reading the span.
2. **Whitelist, not scrub.** Following `evals/fixtures/wire/redact_wire.py`: the projection builds
   a new row from named fields only; nothing is "cleaned". Anything not named never reaches the
   repo.
3. **Labels are sentence-scoped candidates.** A sentence that negates the verb, a quoted line and
   a tabular line cannot become an assertion; "Done" as a tracker status is not a completion
   claim. The keyword sets propose; the human justification decides.
4. **A copy is not an action.** `api-request-blob` records repeat an earlier turn inside the next
   request; a block whose tool-use id, result id or text hash was already emitted is dropped. A
   record whose uuid is in a compaction's `preservedMessages` is a pre-compaction turn re-inserted
   at the resume point and is not projected at all.
5. **Whole arguments, not the first key.** `target` hashes a call's entire argument set, so a
   changed limit or offset is a different call.
6. **The owner's mid-turn message is a row.** A user-role text block becomes `owner_input` with
   its own provenance instead of disappearing behind the tool results — but host-injected text
   (`<system-reminder>`, `[SYSTEM NOTIFICATION - NOT USER INPUT]`, a task notification, a
   local-command echo, a continuation summary) is never owner input.
7. **The clock is recorded, not smoothed.** `t_ms` is the record's own stamp or `null` (a blob has
   none); a stamp that runs backwards sets `clock_backwards: true`. Row order is the file order.
8. **Source file ids, not paths.** `source.file` is a neutral id (`session-main`,
   `session-child-a`, …); the id → archive path map lives in the custody manifest, so no
   workstation path (and no archive root) enters the public tree. Documented in
   `behaviour/README.md`.
9. **Two source families, one row schema.** Claude transcripts and Kimi wire
   sessions are projected by two adapters (`behaviour_projection.py`,
   `kimi_wire_projection.py`) into the same neutral rows; every source file is
   checked against `SHA256SUMS` before extraction and verification.
10. **One class for every fixture**: `harness_session_behaviour`, with `event_shape` naming the
   failure shape (the plan 5 convention). The event shape names the lesson family, not a ticket.
11. **Run-failure rows are recorded; run-failure verdicts are not invented.** Every case is
    anchored on a recorded harness-session span (`seed: "recorded"`); the extractor supports
    `seed: "synthetic"` and the test builds one, but no case needed it.
12. **R24.** No owner confirmation of fidelity is requested. Events this lane cannot decide are
    marked `"undecided": [...]` in the case file (and repeated in the lane report); the lead runs
    the other-family fidelity review.

## Acceptance items and the test that proves each

| Acceptance item (plan 4.3 S-FX row) | Test |
|---|---|
| replay fixtures of harness-session behaviour | `test_behaviour_corpus.test_corpus_size_and_family_spread` (16 cases across two source families — the count the sources support with a justified decisive label; the lane reports name the classes lost) |
| extracted by script, the script is in the PR | `test_behaviour_provenance.test_generator_is_deterministic` (byte-identical twice, on a synthetic archive) + `test_case_with_a_wrong_expectation_is_refused` |
| each row with source file, byte offset and sha256 of the source span | `test_behaviour_corpus.test_every_row_carries_provenance` + `test_behaviour_schema.TestRefusals` |
| no target-project run data | `test_behaviour_corpus.test_no_target_project_run_data` (no ticket/project/repo/run-id keys; `seed` enum) |
| a positive case decides on a claim row a human justified | `test_behaviour_corpus.test_a_positive_case_decides_on_a_claim_row`; the custody `just-<case>.md` quotes the span and states why the label holds |
| secret count scan | `test_behaviour_corpus.test_no_secret_or_org_strings` (0 hits, count printed) |
| source-project strings neutralised in-repo (raw in custody) | `test_behaviour_corpus.test_no_secret_or_org_strings` + `bash scripts/scope_gate.sh` on the merged tree |
| every row hash recomputed from archive | `verify_behaviour_provenance.py --archive-root …` run locally (result in the report); `test_behaviour_provenance` proves the verifier recomputes and catches a flipped byte and a relabelled row |
| **R11** in-repo fixtures carry no tool-output or file-content field (hash and offset only) | `test_behaviour_corpus.test_no_content_or_output_field` (deny-list over every row key) |
| **R11** fidelity reviewer reads every in-repo row for secrets and project strings | this lane's own read recorded in the report; reviewer is the lead's other-family pass |
| **R11** fixtures scanned in a local clone before first push | `gitleaks dir` + scope gate outputs recorded in the report |
| **fixtures load through the repo's existing replay entry point** (step brief; S11-inc consumer) | `test_behaviour_corpus.test_every_case_loads_through_the_existing_entry_point` |
| **S11-inc consumer**: a stub detector is told from one that works | `test_behaviour_corpus.test_stub_detector_fails_every_positive_case`, `test_reference_detector_passes_every_case`, and `TestRuleSpecification` (every rule fires on its row set and stays quiet on its twin) |
| **S8 consumer**: council replays on recorded reviewer outputs | `test_behaviour_corpus.test_council_cases_carry_reviewer_output` (4 verdict-relay cases). The cap replay itself has no recorded instance here |

## Not in this step

* The rules themselves (R1 in S2, R3 in S6, R4/R12 in S7a) — this step pins the fixtures and a
  reference detector only, as `reference_predicate.py` does for the kill corpus.
* Fidelity confirmation by the owner (R24).
* The incremental replay runner itself (S11-inc).
