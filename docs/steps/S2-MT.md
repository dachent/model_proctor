# S2-MT step plan: the merge train (MRG-3)

Step `S2-MT`, wave 1 of `S2` (plan 4.3 row S2; scope `docs/g0/scopes/S2.md`
"Wave 1, merge train"). Branch `step/S2-MT` cut from `integration/s1`
(`a00b6b1`). The interface lane `S2-IF` runs in parallel and owns
`docs/steps/S2.md`; this lane touches no file that lane owns. The only shared
directory is `docs/baseline/`, and this lane changes only counts.

The train is the bootstrap train for every harness step PR of sprints 1 and 2
(plan 4.3 row S2, R15), and S5 hands the same module to the governor. It is
driven here from the command line only; nothing in this step calls it from a
production path (see PARTIAL at the end).

## What the train is, in the plan's seven rules

Rule numbers are MRG-3's R15 (plan 2, row MRG-3).

| Rule | What this module does |
|---|---|
| 1 Entry | A PR is composed only when the host's run result for its **own head** is `success` and is for that exact head SHA. That run id is the entry ticket; it is read, never re-run. |
| 2 Order | Dependency order from each PR's declared `depends_on`, then ready time, then PR number. A dependency counts as met when it is placed earlier in the batch, or its head is an ancestor of the integration head (merged in this process or an earlier one) and the records do not name its change lost; one function answers that question everywhere, so a lost PR takes its dependents with it, in chains too. A dependency that is neither holds the PR; a PR removed for any other reason holds everything that depends on it, transitively — in the same run too, where the PR it removed is still in the queue and not answered from an old record (its lane may have pushed over the head that record names); a cycle holds only the PRs in it. |
| 3 Compose | The train merges the queued heads onto the current integration head in its own scratch clone, one merge commit per PR. A PR that conflicts is left out at once and spends no CI run; its dependents are left out with it. No lane rebases or re-pushes. Merge behaviour comes from the base: a PR whose own diff edits `.gitattributes` is left out and named. |
| 4 Derived | The declaration is `derived.json` at the **base** commit (read from the integration branch, never from a PR). A PR whose diff touches the declaration, a declared file or any declared output is left out. Each declared command runs as `python -I -B T/<script>` with the base tree as its code and the composed tree's declared inputs as its data, and only its declared outputs are read back; then the command runs again on the committed tree: a difference is red. A PR that changes a file the base's command runs is named in the record (`derived_tool_changed`) and left out of a batch with a derived run: it needs a run of its own. |
| 5 Test | The composed head is pushed to one batch branch, one run is started for **exactly that SHA** with the base ref pointing at that SHA, the run result is re-read from the host, and only `success` for that SHA lands. A dry run starts no run at all. |
| 6 Red | A red composition merges nothing as composed. The base is probed once when the first prefix is red (a red base ejects nobody); the train bisects over the order, ejects the first PR at which the composition turns red with its log, ejects every PR that declared a dependency on it, and re-composes and re-tests the rest. A red-then-green tree is a flake: recorded, nobody ejected, the batch stops. A clean merge that takes out another PR's change is named and that PR is left out, where the result check can see it (a path exactly one PR changed; see S8 below). |
| 7 No stale head | The merge is a compare-and-swap (`update-ref <ref> <new> <old>`), the PR heads and the run are re-read immediately before it, and after it the integration head tree must equal the tested tree or the train pages. |

Not success, ever: `pending`, `cancelled`, `unknown`, `error`, a missing run,
and a run for another SHA. An entry run in one of those states does not enter
the batch (the row says which state), a missing or unreadable entry run, head
or `derived.json` refuses the run, and a batch run in one of those states
refuses to land. None of them is read as green, red or empty.

A hand resolution (the only way a conflicted composition continues) carries
the paths it keeps whole (`"batch"` or `"pr"`) and a reason per dropped change.
The train compares the resolved merge with both parents by mode and blob; every
path where a parent's version did not survive is a dropped change, and one
without a reason stops the batch. Nothing else in the train resolves a
conflict.

**A dry run makes no remote write and starts no run, on every path** (bisect
probes included): the push, open-PR, merge and run calls go through one gate
that refuses unless the train is landing and holds the remote-write lease. A
dry run that meets a red composition reports it and does not probe.

