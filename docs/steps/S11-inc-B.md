# S11-inc-B: the sprint A/B compare

`core/sprint_ab.py` decides whether a sprint may go to main. It compares three
runs — the test run on the sprint's base (A), a repeat of A, and the run on the
sprint's frozen head (B) — and answers PASS, NO OUTPUT CHANGE, FAIL,
NOT_MEASURED or INCOMPLETE. `core/ab_git.py` is its only reader of the
repository, `core/ab_table.py` is the one table that judges each item,
`core/ab_files.py` reads JSON evidence and runs the planted check,
`core/ab_store.py` writes the verdict, `core/ab_cli.py` is the command line.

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

## The seven rules

Each rule sits in one place in the code: say it there, not twice.

1. **Counts per arm (G1).** What a run must hold comes from that arm's own tree:
   the suites are the manifest's plus that arm's baseline's, and a suite the
   arm's baseline does not have is expected with 0. Every `test_*.py` under any
   tests folder of the arm that holds a test needs a result in it. An id that
   came or went still needs a declaration. Who adds, moves or drops a suite
   changes `docs/ab/manifest.json` in the same PR: a suite the head's baseline
   counts and the manifest read does not name is `manifest_incomplete` there.
2. **A tree entry is (mode, id), everywhere (G2).** A `chmod` is a change of that
   file, in the item and in the pinned check's own list.
