# S11-inc-B: the sprint A/B compare

`core/sprint_ab.py` decides whether a sprint may go to main. It compares three
runs — the test run on the sprint's base (A), a repeat of A, and the run on the
sprint's frozen head (B) — and answers PASS, NO OUTPUT CHANGE, FAIL,
NOT_MEASURED or INCOMPLETE. `core/ab_git.py` is its only reader of the
repository, `core/ab_store.py` writes the verdict, `core/ab_cli.py` is the
command line.

```
python core/sprint_ab.py collect <spec> --out <record>      # read the evidence
python core/sprint_ab.py compare <record> --json-out <out>  # judge it
python core/sprint_ab.py declare --repo . --base <sha> --head <sha> --pr <n>
python core/sprint_ab.py store <record> --state <db> --verdict-id <id>
```

| exit | meaning |
|---|---|
| 0 | PASS or NO OUTPUT CHANGE; `store` stored the verdict or it was already there |
| 1 | FAIL |
| 2 | refused: the last line of stderr is `{"refused": code, "detail": …}` |
| 3 | NOT_MEASURED or INCOMPLETE |

The design and the six rules are `S11-inc-B-design.md`; this page is what the
code does, the files a person has to save, and what it does not do.

## The six rules, in one line each

1. **Compare rebuilds, it does not believe.** The record holds the spec, every
   input file's path and sha256, and what was derived. `compare` calls the same
   `collect` on that spec and refuses (`record_disagrees`) at the first key that
   differs, `collected_at` apart. A record edited in an editor, a report
   exchanged after its hash was taken, a replaced git object: all refused by
   that one check.
2. **Evidence comes from the run.** Each arm has a report file; every field is
   required and none is defaulted. `collect` compares its `tree_sha` with the
   tree git has (`run_elsewhere`) and its `manifest_sha256` with the manifest at
   that revision (`run_manifest_differs`). The pinned check comes from its saved
   step summary, and our own `git diff` is compared **with** it.
3. **The host's runs are the attempts.** The manifest names the counted
   workflows; every `run_attempt` of every one of them on the frozen head is one
   attempt, and each workflow is judged on its own. success / failed / lost /
   unfinished decide; more than three lost attempts is `attempts_exhausted`.
4. **One function compares two arms.** `compare_arms(x, y)` over test ids, every
   file under a tests folder, and the manifest's output paths (relative to the
   arm's `outputs` folder). It serves A against its repeat, A against B, and the
   planted check: one real copy of A's outputs, each path changed in turn, the
   same function required to name exactly that path.
5. **One table judges each item** (below), written once here and once in the
   code as `R5_TABLE` in `core/ab_table.py`.
6. **Store is a command.** `store` runs the compare itself and writes, in one
   transaction: every attempt as a B run row, A and its repeat, the items of
   both arms, the waivers, and a `reason:<code>` item for a verdict that is not
   good. The same verdict id with the same content is "already"; other content
   is `verdict_differs`. A ledger refusal is the command's answer and nothing
   stays written.

## R5 — (what happened, what was declared) → item, and what it does

| what happened | declaration that covers it | item | verdict |
|---|---|---|---|
| a file or a test moved (rename) | `{"from", "to", "kind": "renamed"}` | `changed` on both sides | ok |
| a file or a test changed | `changed`, by file or by id | `changed` | ok |
| a file or a test is gone | `dropped` | `changed` | ok |
| a test went skipped → pass | `changed` | `changed` | ok |
| a test went pass → skipped | `newly_skipped` for that id | `changed` | ok; `changed` never covers a skip |
| a test or file is new | `added` | `added` | ok only if its tests pass in B |
| a new test that is skipped | `added` + `newly_skipped` for that id | `added` | ok |
| an output changed | `changed` | `changed` | ok |
| an output appeared | `added` | `added` | ok |
| an output went | `dropped` | `changed` | ok |
| an output missing in both arms | — | `missing` | NOT_MEASURED, waivable |
| a declared item is not there | — | — | **FAIL** `declared_change_missing` |
| an item moved and nothing declares it | — | as the file | **FAIL** `undeclared_change`, waivable |
| a test fails or errors in B | — | `changed` | **FAIL** `item_failed`, nothing covers it |
| an item differs between A and its repeat | — | `not_measured` | **NOT_MEASURED**, read before every declaration row |
| a declaration came after its PR's merge | — | `not_measured` | **NOT_MEASURED**, and the brief says what to waive |