**A landed batch is recorded.** The intent (with its `bvh:` key) is written to
`<work>/records` before the merge and completed after it; a later run finds an
unfinished record and completes it as landed or not landed against the remote,
and an error after the merge never drops the record. Records are ordered by a
number that only grows over the folder, so the newest record has the last word
on a PR and head however the batch numbers restart; a record written before
that number existed has none, and a record without `seq` sorts before every
numbered one and, among themselves, by file name (`batch-<n>-<id>.json`, which
is random in `<id>`); each record also carries its run's id. **The
records folder is the train's memory: never clean it, move it, or point a run at
another one.** With it gone, a lost change is not known, so a PR whose change was
lost can be counted as landed again (its head is on the base), and an open batch
cannot be told from a landed one; ancestry still answers what is on the base, and
a person re-reads the batch PRs by hand.

**A stale `index.lock` stops the train by name.** A killed process can leave one
in the train's own scratch clone; the next `checkout` then refuses with the full
path (`fatal: Unable to create '<clone>/.git/index.lock': File exists`) and
nothing lands. The train does not delete a lock it did not make. The reader
first makes sure no train is running in that clone, then deletes the lock file,
or deletes the whole clone: it is disposable, and the next start clones it again
from the host. A killed `MERGE_HEAD` or a half-finished merge in the same clone
is cleaned by the next run itself, since the clone is the train's own.

**Two more stated limits (S7, S10).** S7: a `patch` resolution names its paths
in the diff headers, and git may quote a non-ASCII name there while a name with
a space is split; such a resolution can stage the wrong set, so keep patches to
plain paths. S10: path normalisation (`_safe_repo_path`) covers the derived
declaration, not the paths a PR brings, which are compared exactly as git
reports them; a path that is a case twin of a base path is refused by name
rather than merged, and a name Windows cannot write is a refusal of that PR, not
a rewrite of the name.

**A 404 in the last moment before the merge.** A branch that disappears between
the last head read and the merge call ends that run with a refusal, and nothing
of the batch lands; the next run leaves the gone PR out by name and lands the
rest.

**The derived run is untrusted end to end.** Its code comes only from the base
tree exported whole, its data only from the composed tree's declared inputs, and
it runs as a disposable process: an export with no `.git` and no remote, an
allowlisted environment (no credential, no SSH agent, no inherited git config),
a timeout whose process tree is killed, and only declared outputs copied back.
The train's own git calls ignore repository hooks. **What this does not stop:**
the process still runs as the same Windows user and can read what that user can
read; the real isolation is the runner's or S7a's.

**The derived run, two folders (round 6 design).** `T` is the base tree
exported whole and is the only place code comes from; `D` holds the declared
inputs of the composed tree and nothing else, and the command runs with its cwd
in `D`. There is one command form, `["python", "<repo path>.py", args...]`, and
the train runs `[sys.executable, "-I", "-B", T/<path>, args...]`: with `-I`
neither the cwd nor the script's folder is on `sys.path`, so a script that
needs a helper inserts its own folder (in `T`) itself, and `-B` keeps the
interpreter from writing bytecode into that same tree, which `-I` leaves no
environment variable to stop. Every other form — `-m`, `-c`, `./x`, a wrapper,
another case, a file the base does not hold — makes `read_derived` refuse the
rule. The rule may declare `tools` (files or folders);
always included is the script's folder with everything below it, an input or
output that overlaps them is refused, and a PR that adds, changes, renames or
deletes anything under them is left out and named (`derived_tool_changed`): a
person lands it. Only the declared outputs are taken from `D`; `D` is hashed on
disk before and after the run, plain bytes and no git, so a change outside the
outputs is red and names the file and line-ending attributes play no part. **`T`
is exported once and hashed before and after the first round**: a command that
leaves anything in it (a cache beside its own script) is red and named by that
path, because the second round would read the command's own state instead of
the base and agree with the first round for that reason. Each round also gets
its own folder tree: nothing above the data folder is shared with the other
round (a `../../state.txt` one round writes is nowhere the next one can read)
except `T`, which is passed by absolute path. The second run (same inputs, same
outputs) stays. **A PR's own change is read against every merge base it shares
with the base**: a stacked PR that merged the base into itself has more than one,
and `git diff base...head` picks one of them, so without this the base's
regenerated file would look like the PR's own change; a path is the PR's own
only when it differs from every merge base, and the same rule covers a declared
file, a script folder and `.gitattributes`. Only base code runs, so the
repository's state around a run is not compared: there is nothing untrusted to
compare it against.

