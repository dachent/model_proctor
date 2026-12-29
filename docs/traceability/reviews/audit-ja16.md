# audit-ja16 — MRG-1#2 at step/S3-O68, and settings.not_wanted at step/S3-O67

The parts in the registry's own numbering: this file's `CFG-2#3` is the registry's `CFG-2#4` (the not_wanted clause), and its `MRG-1#2` is the registry's `MRG-1#3` (the red/green twin).


Read in my own clone; both heads detached and clean before and after every run. One cut per question at the rule's root in the shipped module, one named node run alone, the file restored with `git checkout --`.

## Step/S3-O68, 19aa3878 — MRG-1#2, one node, three cuts

The node is `packages/arguspilot/tests/test_bar_red_green_twin.py::RedGreenTwin.test_the_red_twin_is_refused_naming_its_check_and_the_green_passes` (two dialects, one method, through `bar.decision.decide` over the real host classes and the platform double).

| cut | where | result, literally | reading |
|---|---|---|---|
| the bar's **job rule** off (`elif state != "success":` → `elif False:`) | `packages/arguspilot/bar/bar_evaluator.py` | Ran 1 in 0.102 s \| **FAILED** — `('job_not_success', 'suites') not found in [('run_not_success', 'run-red')]` | red **with the right name**: the refusal loses exactly the job reason; the run reason stays |
| the bar's **run rule** off (`if str(run.status)… not in ("success","green")` → `if False and …`) | the same function | Ran 1 in 0.037 s \| **FAILED** — `'run_not_success' not found in ['job_not_success']` | red **with the right name**: only the run reason goes; the job reason stays |
| the **Bitbucket approval read** off (`BitbucketHost.approvals_at` → `return ()`) | `packages/arguspilot/bar/hosts.py` | Ran 1 in 0.029 s \| **FAILED** — `set() is not true : set()` (the approvers set is empty) | the node does notice the missing approval — but see the probe below |

**The green twin passes for the right reason under both cuts.** In both runs the failure is at a red-head assertion, after `assertTrue(green.approved)` and `assertEqual(green.codes, [])` had passed: the green head's run is green with `suites`, `smoke` and `pinned` successes, and its approval is read at its own head. Neither cut changes the green half.

**The approval is read on both hosts; the scene does not show it is needed.** With the Bitbucket reader cut, a probe over the same scene (`judge/ja16_probe.py`, the node's own `Scene` and `decide`) printed:

    github    green approved=True codes=[] | red approved=False codes=['run_not_success', 'job_not_success'] bitbucket green approved=True codes=[] | red approved=False codes=['run_not_success', 'job_not_success']

So the Bitbucket approval is really read (its removal empties the approvers set the node asserts), but **the green twin is not refused by the cut**: the branch states `required_approvals` = one and `bar_evaluator` counts the governor's own approval as one of the votes (`len(without) + 1 >= count`), so a head with no owner approval still passes as `governor_required`. The node shows the approval is present and at the head on both hosts; it does not show the green twin needs it. To make the cut refuse the green twin, the rule must ask for two approvals (or the governor's vote must be out of the count) — the scene as written cannot demonstrate it.

## Step/S3-O67, 5fd06570 — the `settings.not_wanted` list

| question | how it was measured | answer |
|---|---|---|
| can the list switch a mandatory setting **off** anywhere? | cut `_why`'s `if name in declared:` in `core/settings_preflight.py` (the only place a declared name decides a mandatory setting); node `NotWanted.test_a_setting_the_project_states_as_not_wanted_refuses_the_dispatch` Ran 1 in 10.549 s \| **FAILED** — the dispatch list is `[{'target': 't-1', 'state': 'started', …}]` instead of empty | **No.** Declared names are consumed at two places only: `_why` (a mandatory name → refusal `not_wanted`, "a mandatory setting is not waivable") and `_optional` (a report of the observed state, never an enforcement). With the refusal cut, the mandatory setting is judged as an ordinary check and passes; the list never removes a check, and with the list present the tick refuses rather than running |
| does every shipped reader of the config accept the key? | grep of the product's settings readers, and the shipped start with the key present: `NotWanted.test_the_same_project_without_the_list_dispatches` Ran 1 in 10.582 s \| OK; `NotWanted.test_a_not_wanted_name_the_preflight_does_not_read_is_refused_by_name` Ran 1 in 4.658 s \| OK (refused for the *name*, not the key) | **Yes.** One validator (`core/project_config.py`: `SETTINGS_KEYS = ("release_refs", "not_wanted")`, names checked against `settings_preflight.known_settings()`), the contract schema `contracts/project-config.schema.json`, and the tick's reader of the validated config (`packages/arguspilot/gov/wiring.py`). `settings_preflight.governed_refs` reads `settings`/`release_refs` and ignores the extra key; `packages/arguspilot/ask.py` looks settings up by name, so the list is visible there only as the value of a question literally named `not_wanted`, which nothing asks |
| is the refusal by name on the shipped tick? | cut `not_wanted=declared` from the tick's `refuse_or_run` call (`packages/arguspilot/gov/wiring.py`); the same node Ran 1 in 9.002 s \| **FAILED** — the lane started | **Yes.** The node asserts `dispatch["settings"]["setting"] == "done_statuses"`, `reason == "not_wanted"` and the name in the refused row's detail; the one line carries the list from the config into the reading, and without it the lane starts. The bad-name refusal is the config reader's own (`GovRefused`, `schema_refused`): cutting the vocabulary check in `project_config` makes that node Ran 1 in 6.649 s \| **FAILED** — `GovRefused not raised` |

DONE
