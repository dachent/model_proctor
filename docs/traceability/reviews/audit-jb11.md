# J-b r20 — section C of `judge/parts-e.md`: the nodes that name `ci.yml`

Tree: own clone `(a path line is redacted for this public copy)`, detached at `origin/step/S3-train11` = `27fbf8c7`. Read only apart from the cuts below, each restored in a `finally`; `git status --porcelain` empty before and after. Runs: `review/m83.sh` (`WT=<clone>`), one test process at a time, single nodes, both `PYTHON*` unset. Replay script: `judge/jb11_cuts.py`; raw `83-*.txt` under `(a path line is redacted for this public copy)`.

## One correction before the rows: parts-e's `#n` is the registry's index n-1

`parts-e.md` calls these `id#index` parts, but at `27fbf8c7` every index in its section C is one ahead of `docs/traceability/at-registry.json`. Checked against the registry text, not assumed: table `CTL-7#3` names the `KeyedDefault` node, which the registry maps to part **#2** ("a shipped default contradicting a keyed register rule", the language clause is #3); table `MRG-2#1`/#2/#3 map to registry
#0/#1/#2; `COU-1#1`→#0, `CTL-3#1`→#0, `CTL-4#1`→#0, `MRG-3#3`→#2, `MRG-3#4`→#3, `MRG-5#3`→#2, `AUT-1#4`→#3, `AUT-1#5`→#4, `AUT-4#2`→#1, `CFG-2#2`→#1, `MRG-1#1`→#0. In every case the table's named tests are exactly the registry part's tests, so the pairing is unambiguous; I judged the part the named tests belong to and keep parts-e's labels in the first column.

## Sort: 3 parts whose clause really reads `ci.yml`, 12 that only carry the name

The clause really reads a `ci.yml` when the rule under test is *the workflow file's content being read* (its jobs, its defaults) — those get the cut. A part whose only contact is a path string, a fake workflow the test builds itself, or a file name makes the sentence class.

### FULL (3)

| part | registry part (index n-1) | the node |
|---|---|---|
| part CTL-7#3 | part CTL-7#2 "R11: a shipped default contradicting a keyed register rule -> CI red" | `test_rule_register.py::KeyedDefault.test_a_default_that_contradicts_the_key_is_refused` |
| part MRG-2#1 | part MRG-2#0 "R9 (was ordering only): manifest derived from `ci.yml`" | `test_bar_b.py::MissingJob.test_a_required_job_with_no_step_turns_the_check_red` |
| part MRG-2#2 | part MRG-2#1 "a CI job missing from the manifest turns the manifest check red" | same node |

### SENTENCE (12)

One line each: where `ci.yml` appears in the node, and why it is not the clause.

- **part AUT-1#4** (registry #3, "met predicates release in one tick"): no `ci.yml` anywhere in `test_gov_at_receipts.py`, `test_gov_holds.py` or `test_resume.py`; the clause is a hold releasing on receipt predicates.
- **part AUT-1#5** (registry #4, "non-gated lead-owned work dispatched during a hold"): same three files, no `ci.yml`; the clause is dispatch under a hold.
- **part AUT-4#2** (registry #1, "an item outside the ruled scope is not dispatched"): `test_bar_b.py::Scope` has no `ci.yml`; the clause is the ruled scope's path list.
- **part CFG-2#2** (registry #1, "the governor's verdict is shown necessary … no count assumed"): `test_bar_b.py::Override` and `test_bar_evaluator.py::Rule` name no workflow; the clause is the repo's approval rule read back.
- **part COU-1#1** (registry #0, "under-declared plan re-tiered T3 at merge"): no `ci.yml` in `test_tier.py` or `test_bar_evaluator.py::Tier`; the clause is the tier of a plan.
- **part CTL-3#1** (registry #0, "T3-path diff without ruling: no approval"): the only mention is `test_bar_evaluator.py:285`, a **path literal** in `diff_paths=(".github/workflows/ci.yml",)` handed to the evaluator; no body is read.
- **part CTL-4#1** (registry #0, "unset hooksPath refused"): the clause reads git config and hooks, not a workflow. Caveat: one of its seven nodes, `scripts/tests/test_ci_hooks_check.py::Repeat.test_the_ci_workflow_runs_it`, really reads this repo's `.github/workflows/ci.yml` (line 45) and asserts it names `scripts/ci_hooks_check.py` — that is CTL-4's CI-wiring sub-clause, a different part; the hooksPath clause is unaffected by O56.
- **part MRG-1#1** (registry #0, "refusal-test suite incl. pipeline edit, `[skip ci]`, forged status"): `test_bar_b.py:173-174` passes `".github/workflows/ci.yml"` as the **changed path** to the fake host (`ruling(...)`, `host_for(...)`); the pipeline-edit clause asserts the path is refused, never the file's content.
- **part MRG-2#3** (registry #2, "cheapest-first order kept"): `test_bar_manifest.py` builds its own manifests (`WF` at line 45 is the test's fake); the clause is the step order.
- **part MRG-3#3** (registry #2, "a push goes through while a full run holds the suite lease"): no workflow read; the clause is the lease.
- **part MRG-3#4** (registry #3, "a manifest with another Python version reports an environment failure"): the test **fabricates** its workflow text (`files = {"CI": ".github/workflows/ci.yml", …}` at line 295 is written into a temp tree); no repo file is read, and the clause is the Python comparison.
- **part MRG-5#3** (registry #2, "admission PR without a sprint A/B verdict gets no governor check"): `test_bar_b.py::Admission` and `test_ab_verdict.py::DoneAsk` name no workflow; the clause is the verdict/waiver row.