**A rule must not declare executable code as an input.** The sandbox takes its
code from the base; an input is data written over that code. A rule that lists
a script, a module or any other executable file as an input would hand a PR's
code to the run, which is the one thing this design keeps out.

**A rename whose source someone else changed (rule 7, part c).** The train
reads the pairs from `git diff -M --diff-filter=R` between the PR's fork and its
head, with the rename limit set so a large PR does not lose them, and when the
source was changed by the
base since the PR forked or by another PR of the batch, the target is a path
two hands touched: git's merge decides its bytes. The train still requires that
the target exists, that the source is gone, and that the other's edit was
carried rather than dropped; a failure is `change_lost` for the renaming PR.

**What the result check does not find (S8).** The check runs on trees, and its
part (c) stops at a path **two or more PRs of the batch changed**, or one the
base changed since the PR forked: there git's text merge decides, and a change
one of those PRs made that the merge dropped is **not found and not named**. On
such a path the only report is the older `lost_changes` list, and it names a PR
only when the path ends exactly as the base held it; any other loss on a shared
path is silent. A rename plus an edit of the same file can likewise be named
for the wrong PR, because the comparison is per path and a renamed path has
two. The batch record carries both sentences in `known_limits`, so the limits
are visible where the finding is read. Every lost change on a path exactly one
PR changed and the base did not is named by that PR (`change_lost`), and the PR
is left out.

**Run budget.** A deterministic ejection costs at most `2 + 2*ceil(log2 n)`
runs. Three cases cost one more and are stated rather than hidden: a red prefix
is run a second time before a PR is blamed (S9), the base probe runs only when
the first prefix is red, and the flake re-run happens only when every prefix was
green and the full set was red.

| R7 part (c): a rename target whose source the base or another PR changed is git's merge; the target exists, the source is gone, the other's edit is carried | `RenameTest.test_a_rename_target_the_base_edited_lands`, `test_a_rename_and_another_prs_edit_of_the_source_land_together`, `test_a_rename_with_an_unrelated_base_move_lands` |
| A lost PR takes its dependents with it, in the same run and in a later one | `DependencyTest.test_a_lost_pr_takes_its_dependent_with_it_in_the_same_run`, `test_a_lost_pr_holds_its_dependent_in_a_later_run` |
| The last word on a PR and head is the newest record; a record carries a run id and a growing number | `RecordOrderTest.test_a_newer_record_beats_an_older_one_with_a_higher_batch_number`, `test_each_record_carries_a_run_id_and_a_growing_number` |
| A record naming a commit that is nowhere names itself, holds its PRs, and does not block the base; another base's record is not asked | `MissingCommitTest.test_a_missing_composed_commit_holds_its_prs_and_the_others_land`, `SurvivorTest.test_a_record_of_another_base_is_not_asked_at_all` |
| The entry rules and the dry-run gate hold through a landing train | `LandingGuardTest.test_a_re_pushed_head_does_not_enter`, `test_a_red_entry_run_does_not_enter`, `test_an_unreadable_run_refuses_and_lands_nothing`, `test_an_unreadable_head_refuses_and_lands_nothing`, `DryRunTest.test_a_green_dry_run_writes_nothing` |
| One awkward PR never stops the train: a path over MAX_PATH, two hundred long input names, a file beside a folder of its case, a bad queue number | `AwkwardInputTest.test_a_path_over_max_path_does_not_stop_the_train`, `test_two_hundred_long_input_names_do_not_stop_the_train`, `test_a_new_file_beside_a_folder_of_its_case_is_left_out`, `CliTest.test_a_bad_number_in_the_queue_is_left_out_and_the_rest_lands` |
| Small rules: an underline is no conflict marker; the host writes through its own hooks folder; an output hidden by .gitignore is named; an id with a trailing line break is refused | `SmallRulesTest.test_an_underline_is_not_a_conflict_marker`, `test_the_hosts_own_writes_ignore_a_shared_hooks_folder`, `test_an_output_hidden_by_gitignore_is_named_and_refused`, `CatFileTest.test_an_id_with_a_trailing_line_break_is_refused` |

## Dropped and folded tests: what proves each statement now

Time work of round 10 folded or dropped the tests below; each statement is
still proved, and the ones that are about the *train* applying a rule keep a
scenario that goes through `MergeTrain.run`.