`declare` writes the file-level rows git can see — added, changed, dropped, and
renamed when the content is identical — plus the test ids that went away or
appeared inside a changed file. It cannot see skips and says so.

## The run report, one per arm

```json
{"run_id": "51234567890", "attempt": 1, "sha": "<40 hex>",
 "tree_sha": "<40 hex>", "manifest_sha256": "<64 hex>", "status": "complete",
 "tests": {"core/tests/test_paths.py::PathResolveTest.test_out_of_root_write_is_refused": "pass"},
 "outputs": "evals/replay/out/"}
```

All eight fields are required; a file missing one is refused by name. `status`
is `complete`, `incomplete` or `failed`; a candidate that is not `complete`
gives no verdict. `tests` holds every test id the arm ran with `pass`, `fail`,
`skipped` or `error`, and its count per suite must equal the `ran` of
`docs/baseline/baseline.json` at that arm's revision. `outputs` is the folder
holding the manifest's output paths, hashed again on every compare.

## The manifest — `docs/ab/manifest.json`

Read at the base; a manifest the sprint itself brings is read at the head, and
the brief says so. It names `suites` (every suite of the baseline), `workflows`
(the counted workflows), `test_steps` (the name of each workflow's test step),
`commands`, and `outputs` (one path per replay fixture, relative to an arm's
outputs folder). A base manifest written before `test_steps` existed is
completed by the head's step names, never by a guess: a wrong name only turns
every attempt into a lost one, so no sprint gains by it. S10 writes the four
output files; until it does, every one is `missing` in both arms and the verdict
is NOT_MEASURED.

## Collecting one sprint's input files, step by step (sprint 1)

Sprint 1 has no predecessor tree, so its compare is the candidate's own code
(AB-1 R17 iii, "Detect"). Do this once, by hand, in a folder outside the
repository:

1. **Pin the two commits.** `base` is `integration/s1`'s head at the moment the
   sprint started; `head` is the sprint's frozen head (the last merge, no commit
   after it). `git rev-parse <base>^{tree} <head>^{tree}` gives the trees.
2. **Save the host's runs.** `GET /repos/{owner}/{repo}/actions/runs?head_sha=<head>`
   and write the answer, as sent, to `runs.json`. For every run of a counted
   workflow, for each attempt `n` from 1 to its `run_attempt`, save
   `GET /actions/runs/{id}/attempts/{n}` as `attempts/<id>-<n>.json` and
   `GET /actions/runs/{id}/attempts/{n}/jobs` as `attempts/<id>-<n>-jobs.json`.
   The host lists only the last attempt, so the earlier ones exist only because
   you saved them.
3. **Save the pull requests.** `GET /repos/{owner}/{repo}/pulls?state=all`, as
   sent, to `pulls.json`. Every PR carried in one merge has the same
   `merge_commit_sha`.