## Rows (all 15)

| # | part | verdict | the cut / the sentence | the literal line | restored |
|---|---|---|---|---|---|
| 1 | part CTL-7#3 | **HOLDS** | `core/rule_register.py:538` `expect = rule.get("required_value")` → `expect = actual` — the shipped default is never compared to the key's required value | `Ran 1 test in 0.099s` / `FAILED (failures=1)`; `AssertionError: None != 'default_contradicts_rule'` (`test_rule_register.py:255`) | yes, OK `Ran 1 test … OK` |
| 2 | part MRG-2#1 | **HOLDS** | `packages/arguspilot/bar/inventory.py:374` `stated, ids = workflow_jobs(body, path)` → `stated, ids = workflow, ()` — the manifest's job list stops coming from the workflow file | `Ran 1 test in 0.263s` / `FAILED (failures=1)`; `- inventory_empty` / `+ manifest_missing_job` (the check no longer sees the jobs, so the expected `manifest_missing_job` never comes) | yes |
| 3 | part MRG-2#2 | **HOLDS** | `inventory.py:184` `for job in self.jobs:` → `for job in ():` — no required job is uncovered, so a job dropped from the manifest is not red | `Ran 1 test in 0.229s` / `FAILED (failures=1)`; `AssertionError: 0 != 1` (`test_bar_b.py:227`) | yes |
| 4 | part AUT-1#4 | sentence | no workflow in the node; hold releases on receipts | — | n/a |
| 5 | part AUT-1#5 | sentence | no workflow in the node; dispatch under a hold | — | n/a |
| 6 | part AUT-4#2 | sentence | no workflow in the node; ruled scope | — | n/a |
| 7 | part CFG-2#2 | sentence | no workflow in the node; approval rule read back | — | n/a |
| 8 | part COU-1#1 | sentence | no workflow in the node; plan tier | — | n/a |
| 9 | part CTL-3#1 | sentence | `ci.yml` is a diff path only (`test_bar_evaluator.py:285`) | — | n/a |
| 10 | part CTL-4#1 | sentence | hooksPath clause; `ci.yml` is read only by the separate CI-wiring node (`test_ci_hooks_check.py:45`) | — | n/a |
| 11 | part MRG-1#1 | sentence | `ci.yml` is the changed path handed to the fake host (`test_bar_b.py:173-174`) | — | n/a |
| 12 | part MRG-2#3 | sentence | the test builds its own workflows; clause is step order | — | n/a |
| 13 | part MRG-3#3 | sentence | no workflow in the node; lease | — | n/a |
| 14 | part MRG-3#4 | sentence | the test fabricates its workflow text; clause is the Python comparison | — | n/a |
| 15 | part MRG-5#3 | sentence | no workflow in the node; verdict/waiver | — | n/a |

## Notes and limits

- Baselines before the cuts: `KeyedDefault…` `Ran 1 test … OK`; `MissingJob.test_a_required_job…` `Ran 1 test … OK`. Both green again after restore (`git status` empty).
- part MRG-2#1's cut is coarser than its sentence: making the derivation return no ids turns the whole inventory empty, so the node goes red through `inventory_empty`, not through `manifest_missing_job`. It proves the manifest's job list is the workflow's (remove that and the node is red); it does not reproduce a silent green push, because `inventory_empty` is itself a refusal. A narrower one-line cut (keep the ids, drop only `listed_jobs`) does not exist: the same `one_jobs` list feeds both.
- No part needed a repair; none was made. No registry change, no commit.
- Rows: **15 of 15** section-C parts judged; **3 FULL with a cut and its red line**, **12 SENTENCE with the reason**, **0 NOT PROVEN**.

DONE
