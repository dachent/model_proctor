Registry numbering (a mapping line added when the registry read this file; no review word is changed): this file labels its rows one lower, so `LED-2#1` is the registry's `LED-2#2`.

# audit-ja4 — LED-2#1's promise, and the second half (the AB/CLO parts)

Tree: my clone, detached at `origin/step/S3-train11` = `42df98ac` (the branch as it
stands now; its code is `f379dc52`'s), clean before and after every run; the cut
applied, the named node run alone through `review/m83.sh` (both PYTHON names
unset), `git checkout --` after each, tree checked. Table: `judge/audit-ja4.py`
(`python audit-ja4.py run <part>`); the runner's own line is quoted, and a
`rc=97` (nothing ran) was re-run until the answer was real — the first five runs
of this turn came back 97 because my runner used the bundled `bash`, whose
`timeout` is missing; the same cuts through the tool's `bash` are below, each
with its own `m83` line.

## LED-2#1 — the promise, both off

The promise is "the old release comes back" after a failed migration. It is kept
by **two** things: the migration runs on a copy (`core/state_schema.py:2548-2549`)
and it runs in one transaction (`apply_migrations`, `BEGIN IMMEDIATE` …
`COMMIT`/`ROLLBACK`). The Lead's equivalent cut switches **both** off: the copy →
the original (`copy = path`), and the transaction → autocommit (`BEGIN`/`COMMIT`
→ `SELECT 1`, the `ROLLBACK` dropped). With the new write-then-fail scene (a
`CREATE TABLE half` that commits, then `CREATE TABLE events` that fails):

| cut | named node | result, literally |
|---|---|---|
| the copy only (my r19/ja3 cut) | `SchemaChange.test_a_migration_that_writes_before_it_fails_leaves_the_old_file_untouched` | OK — the rollback keeps the promise with the copy gone |
| **both off** (copy → original, and the statements autocommit) | the same node | **FAILED** rc=1 — `AssertionError: 'half' unexpectedly found in {…}` : "the half-applied table is in the old release's file" |

**LED-2#1 = HOLDS**, with the note the Lead asked for: the promise is held by the
copy **or** the rollback, and either alone suffices; only with both gone does the
old file carry the half-applied table. The scene is the one S7b-1 wrote, and it
does tell the two apart — under the double cut, not under the copy cut alone.

## The second half — the 13 AB/CLO parts

`CLO-1#1` and `CLO-3#1` are **left out** until RECEIPT r33 is joined, as told.
Each of the thirteen was `named` at n63 because S3-N8 changed the closing
controls; every one of them I had approved earlier (audit-1, r12, or
reread-J-a), so these are fresh readings at the new head with a fresh run.

| part | plan's words | shipped carrier (mine) | my cut | result, literally | verdict |
|---|---|---|---|---|---|
| part AB-1#0 | "A/B without manifest (AR1-46 shape) not reportable" | `core/ab_git.py:831-833` (`_manifest`: no manifest at either end → `manifest_missing`) — the A/B command | the refusal → `return {"suites": ["mutated"]}` | `GitHalf.test_manifest_missing_no_manifest_at_either_end` Ran 1 test in 4.748s \| **FAILED** rc=1 | **HOLDS** |
| part AB-1#1 | "Done without A/B verdict or waiver refused" | `packages/arguspilot/done_ask.py:483-488` (`_closing_verdict`: empty `verdict_id` → `VERDICT_NOT_USABLE`) | the guard → `if False: pass` | `Verdict.test_a_done_without_a_verdict_or_a_waiver_is_refused` Ran 1 test in 0.466s \| **FAILED** rc=1 | **HOLDS** |
| part AB-1#10 | "Done without verdict or waiver refused" (the `record`/`residual` side N8 changed) | `packages/arguspilot/closure_record.py:530-532` (`is_current`: no verdict **and** no waiver → not current) — what the Done gate and `closing._fresh` read | `elif not tuple(record.waiver_ids or ()):` → `elif False:` | `Verdict.test_a_done_without_a_verdict_or_a_waiver_is_refused` Ran 1 test in 0.404s \| **OK**; `test_closure_record.py::Verdict` Ran 3 tests in 0.549s \| **OK** | **HOLE** — both named nodes exercise `ClosureRecord.issue`'s verdict requirement, never `is_current`'s no-verdict/no-waiver branch. **Words left without a test:** "Done without … waiver refused" at the record's currency: the claim holds only through the `done_ask` carrier of AB-1#1; a record with no verdict and no waivers reads *current* and neither node sees it |
| part AB-1#3 | "R17: for sprint 1 the pinned-check summary and the host's run list stand beside the script's verdict" | `core/sprint_ab.py:710-715` (the saved summary is the pinned check's run **and attempt** on this head) | the whole guard → `if False:` | `Survivors.test_the_pinned_summary_must_name_the_attempt_the_host_has` Ran 1 test in 11.901s \| **FAILED** rc=1 | **HOLDS** |
| part AB-1#4 | "a compare that finds the planted difference in one path and misses a second gives NOT_MEASURED" | `core/sprint_ab.py:979-982` (`planted_not_tried` → NOT_MEASURED) | `if not result.planted_checked:` → `if False:` | `PlantedNotTried.test_one_of_two_planted_paths_missed_is_not_measured` Ran 1 test in 5.624s \| **FAILED** rc=1 | **HOLDS** — the verdict-level node S7b-1 added reds where my r12 reading of the helper-only node could not |
| part AB-1#9 | "a project whose last runs never ended well is named before the sprint" | `packages/arguspilot/ab_spec.py:355-400` (`last_runs`) | `if any(_good_ending(one) for one in recent):` → `if True:` | `LastRuns.test_last_runs_never_ended_well_is_named_before_the_sprint` Ran 1 test in 4.782s \| **FAILED** rc=1 | **HOLDS** |
| part AB-1#11 | "dirty run non-comparable" | `ab_spec.py:439-443` (`ab_not_comparable`) | `if dirty:` → `if False:` | `Comparability` Ran 4 tests in 9.426s \| **FAILED** rc=1 | **HOLDS** |
| part AB-1#12 | "disable refused" | `ab_spec.py:245-249` (`ab_policy_disabled`) | the branch → `continue` + dead `if` | `Policy.test_a_config_that_disables_ab_is_refused` Ran 1 test in 3.918s \| **FAILED** rc=1 | **HOLDS** |
| part AB-1#13 | "stand beside the script's verdict" | `core/ab_cli.py:125-126` (the brief's "takes on trust" block) | the block → `pass` | `Brief.test_the_brief_carries_the_trusted_verdict_beside_the_scripts` Ran 1 test in 0.002s \| **FAILED** rc=1 | **HOLDS** |
| part AB-1#14 | "gives NOT_MEASURED" | `core/sprint_ab.py:979-982` (`planted_not_tried`) | the verdict → `NO_OUTPUT_CHANGE` | `PlantedNotTried.test_a_comparison_blind_to_every_planted_path_is_not_measured` Ran 1 test in 5.958s \| **FAILED** rc=1 | **HOLDS** |
| part AB-1#16 | "R17: for sprint 1 the pinned-check summary and the host's run list" (the disagreement) | `sprint_ab.py:723-725` (`pinned_disagreement` → FAIL) | `if sorted(ours) != sorted(theirs):` → `if False:` | `Brief.test_the_three_witnesses_are_read_together_and_a_disagreement_fails` Ran 1 test in 14.640s \| **FAILED** rc=1 | **HOLDS** |
| part CLO-1#2 | "R11: a record made stale by an amended acceptance item is cleared and Done refused, the current-record twin closes" | `packages/arguspilot/closure_record.py:485-487` (`is_current`: the acceptance text hash) | `if wanted != given:` → `if False:` | `Amend.test_an_amended_item_clears_the_record_and_refuses_done` Ran 1 test in 0.691s \| **FAILED** rc=1 | **HOLDS** |
| part CLO-1#3 | "an acceptance text changed while the governor is down withdraws the ask at the next start" | the same line | the same | `Down.test_a_text_changed_while_the_governor_was_down_withdraws_the_ask` Ran 1 test in 0.573s \| **FAILED** rc=1 | **HOLDS** |

## Counts

Fourteen rows: **HOLDS 13** (`LED-2#1` under the double cut, `AB-1#0`, `#1`, `#3`,
`#4`, `#9`, `#11`, `#12`, `#13`, `#14`, `#16`, `CLO-1#2`, `CLO-1#3`), **HOLE 1**
(`AB-1#10`, the words named). `AUT-7#1` stays `named` until the candidate-name
half has its own node (S7b-1), as the Lead ruled; `CLO-1#1` and `CLO-3#1` await
RECEIPT r33. `PRODUCT WRONG` none found here.

Tree after the last run: clean (`git status --porcelain` empty), at `42df98ac`.

DONE