3. **One table, one function for declarations (G3).** `R5_TABLE` is what
   `judge_item` reads, and it judges the net result A to B. Every step is checked
   against what it really changed: the facts hold, per PR merge, the test files
   and ids it changed (merge against its first parent), and a row must be true
   for its own step — an `added` id absent before the step, a `dropped` one gone
   after it, a `changed` one the step changed, and `renamed a b` only when `a` is
   gone and `b` is new (one `from` and one `to` within that step; two parallel
   PRs that drop one test leave the second's row false — merge the base and run
   `declare` again). A row that is not true for its step is
   `declared_change_missing`. Whatever a step changed and no true row of that
   step covers is undeclared, always: a later step undoing or renaming it changes
   nothing, so a test renamed and then lost stays lost, and a file moved and then
   deleted stays undeclared. Only the results (pass, fail, skip) and the outputs
   are net, A to B, through the true renames of the steps in merge order: a test
   still skipped that gets another name needs no `newly_skipped` row — its result
   is compared under the old name. Skips are seen only in the results:
   `newly_skipped` needs that its step changed that file (or the test was skipped
   before this sprint), and `added` and `newly_skipped` on one id stand side by
   side. A row is judged against every step that names its PR (a PR merged inside
   another's branch is carried by the outer merge too). `declare` builds its rows
   from `step_facts`, so it names what a changed mixin module brings or takes,
   and it reads test ids with `ast` the way unittest collects them (`test*` and
   `testX`, `runTest` for a case that has no test method, a base imported from
   any module of the tree, source folders too; a class inside a string is not
   one; a file that is not Python has no ids). A declaration file is late if
   anything touched it after its PR's merge, whether or not it existed at the
   base, and also when no commit of the PR's own branch or of its own merge
   brought it: a file only main brought (through an intake) is never a
   declaration of a sprint's PR.
4. **Who ran what (G4).** A, its repeat and B are three different
   `(run_id, attempt)`. B is a counted workflow's run in the host list, on the
   frozen head, and its report's `sha` is that head. A's tree must be the base's
   tree (its `sha` may be the previous frozen head). Every saved attempt file
   agrees with its name and with the list — id, attempt, `head_sha`, workflow
   name, and for the newest attempt also status and conclusion. All jobs are
   read: the test step may be in any job, and a red test step in any job is red.
   The pinned summary's name is `Pinned check`, its run is that run, its
   conclusion the host's. Attempts are written `<run_id>#<attempt>` everywhere,
   for A as well.
5. **The range (G5).** The base must be an ancestor of the head, otherwise
   NOT_MEASURED `base_not_contained` (AB-1 R17 ii). A commit belongs to a PR only
   if that PR was merged inside the range; an open PR (the admission PR is one)
   attributes nothing. A squash merge keeps its commits out of the range, so its
   commit is `unattributed`.
   An **intake** of main is the one merge main cannot make itself: a PR-less
   merge on the first-parent line whose second parent is main or an ancestor of
   it. Its **M** is the merge base of its two parents — more than one, or none,
   is no intake. Every path it differs on from its first parent must be one main
   changed between M and the second parent, one the sprint left as M had it, and
   carry the second parent's blob; and every path main changed that the sprint
   left alone must be taken over, so nothing of main is left out. A path both
   sides changed is no intake unless both have the same blob. A merge that takes
   nothing over is no intake either: git makes no empty merge of an ancestor, so
   one is a commit by hand. An **octopus** (more than two parents) is no intake.
   Anything else is `unattributed_commit`, and the brief names the wrong paths,
   the first one first. An intake is no step and needs no declaration; it is
   named in the brief and in the JSON (`intakes`).
6. **Store stores what compare said (G6).** Every verdict compare can give is
   storable in full: every item (the manifest's outputs too, missing and waived),
   the runs, the declarations, the waivers with their source ids. "already" only
   if all of that is equal, otherwise a named refusal. A run row may go from
   `incomplete` to its end, never back or sideways. The planted check gives every
   output path A has a planted difference; a path added by declaration or missing
   under a waiver counts as handled and is named so; a manifest without outputs,
   or a path neither planted nor handled, is NOT_MEASURED — and compare says so
   before PASS or NO OUTPUT CHANGE.
7. **The alias is tied to A (G7).** `alias_of` is A's `<run_id>#<attempt>`, and
   the stored row it names is arm B of another sprint on the same tree and
   manifest; anything else is refused by compare (`alias_mismatch`) and store
   (`alias_run_missing`) alike.

Two habits from the same review: **waive first, then store** — a waiver is an
input of the compare, so it must be in the spec before the record is collected;
and **a squash merge is unattributed** — see rule 5.

## R5 — (what happened, what was declared) → item, and what it does

`R5_TABLE` in `core/ab_table.py` is these rows, and `judge_item` reads only them.
"Needs" means every group must be met by one of its alternatives.

| what happened | needs | item | verdict |
|---|---|---|---|
| a file or a test moved (rename) | `renamed` | `changed` | ok |
| a file or a test is gone | `dropped` or `renamed` | `changed` | ok |
| a file or a test changed | `changed` or `renamed` | `changed` | ok |
| a test went pass → skipped | `newly_skipped` for that id | `changed` | ok; `changed` never covers a skip |
| a test went skipped → pass | `changed` or `renamed` | `changed` | ok |
| a file or a test is new | `added` or `renamed` | `added` | ok |
| a new test that is skipped | `added` (or `renamed`) and `newly_skipped` for that id | `added` | ok |
| an output changed | `changed` | `changed` | ok |
| an output appeared | `added` | `added` | ok |
| an output went | `dropped` | `changed` | ok |
| an output missing in both arms | — | `missing` | NOT_MEASURED, waivable |
| a declared item is not there, or not as declared | — | — | **FAIL** `declared_change_missing` |
| an item moved and nothing declares it | — | as the file | **FAIL** `undeclared_change`, waivable |
| a test A ran and B did not | the id's last name after all true renames and moves is in B's results, or a true `dropped` row names it or its file | `changed` | **FAIL** `undeclared_change`; a rename row alone never hides a test B never ran |
| a new test that never ran in B | — | `added` | ok, and the brief names it "declared, but not run" (never a FAIL) |
| a test fails or errors in B | — | `changed` | **FAIL** `item_failed`, nothing covers it |
| an item differs between A and its repeat | — | `not_measured` | **NOT_MEASURED**, read before every declaration row |
| a declaration came after its PR's merge | — | `not_measured` | **NOT_MEASURED**, and the brief says what to waive |

`declare` writes the file-level rows git can see — added, changed, dropped, and
renamed when the content and mode are identical — plus the test ids that went
away or appeared inside a changed file. It cannot see skips and says so.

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
`skipped` or `error`, and its count per suite must equal what that arm's own
tree expects (rule 1). `outputs` is the folder holding the manifest's output
paths, hashed again on every compare.

## The manifest — `docs/ab/manifest.json`

Read at the base; a manifest the sprint itself brings is read at the head, and
the brief says so. Its suites are checked against the head's baseline: a suite
the baseline counts and the head's manifest does not name is
`manifest_incomplete`, in the sprint that causes the difference as well as in a
sprint whose base left the gap (the base's own drift is reported, never excused);
a suite the manifest names that the head's baseline no longer has is a retired
suite, not a gap. Who adds, moves or drops a suite changes
`docs/ab/manifest.json` in the same PR — the scene that adds `sail/tests` also
writes the suite into the manifest. It names `suites`, `workflows` (the counted ones),
`test_steps` (the name of each workflow's test step), `commands`, and `outputs`
(one path per replay fixture, relative to an arm's outputs folder). A base
manifest written before `test_steps` existed is completed by the head's step
names, never by a guess: a wrong name only turns every attempt into a lost one,
so no sprint gains by it. S10 writes the four output files; until it does, every
one is `missing` in both arms and the verdict is NOT_MEASURED.

## Collecting one sprint's input files, step by step (sprint 1)

The run reports are written by a lane of their own, `scripts/run_report.py`
(step S-REP): it runs the suites, writes the ids unittest reports, the tree and
the manifest hash, and the outputs folder. Until S-REP exists, a person writes
them by hand as below.

Sprint 1 has no predecessor tree, so its compare is the candidate's own code
(AB-1 R17 iii, "Detect"). Do this once, by hand, in a folder outside the
repository:

1. **Pin the two commits.** `base` is `integration/s1`'s head at the moment the
   sprint started; `head` is the sprint's frozen head. It must be an ancestor of
   the head (rule 5), and `git rev-parse <base>^{tree} <head>^{tree}` gives the
   trees.
2. **Save the host's runs.** `GET /repos/{owner}/{repo}/actions/runs?head_sha=<head>`
   and write the answer, as sent, to `runs.json`. For every run of a counted
   workflow, for each attempt `n` from 1 to its `run_attempt`, save
   `GET /actions/runs/{id}/attempts/{n}` as `attempts/<id>-<n>.json` and
   `GET /actions/runs/{id}/attempts/{n}/jobs` as `attempts/<id>-<n>-jobs.json`.
   The host lists only the last attempt, so the earlier ones exist only because
   you saved them.
3. **Save the pull requests.** `GET /repos/{owner}/{repo}/pulls?state=all`, as
   sent, to `pulls.json`. Every PR carried in one merge has the same
   `merge_commit_sha`; an open PR has none and attributes nothing.
4. **Save the pinned check's summary.** Open the "Pinned check" run on the head,
   copy the two lists its step summary holds (the steps "List base tests this PR
   changes or deletes" and "Changes to this check itself") verbatim, and write
   `{"run_id", "run_attempt", "head_sha", "conclusion", "summary"}` to
   `pinned.json`.
5. **Run the three arms.** On the base tree, run every suite twice (A and its
   repeat — two different runs; their ids may be the workflow's own or two
   attempts of one run) and on the head tree once. Each run writes one report
   file in the format above; **B's `run_id` and `attempt` are the host's own**
   run on the frozen head (the id in `actions/runs`), never a local number, and
   its `sha` is the frozen head. A and its repeat may be local runs or two
   attempts of one run. B is never the pinned check's run: that one runs only
   main's suites.
6. **Write the spec, with the owner's waivers already in it** (waive first, then
   store), and run `collect`:

```json
{"sprint": "s1",
 "repo": {"path": "<clone>", "base_ref": "<base sha>", "head_ref": "<head sha>"},
 "admission": {"main_ref": "<main's head at that moment>",
               "main_source": "branches-main.json"},
 "shared_state": {"ok": true},
 "host": {"runs": "runs.json", "attempts": "attempts", "pull_requests": "pulls.json",
          "pinned_summary": "pinned.json"},
 "runs": {"reference": {"report": "report-reference.json"},
          "repeat": {"report": "report-repeat.json"},
          "candidate": {"report": "report-candidate.json"}},
 "waivers": []}
```

`admission.main_ref` is the question "is A still main's tree?"; its tree must be
the base tree (`stale_a`). `shared_state.ok` is the restore check
(`restore_failed`). `waivers` is a list of `{"item", "source_id"}`; a source id
is one of the owner's comment forms (`github:comment:<n>`,
`github:review_comment:<n>`, `github:review:<n>`, `bitbucket:comment:<n>`,
`jira:comment:<n>`). From sprint 2 on, `runs.reference.alias_of` names the
stored B run of the previous sprint (`"<run id>#<attempt>"`), and `store` writes
the alias row `<sprint>:A=<run id>#<attempt>` with arm A.

### The details a reader asks about

- **The id form.** A result is keyed `path::Class.test`, the class being the one
  unittest collects it on: an inherited test is listed under every case that runs
  it (`core/tests/test_hull.py::Hull.test_dry`), never under the mixin it is
  written in. The last binding of a name in a class body decides what unittest
  collects: `test_light = None` (or another constant) takes the name away, for
  the class and its subclasses, and a later `def` brings it back; an alias, a
  call or a wrapped test stays a test. The reader is `core/ab_ids.py`, and it is
  the same collection `scripts/count_tests.py` does.
- **A skip no test file causes.** A test can go pass → skipped because a source
  file outside the tests changed (a platform dependency, a feature flag). Its
  step changed no test file, so no `newly_skipped` row can be true for it: the
  owner lifts the item with a waiver, and the waiver names that id in the
  verdict (`waivers --from`).
- **Who writes `repo.base_ref`, and how.** The sprint's starting point is the
  merge base of main as it stood when the sprint started and the frozen head:
  `git merge-base origin/main <frozen head>` — put that sha (or its ref) in
  `repo.base_ref`. The tool does not chase main itself: it reads A's tree from
  the base it is given and refuses a base the head does not contain
  (`base_not_contained`), so a main that moved after the sprint started cannot
  silently change the comparison. Example:
  `git merge-base origin/main 990c576   # a30aa82…, the base of sprint 1`.
- **What `manifest_sha256` hashes.** The bytes of `docs/ab/manifest.json` as the
  blob has them (the sha256 of that file at the revision the manifest is read
  at), not its parsed form.
- **The pull request list.** `GET /pulls?state=all` is paged: follow `Link: rel
  ="next"` until it stops and save the concatenation, newest first, as sent.
  A PR is merged here only if its `merge_commit_sha` lies in `base..head`.
- **Who says what main is.** `admission.main_ref` is the sha the admission
  admits; `admission.main_source` is the host's own saved answer
  (`GET /repos/{owner}/{repo}/branches/main` or `GET /git/ref/heads/main`, as
  sent). The answer's sha must equal `main_ref`, otherwise the verdict is
  NOT_MEASURED `stale_a` and names both numbers; a named source that cannot be
  read is `spec_invalid`. Without one the brief and the JSON say
  `main_source: none`, and nothing ties A to main: the admission step (S11f)
  enforces the store's refusal of a PASS without it, and that refusal is not
  enforced here while three tests store a PASS without one —
  `test_ab_acceptance.Store.test_a_good_verdict_is_stored_with_the_items_of_both_arms`,
  `test_ab_acceptance2.G6Store.test_g6_every_verdict_of_this_class_is_stored_as_compare_said_it`,
  `test_ab_steps.Store.test_a_waived_undeclared_pass_is_stored`.
-  **The host's run list.** `ghx` prints a table, not JSON: fetch with
  `ghx <path>` (or `-Paged`) and keep the JSON body; a table is not an input.
- **The store.** It is one SQLite file made by the repository's own code:
  `python -c "import sys; sys.path.insert(0, 'core'); import ledger;
  ledger.Ledger.create('<path>').close()"`. `store` refuses a path that is not
  there (`store_missing`) and never creates one.
- **When a step's author runs `declare`.** Inside the step branch, before the
  merge is opened: `declare --repo . --base <the integration head the branch was
  cut from> --head <the branch head> --pr <n> --write`. The base is the PR's
  base, not the sprint's starting point; a row written after the merge is late.
- **Two PRs that move the same file, one nested in the other.** `declare` reads
  one diff against one base; when a PR merged inside another's branch moves a
  file the outer PR's base does not have, its own `declare` writes a file move
  the outer merge then repeats. Write the outer row by hand as a true
  `dropped` and `added` pair for the ids that moved, and read the brief: the
  step that moved it is the one the row must be true for.
- **After a FAIL or a NOT_MEASURED.** Read the brief's `## The line that would
  declare each of these`; fix the code or add the row in the same PR (a late row
  cannot repair it). For a NOT_MEASURED the owner may waive the named items:
  `sprint_ab.py waivers --from <the compare JSON> --out waivers.json`, fill each
  `source_id`, put the list into the spec and collect again (waive first, then
  store).
- **Sprint 1.** It has no declarations at all: its undeclared items are the
  owner's to waive as one generated list, which is what `waivers --from` writes.

## The order of the checks

Unusable input first: the record's own collect (`record_disagrees`), the range
(`base_not_contained`), the admission tree (`stale_a`), the restore check
(`restore_failed`), the manifest (`manifest_incomplete`), the reports' counts
(`results_short`). Then A and its repeat (`reference_not_complete`,
`repeat_is_reference`), the three runs (`runs_not_distinct`), the candidate
(`run_elsewhere`, `candidate_not_complete`, `alias_mismatch`), the branch
(`unattributed_commit`). Then what the host says: `workflow_not_run`,
`b_failed` / `same_tree_flip`, `run_not_finished`, `attempts_exhausted`,
`runner_lost`, `candidate_not_listed`, `candidate_is_pinned`,
`candidate_not_first`. Then the pinned
summary (`pinned_summary_foreign`, `pinned_disagreement`, `pinned_failed`). Then
the items: a red test in B (`item_failed`), the declarations
(`declared_change_missing`, `undeclared_change`), the waivers
(`invalid_waiver`), the noise and late rows (`noise_floor`, `not_measured`), and
the planted check (`no_outputs`, `planted_not_tried`). A sprint that moves
nothing the compare looks at is NO OUTPUT CHANGE; one whose changes are all
declared and measured is PASS.

## Codes and reasons

Refusal codes, each answered with exit 2 and `{"refused": code}`:

- `core/sprint_ab.py`: `attempt_data_missing`, `attempt_disagrees`,
  `host_incomplete`, `host_invalid`, `pinned_summary_invalid`,
  `pinned_summary_missing`, `run_elsewhere`, `run_incomplete`, `run_invalid`,
  `run_manifest_differs`, `spec_invalid`, `waiver_invalid`.
- `core/ab_git.py`: `baseline_invalid`, `baseline_missing`,
  `declaration_invalid`, `derived_invalid`, `empty_range`, `git_failed`,
  `manifest_invalid`, `manifest_missing`, `pinned_summary_invalid`,
  `spec_invalid`.
- `core/ab_store.py`: `alias_run_missing`, `lock_held`, `run_differs`,
  `schema_refused`, `sprint_missing`, `verdict_differs`, `invalid_waiver` (the
  waiver check the compare makes at its item table, made here before the compare
  runs, so a verdict that stops earlier cannot carry a waiver nobody owns into the
  store). The ledger's own refusals pass through with their own codes.
- `core/ab_cli.py`: `record_invalid`, `store_missing`, `waiver_invalid`.

Verdict reasons, in the result and the brief: `alias_mismatch`,
`attempts_exhausted`, `b_failed`, `base_not_contained`, `candidate_is_pinned`,
`candidate_not_complete`,
`candidate_not_first`, `candidate_not_listed`, `declared_change_missing`,
`declared_changes_present`, `invalid_waiver`, `item_failed`,
`manifest_incomplete`, `no_output_change_or_none_declared`, `no_outputs`,
`noise_floor`, `not_measured`, `pinned_failed`, `pinned_disagreement`,
`pinned_summary_foreign`, `planted_not_tried`, `record_disagrees`,
`reference_not_complete`, `reference_not_green`, `repeat_is_reference`,
`restore_failed`, `results_short`, `runner_lost`, `run_elsewhere`,
`run_not_finished`,
`runs_not_distinct`, `same_tree_flip`, `stale_a`, `unattributed_commit`,
`undeclared_change`, `workflow_not_run`.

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
- `declare` cannot see skips, and a move is recognised only when the content and
  the mode are identical; a moved-and-edited test file is a drop plus an add.
- A typechange (git's `T`, a file that became a link) is compared as a change of
  that file, the same as `M`; the pinned check's own list is read in those words
  too. No test makes one: on Windows a symlink needs a privilege the runner does
  not have, so this path is reasoned, not exercised.
- B's run id is the host's; an A or repeat run that was local leaves a row with
  its own id, and a store of the same sprint twice finds it equal. A run row that
  is `incomplete` may reach `complete` through the ledger's `advance_ab_run`
  (incomplete → running → complete); it never goes back or sideways.
- This verdict gates admission, and its refusal codes are rows of
  `docs/controls/pending.json`: no seed, because it reads a repository and the
  host's runs; its codes are shown by tests (`core/tests/test_ab_refusals.py`,
  one per code). The trusted part is the pinned check on main and the owner's
  own look.
- **Three names in play (known, pinned).** A rename `a`→`t`, then `b`→`a`, then
  `t` skipped in silence reads as PASS: three unusual things in one run, put in
  a test as today's answer and not repaired now (S11-inc-E).
- **Main moving a test is no intake.** A main change that adds, drops or edits a
  test also changes `docs/baseline/baseline.json` on main's side, while the
  sprint's own baseline has already moved: both sides changed it, so the merge is
  no intake. The way is a PR that merges main and declares its own diff with
  `declare`.
- The real sprint's first trial with an intake read NOT_MEASURED `results_short`
  because the intake was too wide and took main's old test files; with the rule
  above the same head reads PASS when every step is declared, and FAIL
  `undeclared_change` with N = 3171 when nothing is (the review's real-sprint
  trial, `i1.py`).