| dropped or folded test | proved now by |
|---|---|
| `TreadmillTest.test_order_dependencies_and_a_held_chain` | `TreadmillTest.test_order_dependencies_and_a_held_chain` (merges [2, 1, 3] through the train), `PureRuleTest.test_order_follows_dependencies_then_ready_time` (the rule) |
| `TreadmillTest.test_order_dependencies_and_a_held_chain` | the same train test: PR 4 held, `inputs/p4.txt` not on the base |
| `TreadmillTest.test_order_dependencies_and_a_held_chain` | the same train test: PR 5 held with PR 4, `inputs/p5.txt` not on the base |
| `TreadmillTest.test_a_cycle_holds_only_its_prs_through_the_train` | `TreadmillTest.test_a_cycle_holds_only_its_prs_through_the_train` |
| `PureRuleTest.test_an_entry_run_for_another_head_does_not_enter` | `PureRuleTest.test_an_entry_run_for_another_head_does_not_enter` (through `run`) |
| `TreadmillTest.test_treadmill_replay` | `TreadmillTest.test_treadmill_replay`: counts equals its regeneration, the regeneration commit's parent is the last merge |
| `TreadmillTest.test_treadmill_replay` | `TreadmillTest.test_treadmill_replay`: heads, entry runs, merges, run and readback, intent, record |
| `DryRunTest.test_a_green_dry_run_writes_nothing` | `test_a_dry_run_is_byte_identical_even_with_a_red_and_a_conflict`: no push, no run, no merge or open, no `run` on the batch |
| `EjectTest.test_third_pr_ejected_with_its_dependent_and_the_rest_land` | `EjectTest.test_third_pr_ejected_with_its_dependent_and_the_rest_land` |
| `EjectTest.test_a_dependent_of_a_left_out_pr_is_left_out` | same test (folded twice in round 9; one copy kept) |
| `DerivedTest.test_a_pr_touching_a_declared_path_is_left_out` | `DerivedTest.test_a_pr_touching_a_declared_path_is_left_out` (PR 2) |
| `DerivedTest.test_a_pr_touching_a_declared_path_is_left_out` | the same batch test (PR 3) |
| `DerivedTest.test_a_pr_touching_a_declared_path_is_left_out` | the same batch test (PR 4) |
| `PureRuleTest.test_an_unreadable_head_refuses` | `PureRuleTest.test_an_unreadable_head_refuses` (through `run`) |
| `PureRuleTest.test_an_unreadable_run_refuses` | `PureRuleTest.test_an_unreadable_run_refuses` (through `run`) |
| `LandingGuardTest.test_a_red_entry_run_does_not_enter` | `PureRuleTest.test_a_red_entry_run_keeps_the_pr_out_of_the_landing` (through `run`) |

## Injected interfaces, mapped to the frozen `CodeHost` (S2-IF, `58b5506`)

S2-IF froze `core/interfaces.py`; this module's host calls map onto it one for
one, with two seams named at the end.

| This module | Frozen `CodeHost` (`core/interfaces.py`) | Notes |
|---|---|---|
| `host.read_head(ref)` | `read_head(ref) -> str` | a 404 (`HostGone`) leaves that entry out by name; anything unreadable refuses (`ADAPTER_UNKNOWN`/`HostUnreadable`) |
| `host.tree_of(rev)` | `tree_of(rev) -> str` | the read-back comparison |
| `repo.read(rev, path)` | `read_blob(rev, path) -> bytes` | `derived.json` and the file comparisons |
| `host.open_pr_state(n)` | `pr_state(n) -> PrView` | `head_sha`, `base_ref`, `state` are what the train reads |
| `host.read_run(run_id)` | `read_run(run_id) -> RunView` | `RunView` is this module's `RunState` field for field (`run_id`, `sha`, `status`, `log`, `jobs`); `runs_for_commit(repo, sha)` is the other read, and `[]` is "no run", never a pass |
| `repo.push(ref, sha, message)` | `create_branch(name, rev, intent_key)` then `update_branch(name, rev, expected_sha, intent_key)` | the intent key is the `bvh:` key the train already writes; `update_branch` carries the compare-and-swap the probe re-push needs |
| `host.open_pr(head, base, title, body)` | `open_pr(head_ref, base_ref, title, body, intent_key) -> int` | the batch PR |
| `host.merge(n, expected_head=, expected_base=, message=)` | `merge(n, expected_head, expected_base, message, intent_key) -> str` | the same compare-and-swap; the host's `BASE_MOVED`/`HEAD_MOVED` are this module's `BaseMoved` |
| — | `lookup_by_key(intent_key) -> Found` | the record's intent key is written so a host that keeps it can answer LED-4; the reconciliation here reads the base head instead, and S5 may switch it |
| `runner.run(sha, base_ref=, base_sha=, label=)` | not in `CodeHost` | starting the CI job is the project's own act; the host only *reads* runs (`runs_for_commit`/`read_run`). This module keeps the start behind its own injected callable, so the governor (S5) passes the launcher it already has, and the result is still re-read from the host |