4. **Save the pinned check's summary.** Open the "Pinned check" run on the head,
   copy the two lists its step summary holds (the step "List base tests this PR
   changes or deletes" and "Changes to this check itself") verbatim, and write
   `{"run_id", "run_attempt", "head_sha", "conclusion", "summary"}` to
   `pinned.json`. Nothing proves this text is the real one — see Limits.
5. **Run the three arms.** On the base tree, run every suite of the manifest
   twice (A and its repeat) — two separate runs, not the same run id — and on
   the head tree once. Each run writes one report file in the format above, with
   its own run id, attempt, `sha`, `tree_sha`, manifest hash, status, results
   and outputs folder. A and its repeat must both be `complete` and must be two
   runs; a test red in A or its repeat and green in B is `reference_not_green`.
6. **Write the spec** and run `collect`:

```json
{"sprint": "s1",
 "repo": {"path": "<clone>", "base_ref": "<base sha>", "head_ref": "<head sha>"},
 "admission": {"main_ref": "<main's head at that moment>"},
 "shared_state": {"ok": true},
 "host": {"runs": "runs.json", "attempts": "attempts", "pull_requests": "pulls.json",
          "pinned_summary": "pinned.json"},
 "runs": {"reference": {"report": "report-reference.json"},
          "repeat": {"report": "report-repeat.json"},
          "candidate": {"report": "report-candidate.json"}},
 "waivers": []}
```

`admission.main_ref` is the question "is A still main's tree?"; its tree must be
the base tree (`stale_a`). `shared_state.ok` is the restore check: B is only
measured on a tree A did not leave behind (`restore_failed`). `waivers` is a
list of `{"item", "source_id"}`; a source id is one of the owner's comment
forms (`github:comment:<n>`, `github:review_comment:<n>`, `github:review:<n>`,
`bitbucket:comment:<n>`, `jira:comment:<n>`).

From sprint 2 on, `runs.reference.alias_of` names the stored B run of the
previous sprint (`"<run id>#<attempt>"`), and `store` writes the alias row
`<sprint>:A=<run id>#<attempt>` with arm A.

## The order of the checks

Unusable input first: the record's own collect (`record_disagrees`), the
admission tree (`stale_a`), the restore check (`restore_failed`), the manifest
(`manifest_incomplete`), the reports' counts (`results_short`). Then A and its
repeat (`reference_not_complete`, `repeat_is_reference`, `reference_not_green`),
the candidate (`candidate_not_complete`), and who pushed to the branch
(`unattributed_commit`). Then what the host says: `workflow_not_run`,
`b_failed` / `same_tree_flip`, `run_not_finished`, `attempts_exhausted`,
`runner_lost`, `candidate_not_first`. Then the pinned summary
(`pinned_summary_foreign`, `pinned_disagreement`, `pinned_failed`). Then the
items: a red test in B (`item_failed`), the declarations
(`declared_change_missing`, `undeclared_change`), the waivers
(`invalid_waiver`), and the noise and late rows (`noise_floor`, `not_measured`).
A sprint that moves nothing the compare looks at is NO OUTPUT CHANGE; one whose
changes are all declared and measured is PASS.

## Codes and reasons

Refusal codes, each answered with exit 2 and `{"refused": code}`:

- `core/sprint_ab.py`: `attempt_data_missing`, `host_incomplete`, `host_invalid`,
  `pinned_summary_invalid`, `pinned_summary_missing`, `run_elsewhere`,
  `run_incomplete`, `run_invalid`, `run_manifest_differs`, `spec_invalid`,
  `waiver_invalid`.
- `core/ab_git.py`: `baseline_invalid`, `baseline_missing`,
  `declaration_invalid`, `derived_invalid`, `empty_range`, `git_failed`,
  `manifest_invalid`, `manifest_missing`, `pinned_summary_invalid`,
  `spec_invalid`.
- `core/ab_store.py`: `alias_run_missing`, `lock_held`, `run_differs`,
  `schema_refused`, `sprint_missing`, `verdict_differs`. The ledger's own
  refusals pass through with their own codes.
- `core/ab_cli.py`: `store_missing`, `waiver_invalid`.

Verdict reasons, in the result and the brief: `attempts_exhausted`, `b_failed`,
`candidate_not_complete`, `candidate_not_first`, `declared_change_missing`,
`declared_changes_present`, `invalid_waiver`, `item_failed`,
`manifest_incomplete`, `no_output_change_or_none_declared`, `noise_floor`,
`not_measured`, `pinned_failed`, `pinned_disagreement`,
`pinned_summary_foreign`, `record_disagrees`, `reference_not_complete`,
`reference_not_green`, `repeat_is_reference`, `restore_failed`,
`results_short`, `runner_lost`, `run_not_finished`, `same_tree_flip`,
`stale_a`, `unattributed_commit`, `undeclared_change`, `workflow_not_run`.

`core/tests/test_ab_codes.py` compares both lists with the source in both
directions, and compares the module's verdict vocabulary with
`core/state_schema.py`, so a new code cannot be added without being documented
here and a stale one cannot linger.

## Limits

- **Whoever can write the report, host or summary files can write the verdict.**
  The tool checks that those files do not change after `collect` and that they
  agree with git; it cannot prove that what they say happened, happened. The
  trusted part is the pinned check on main and the owner's own look (AB-1 R17
  iii).
- The pinned summary cannot be fetched through GitHub's REST API; somebody saves
  the text, and nothing proves it is the real one. Its lists hold only `M` and
  `D` under `tests/*`, `*/tests/*` and `docs/baseline/*`; added files cannot be
  compared with it, and it is made against the base of the PR it ran on.
- `declare` cannot see skips, and a move is recognised only when the content is
  identical; a moved-and-edited test file is a drop plus an add.
- This verdict gates admission: once S10 wires the compare into the launch path
  it is a control. Until then its refusal codes are rows of
  `docs/controls/pending.json`, not a registered seed with a twin.