The train needs no host write outside that list: no status, no approval, no
comment. Three defaults this module fixes: the declaration path
(`derived.json`, a T3 path), the status vocabulary (`success` is the only green
value, `failure` the only red one, everything else refuses), and the
remote-write key (`bvh:merge-<base>-<batch>-<composed sha>` in the batch PR
body, `bvh:merge-pr-<n>` in each merge commit).

## New file paths

| Path | What |
|---|---|
| `core/merge_train.py` | `QueueEntry`, `Resolution`, `DerivedRule`, `RunState`, `PrState`; the host/runner calls; `read_derived` (fail closed, paths normalised once); `MergeTrain` (entry, order, compose, untrusted derived, run, bisect with the base probe and the flake check, eject, lost-change report, stale head, records); `LandingGate`, `RemoteWriteLease`, `FileLease`, `RecordStore`; `LocalGitHost`/`LocalRunHost` (a bare repository on this machine — the test path, and the CLI's only host until S5); the CLI (`--land` required to push, open or merge) |
| `core/tests/test_merge_train.py` | every acceptance item; each test on a bare remote and a stub CI command in the framework's temp dirs; the seed repositories are built once per class and copied |

Changed: `docs/baseline/baseline.json` and `docs/baseline/TEST_BASELINE.md`
(tests added; counts rise). Nothing else. `.github/workflows/*` is not touched;
`core/tests` is already in `ci.yml`'s suite list, so the new file is picked up.

## Acceptance item -> test

Plan 2 row MRG-3 (R15), the S2 cell of 4.3, the 5.1 rows that name MRG-3, and
the round-2 review items (B1-B7, S1-S11, N1-N2).

| Acceptance item | Test |
|---|---|
| Treadmill replay: four green PRs on one integration head, each changing inputs of a declared derived file, land in one batch on one composed run, no lane re-push, no own-head run repeated, derived file equals its regeneration | `TreadmillTest.test_treadmill_replay` (folded) |
| Control arm: the same four under the source project's rule leave three PRs stale after the first merge, and the run to the end is counted | `TwoBatchTest.test_control_arm_two_batches_counts_pushes_and_runs` |
| R17: forced into two batches — one green queued PR held across the first landing, one arrives while the first batch composes; per PR own-head run ids, lane pushes and landed tree asserted; two composed runs | `TwoBatchTest.test_two_batches_held_pr_and_arrival` |
| Union without CI is not merged; its red twin merges nothing as composed | `UnionTest.test_union_without_a_run_is_not_merged`, `test_union_red_twin_merges_nothing` |
| Eject: the third of four fails only in composition — ejected with the log, the rest land after one re-composed green run, at most 1+2+1 runs | `EjectTest.test_third_pr_ejected_with_its_dependent_and_the_rest_land` |
| A conflicting PR is left out with no run spent | `EjectTest.test_a_conflicting_pr_is_left_out_without_a_run` |
| A dependency of an ejected PR is ejected with it | `EjectTest.test_third_pr_ejected_with_its_dependent_and_the_rest_land` |
| R17: an assertion PR lands when the breaker is ejected; with the order reversed the assertion PR is ejected and named | `EjectTest.test_assertion_pr_lands_when_the_breaker_is_ejected`, `test_assertion_pr_ejected_names_its_test_change` |
| Derived: a PR editing a declared file, **any declared output**, or the declaration is left out | `DerivedTest.test_a_pr_touching_a_declared_path_is_left_out` (one batch, PRs 2, 3, 4) |
| Derived: a composed head whose derived file differs from its regeneration is red | `DerivedTest.test_a_stale_derived_file_is_red`, `test_a_command_that_differs_on_the_second_run_is_red` |
| Derived rule unreadable: corrupt, wrong shape or an invalid command refuses; an absent declaration is the only empty case | `DerivedTest.test_a_corrupt_derived_rule_refuses`, `test_the_absent_declaration_is_no_rule` |
| B2: the derived command reaches neither the clone, nor the remote, nor a hook | `UntrustedDerivedTest.test_a_derived_command_cannot_touch_the_clone_remote_or_hooks` |
| B2: a PR editing a script the derived command runs is legitimate and named | `UntrustedDerivedTest.test_a_pr_editing_a_script_the_derived_command_runs_is_named` (it is named in `derived_tool_changed` and left out) |
| A.2: one command form, every other form refused by `read_derived` | `DerivedDesignTest.test_only_the_python_script_command_form_is_accepted` |
| A.1/A.2: a PR's module is never imported, and the PR that changes the helper is named | `DerivedDesignTest.test_a_pr_module_is_never_imported` |
| A.4: a file the command leaves beside the outputs is red and named | `DerivedTest.test_a_file_the_command_leaves_beside_the_outputs_is_red` |
| A.4: a CRLF blob under `text=auto` is no change | `DerivedDesignTest.test_a_crlf_blob_output_is_no_change` |
| A.4: a gitlink in the base is skipped | `DerivedDesignTest.test_a_submodule_entry_in_the_base_is_skipped` |
| A.1: a T taken from the composed tree is red (the mutant) | `DerivedDesignTest.test_a_sandbox_from_the_composed_tree_is_red` |
| S8 (stated limit): a rename plus an edit may be named for the wrong PR; a path two PRs changed is git's merge and a loss there is not named | both limits are in the record's `known_limits` and in this file |
| Sandbox: the whole base tree is there and only declared inputs come from the composed tree; a PR's module is never run; a sibling import works | `UntrustedDerivedTest.test_only_the_declared_inputs_come_from_the_composed_tree` |
| The result is compared as git stores it: a CRLF output under `text=auto` is no change, a file left beside the outputs is ignored | `DerivedTest.test_an_output_is_compared_as_git_stores_it`, `test_a_file_the_command_leaves_beside_the_outputs_is_ignored` |
| The base's own inputs give the base's own outputs: eol, export-ignore, text=auto and sibling-import fixtures | `DerivedTest.test_the_base_run_is_green_on_the_bases_own_fixtures` |
| A run leaves the clone's refs, HEAD, index and hooks and the remote's refs as they were | `UntrustedDerivedTest.test_only_base_code_runs_and_the_clone_is_untouched` |
| R4: a `patch` resolution combines both sides of a conflicted file | `DropTest.test_a_patch_resolution_combines_both_sides` |
| B3: every declared output is protected, not only `rule.path` | `DerivedTest.test_a_pr_touching_a_declared_path_is_left_out` |
| B1: a dry run makes no remote write and starts no run on any path (red and conflict included) | `DryRunTest.test_a_dry_run_is_byte_identical_even_with_a_red_and_a_conflict` (the folded remote-write case) |
| B1/S5: landing needs the flag and the holder; a busy holder refuses before any push | `DryRunTest.test_landing_needs_the_flag`, `test_a_second_holder_is_refused` |
| B4: the lost-change comparison uses `-z`, modes and bytes; non-ASCII, deletes, renames, binary; an unreadable side refuses | `DropTest.test_dropped_change_with_a_non_ascii_path_is_named`, `test_dropped_mode_change_is_named`, `test_two_unreadable_sides_are_never_equal`, `test_dropped_change_is_named_and_stops_the_batch`, `test_a_declared_drop_lands_and_is_recorded` |
| B5: removing a PR removes its dependents at every stage; an unknown dependency holds; a cycle holds only its PRs | `TreadmillTest.test_order_dependencies_and_a_held_chain`, `test_a_cycle_holds_only_its_prs_through_the_train`, `EjectTest.test_a_dependent_of_a_left_out_pr_is_left_out`, `test_third_pr_ejected_with_its_dependent_and_the_rest_land` |
| B6: the merge is a compare-and-swap; the lease works between processes | `StaleHeadTest.test_the_merge_is_a_compare_and_swap`, `LeaseTest.test_two_processes_started_at_once_hold_it_once`, `test_a_busy_file_lease_refuses_the_second_train` |
| B7: the record is written before the merge and completed after; a kill is reconciled; an error keeps it | `RecordTest.test_the_record_is_written_before_the_merge_and_completed_after`, `test_a_kill_before_the_merge_is_completed_as_not_landed`, `test_a_kill_after_the_merge_is_completed_as_landed`, `test_an_error_after_the_merge_keeps_the_record` |
| S1: a clean merge that loses another PR's change is named (reported, not refused) | `DropTest.test_a_clean_merge_that_reverts_another_prs_change_is_named` |
| S2: merge behaviour comes from the base; a PR editing `.gitattributes` is named | `DerivedTest.test_a_pr_editing_gitattributes_is_left_out_and_named` |
| S3: a red base ejects nobody; a red-then-green tree is a flake; the full set staying red still ejects | `BaseRedAndFlakeTest.test_a_red_base_ejects_nobody`, `test_a_flaky_composed_tree_stops_without_ejecting`, `test_the_last_pr_is_still_ejected_when_the_full_set_stays_red` |
| S4: a dependency merged in an earlier process counts as met | `TreadmillTest.test_a_dependency_merged_in_an_earlier_process_counts` |
| S6: `take` and `patch` work from the CLI or are refused by name | `CliTest.test_the_cli_applies_a_take_resolution`, `test_the_cli_refuses_an_unknown_resolution_key` |
| S7: run ids are unique across processes | `LeaseTest.test_two_processes_started_at_once_hold_it_once` (the files), `ReadFailTest.test_two_processes_write_distinct_run_files` |
| S8: a missing executable is a refusal with the name; a timeout kills the tree | `DerivedTest.test_a_command_that_is_not_python_is_a_refusal_with_the_name`, `test_a_command_that_times_out_is_killed` |
| S9: a PR head or a run that moves before the merge voids the batch | `StaleHeadTest.test_a_pr_that_moves_before_the_merge_voids_the_batch`, `test_a_run_that_is_no_longer_green_voids_the_batch` |
| S10: derived paths are normalised once and refuse devices, `.git`, dots and trailing spaces; a non-ASCII path works | `DerivedTest.test_derived_paths_are_normalised_or_refused`, `test_a_non_ascii_derived_path_works` |
| S11: the surviving mutants are killed (host SHA ignored, host/runner status ignored, dependents kept, second regeneration check, outside-outputs check) | `ReadFailTest.test_a_host_run_for_another_sha_refuses`, `test_a_host_disagreeing_on_the_status_refuses`, `EjectTest.test_third_pr_ejected_with_its_dependent_and_the_rest_land`, `DerivedTest.test_a_command_that_differs_on_the_second_run_is_red`, `test_a_command_that_writes_outside_its_outputs_is_red` |
| Stale head: a moved base voids the batch and it is composed again; a host that cannot refuse is caught by the read-back | `StaleHeadTest.test_moved_head_is_void_and_recomposed`, `test_readback_pages_when_the_host_cannot_refuse` |
| R23 5.1: a change lost from either parent in a hand-resolved conflict is named; an unlisted one stops the batch | `DropTest.test_dropped_change_is_named_and_stops_the_batch` (both sides) |
| R24 5.1: a base-ref test green in its PR fails in the run whose base is the frozen head | `DropTest.test_base_ref_test_green_in_its_pr_fails_on_the_frozen_base` |
| A train that cannot read a head or a run refuses; no other run state is green; the run is for the exact SHA | `PureRuleTest.test_an_unreadable_head_refuses`, `test_an_unreadable_run_refuses` (through the train), `ReadFailTest.test_no_other_run_state_is_green`, `test_a_run_for_another_sha_is_refused` |
| The batch record names every PR, its head SHA, the composed tree and the run that tested it | `TreadmillTest.test_treadmill_replay` (folded) |
| Order follows dependencies then ready time, an unmet or chained dependency is not composed | `TreadmillTest.test_order_dependencies_and_a_held_chain` (through the train), `PureRuleTest.test_order_follows_dependencies_then_ready_time` |
| Composition is the train's, not the lane's: a lane re-push invalidates its entry run | `PureRuleTest.test_an_entry_run_for_another_head_does_not_enter` (through the train) |
| The store that exists but cannot be read refuses | `OrderingFailClosedTest.test_a_corrupt_record_refuses` |
| Dry run by default; a local landing with `--land` | `CliTest.test_the_cli_dry_run_is_the_default`, `test_the_cli_lands_on_a_local_remote` |
| N1: a dependency cycle holds only the PRs in it | `TreadmillTest.test_a_cycle_holds_only_its_prs_through_the_train` |
| R7 result check (a): a composed commit holding a path no PR changed refuses, and the path never reaches the base | `ResultCheckTest.test_a_change_no_pr_made_refuses_the_batch` |
| R7 result check (b): a lost change (content, mode or deletion) names the PR `change_lost` and leaves it out; an honest chain through a landed PR lands | `ResultCheckTest.test_a_composed_tree_equal_to_the_base_names_its_change`, `test_a_lost_mode_change_is_named`, `test_a_lost_deletion_is_named`, `test_a_landed_pr_whose_file_another_pr_changes_still_depends` |
| R7 result check (c), stated limit: a path two PRs changed is git's merge and a loss there is not named | the S8 paragraph here and `KNOWN_LIMITS["shared_path"]` |
| B5: an ancestor head counts as landed unless a record names this PR `change_lost` for the same head and no later record says it landed; a PR of three commits counts | `DropTest.test_a_clean_merge_that_reverts_another_prs_change_is_named`, `ResultCheckTest.test_a_pr_of_three_commits_counts_as_landed` |
| B1: a new process cleans its own clone (junk, `MERGE_HEAD`, conflicted index); a stale `index.lock` refuses by name and the reader clears it | `ResultCheckTest.test_a_killed_merge_is_cleaned_and_the_pr_lands`; the lock is the generic checkout refusal, stated in this file |
| B1: "HEAD is already the base" says nothing after a failed merge; the checkout and the clean happen on every reset, so the PRs behind a conflict land, in this run and the next | `ResultCheckTest.test_a_conflicting_pr_does_not_hold_the_prs_behind_it`, `test_a_hand_resolution_after_a_conflicted_pr_still_lands_the_rest`, `test_a_killed_merge_is_cleaned_and_the_pr_lands` |
| B2: the shared code tree `T` is hashed before and after the first round; a command that keeps state beside its own script is red and named | `DerivedDesignTest.test_a_command_that_keeps_state_in_its_own_folder_is_red` |
| N1: the records answer a dependency only when it left the queue or its branch is gone; a PR still in the queue and not ready holds its dependent | `DependencyTest.test_a_dependency_in_the_queue_and_not_ready_holds_its_dependent`, `test_a_dependency_whose_branch_is_gone_is_answered_from_its_record` |
| N2: a base holding `Dir/` and `dir/` keeps both spellings, whatever order a set hands them over | `AwkwardInputTest.test_a_base_that_holds_two_spellings_keeps_both` |
| N3: a PR whose branch shares no history with the base is left out by name and the train goes on | `AwkwardInputTest.test_a_pr_without_common_history_is_left_out_and_the_rest_lands` |
| B4: a PR that turns a declared input into a link (status T) or rewrites one is left out by name, not only one that adds (`A`) | `SurvivorTest.test_a_declared_input_turned_into_a_link_is_left_out`, `ResultCheckTest.test_a_pr_that_adds_a_link_under_an_input_is_left_out` |
| The clone's `cat-file` speaks object ids only, has a deadline, checks each answer and closes with the run | `CatFileTest.test_a_path_never_enters_the_protocol`, `test_an_absent_path_with_a_space_is_none`, `test_a_dead_process_is_started_again`, `test_a_hanging_cat_file_is_killed_and_named`, `test_a_moved_head_is_resolved_again`, `test_the_clone_can_be_deleted_after_a_run` |

## Method

Tests first: each row is written and run red against the previous head before
the fix. Every test uses a bare repository and a stub CI command under
`tempfile.mkdtemp()`; `git init` happens only inside those temp dirs. The
train never contacts GitHub, never pushes to `integration/*` and never merges
in this step. The seed repositories are built once per test class and copied,
so the suite fits CI's twenty minutes without dropping a case; the before and
after timings are in the lane report. No test, gate, baseline or CI check is
weakened; baseline counts rise.

## PARTIAL, stated rather than claimed as wired

- No production path calls `MergeTrain` in this step: the GitHub implementation
  of `CodeHost` and the governor's call are S5, and the plan (3.2 R15) says the
  train is the lead's script, run by hand, in sprints 1 and 2.
- The derived-file check inside required CI (rule 4's second half) is the
  train's own second run here; a CI job that enforces it on any PR is not part
  of this step.
- The remote-write holder has a cross-process implementation here (`FileLease`);
  the shipped, quota-aware lease is STO-2's.
- The read-back page is a recorded page in the batch record and the report: the
  page channel (4.3a default 2) is S7a's.
- The untrusted export is a process boundary, not an identity boundary: the
  command runs as the same Windows user. On a runner or under S7a's governor
  that is the real isolation.
