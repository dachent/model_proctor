# Reading of the ten named parts, and the three repairs

One section per part, in the reader's own words, with the registry part the reading checks; the three repairs follow. Written by the lane's script from the reading.

## Reading of AUT-5#0 — "ask for a step the agent can do, or a signature ask on a non-authority step, refused"

- words: **AGREE.** The first half is through the tick: `test_gov_owner_asks.py::Step::test_a_step_the_agent_can_do_is_refused_and_not_written` ticks a governor whose config names `publish_plan` under `agent_tools`, and asserts `ask_agent_can_do` in `report.asks["owner"]["refused"]`, `asked == []`, and no comment on the ticket. The second half is through the shipped command: `test_ask_command_shipped.py::Questions::test_a_signature_on_a_step_that_is_not_the_owners_is_not_shown` runs `python packages/arguspilot/ask.py filter` in a subprocess against a real store and a real git repository, with a `step` question whose `step.tool` is `sign`, and gets exactly `["ask_signature_not_authority"]` with `rendered == ""`. Red without the rule: drop the filter's `ask_agent_can_do` branch (`packages/arguspilot/ask.py`, the step-ownership table) and the question is delivered — the test's `asked == []` and the "not written" assertion fail; drop the signature branch and `refused` is empty and the text renders. The limit is a comment, not a gap: the second node's fixture names no owner steps (`owner_shell` and `folder` only), so the refusal fires because *no* step is the owner's; the test's own comment says the config names them, which it does not.
- part: AUT-5#1

## Reading of AUT-8#0 — "cmd.exe-syntax command for a PowerShell owner and unsourced slug not shown; ask template uses the renderer"

- words: **AGREE.** `test_ask_command_shipped.py::Shipped` drives the shipped `ask.py filter` three ways over a real repository carrying `origin`: a fully sourced template renders with the sourced values and no braces (the renderer's own output), a typed path is `command_unsourced`, and a template the owner's shell cannot parse is `command_unparsed`. `::Questions::test_a_cmd_syntax_command_for_a_powershell_owner_is_not_shown` adds `git clone {origin} {folder} && if errorlevel 1 exit` → exit 1, `command_cmd_syntax`. No `token_runner` exists on this path, so the PowerShell parse is the one that answers. Red without the rule: remove the identifier check (`packages/arguspilot/ask.py`, the owner-command reader) and the typed slug renders; remove the shell-syntax branch and the cmd.exe template is shown.
- part: AUT-8#1

## Reading of AUT-8#1 — "a cmd.exe-syntax command for a PowerShell owner and a command with a typed, unsourced workspace slug (B 14:30 shape) are not shown"

- words: **AGREE**, same nodes' other two: `Shipped::test_a_typed_path_in_the_template_is_not_shown` (bare, quoted and option-value typed paths each `command_unsourced`, exit 1) and `Questions::test_a_cmd_syntax_command_for_a_powershell_owner_is_not_shown`. The two parts quote two plan cells that state the same rule; the registry enters both, each with its own node list, which is the plan's duplication and not a stretch of either node.
- part: AUT-8#2

## Reading of COU-4#1 — "bar cases in S5 row; import scan"

- words: **AGREE.** The claim that carries a test is the scan: `test_bar_suite.py::Council` runs the bar's own shipped verb (`bar/cli.py council` → `council_imports`, `packages/arguspilot/bar/cli.py:246-286`) over the bar package and gets `found == []`; its self-check plants `import council_verify` in a temporary root and gets exit 1, `council_read`; and a third static scan of `bar/*.py` finds no council name. `test_no_council_import.py` carries the closure from the six entry points **plus `bar/cli`** and now resolves relative imports (`package_of`, the `imports(node, module)` level handling) — the hole my first reading named. The bar's verb also catches the relative form, because it scans every dotted *symbol* name (`from . import council_verify` yields `.council_verify`). Red without the rule: delete `_council_name` and both the self-check and the planted case fail. The clause's first half ("bar cases in S5 row") is a placement of the bar's cases in another row, not a claim a test can show — said here so the reader does not look for a node for it.
- part: COU-4#2

## Reading of GOV-1#2 — "floor met each tick of the smoke run (R16)"

- words: **AGREE with a limit.** `test_gov_smoke_legs.py::Legs::test_the_floor_case_meets_the_floor_each_tick` runs the s7b2 smoke's own floor case (`smoke_s7b2.CASES["floor"]`) with real governor processes, six injected items and five ticks, and asserts cap 3, five per-tick rows, at least three lanes started and `longest_idle_run <= 2` — the plan's own acceptance line ("no idle > 2 ticks") with fewer items. Red without the rule: the cap meter's floor/recompute is what makes `cap == 3` and bounds the idle run. **The limit:** the plan's S7b row says "12 injected items"; the CI twin uses 6 (the long command keeps 12). The part's clause is cut at "floor met each tick", so the 12 is outside it, but a reader should not take the twin as the 12-item run.
- part: GOV-1#3

## Reading of LED-4#3 — "the governor is killed after each kind of remote write and before its result row"

- words: **AGREE with a limit.** `core/tests/test_remote_writes.py::KillAfterTheWrite::test_each_kind_killed_after_its_write_leaves_one_object_and_one_row` walks every kind of the writer's closed table: begin, claim, the write through the gate, then no return mark — the row is `OUTCOME_UNKNOWN`, exactly one object exists, the restart's reconcile confirms one row, one object, and sends nothing; `::test_the_trackers_status_kind_confirms_on_its_transition` carries the status kind's own method. Red without the rule: the "no mark is OUTCOME_UNKNOWN, never LANDED" and the reconcile's lookup are the writer's (`core/remote_writes.py`); removing either turns the row or the object count wrong. **The limit:** the kill is in-process, at the writer (`test_remote_writes.py:540-551` says so and argues that a separate process adds only the dead-lease rule, which has its own nodes); the *governor process* killed during a remote write is shown at CI size for one kind by `test_gov_smoke_legs.py::Legs::test_the_remote_kill_leaves_one_comment_and_the_lookup_settles_it` and for every kind only by the long smoke command. The clause says "the governor is killed"; the cited node kills the writer it runs.
- part: LED-4#4

## Reading of LED-4#5 — "and a landed batch is attributed"

- words: **AGREE with a limit.** The cited node's `pr_merge` branch (`test_remote_writes.py`, the `if kind == "pr_merge"` block) asserts that the completed row and its remote object name the PR the batch merges — the intent's target, the result's remote id, and the platform's own merged state — so the write is attributed to the batch's entry. Red without the rule: the merge kind's target/remote-id pairing is what the block reads. **The limit:** the plan's own parenthetical (`design/HARNESS_V3_PLAN.md` line 133) states the consequence — "a landed batch is not reported as merged outside the train" — and that consequence is the `MergedSide` node's (read below), not this one's. The clause fragment itself is the attribution, which this node shows.
- part: LED-4#6

## Reading of MRG-3#5 — "a green PR the agent bot merges outside the train is refused where the host restricts the merge right (V1 n), else it is missing from the batch record and paged"

- words: **AGREE with a limit.** All three nodes drive `Hook.tick` over the platform double **behind the real `GitHubHost`/`BitbucketHost`**, and the feed is now the shipped merged side (`bar/hosts.py:983`, `:1445` `merged_into(base, since)`), not `list_prs`:
- `test_a_merge_while_the_train_runs_waits_for_its_record` — while the train runs nothing is paged; when the record names the train's merge, the other merge is paged once;
- `test_a_batch_that_landed_nothing_does_not_claim_its_candidates` — `merges: []` with `prs: [number]` leaves `hook._landed` empty and the merge is paged;
- `test_a_landed_merge_is_never_paged_outside_across_batches_and_restarts` — a merge the train landed is never paged, across a second batch in another process (the state file's `landed`, `merged_from`, `merged_through`).
Red without the rule: feed `list_prs` again and every `lined(...)` assertion is empty; restore the `prs` fallback in `bar/train.py` and the batch node's `_landed == set()` fails; drop the watermark and the restart pages twice. **The limit:** the sentence's first half — "refused where the host restricts the merge right (V1 n)" — is a platform act with no record in the tree, exactly as the registry's live-only list says; the tests show the `else` branch, which is what a run can show.
- part: MRG-3#6

## Reading of MRG-4#5 — "an approval that relied on an expired grant is revoked"

- words: **AGREE.** `test_gov_bar_grant_expiry.py::Killed::test_a_kill_between_the_expiry_and_the_revoke_loses_nothing` reproduces my first reading's finding: the register's own `expire_grants` ends `G-1`, the next tick's own `expiry.ended` is empty, and the revoke still fires — the approval is gone from the host, `grant_expired` is in the entry, the next tick does not re-approve. `::test_a_kill_between_the_revoke_and_the_save_repeats_the_withdraw` rewinds the state file's `ended` flag and shows a restart repeating the withdraw with the host still empty. `::Unread::test_the_register_s_own_code_and_no_withdrawal` makes the register refuse the grants (`schema_refused`), and the head is refused under the register's own code with nothing withdrawn and the standing approval untouched. Red without the rule: revert `_ended_grants` to the tick's `expiry.ended` list and the first test's `reliance_revoked` is empty and the host approval stands.
- part: MRG-4#6

## Reading of PUB-1d#0 — "perf claim without paired timer rejected"

- words: **AGREE.** `test_run_lease.py::Perf::test_the_run_reads_its_measurement_with_perf_claim` drives the launcher's own CLI (`run_lease.py start --perf-claim … --perf-statement …`) and reads the `perf_claim` from its JSON, over a store row the runner writes. `::PerfPairing` drives the shipped reader's CLI for the pairing refusals — one attempt, equal results, a single candidate — over a real committed script whose digest is a blob, so the script check cannot answer first. Red without the pairing rules (`packages/arguspilot/perf_claim.py`): the unpaired claim stands and the test's refusal code is absent.
- part: PUB-1d#1

## Reading of my finding 1 — the removed plan's page

- words: **Complete.** `packages/arguspilot/gov/plan_pause.py:112-127` now branches on the digest: with one, the line as before; without, "The plan this run started on has been removed … Publish a plan on this ticket, and this page follows with the line that ends the pause" and no `PLAN <KEY>` text. The new node `test_gov_plan_pause.py::Removed::test_a_removed_plan_pages_no_line_and_the_published_one_does` drives the tick: the removal page is one, carries "Publish a plan" and not `PLAN <TICKET>`; once the plan is published, the tick pages the real line once and does not repeat the removal page (the condition key carries `removed` versus the digest). Nothing is left of the false instruction; the pause is still ended only by the owner's line, which is PLN-5's rule.

## Reading of my finding 2 — the reliance revoke

- words: **Complete.** `packages/arguspilot/gov/bar_hook.py:678-701` (`_ended_grants`) asks the register for each relied-on grant's state every tick — `expired`/`revoked`, consumed, or past its own `expires_at`; a grant row that is gone counts as ended. `:703-742` (`_expired_reliance`) revokes from that answer, marks a reliance row ended only when the withdraw was read back or queued (`WITHHELD`), and names an unreadable register as `reliance_unread` with no claim. `:901-914` gives the head the register's own code when the grants cannot be read, and withdraws nothing; `:916-930` keeps the ended head refused until a live grant appears. The two `Killed` nodes and `Unread` cover the kill windows and the unreadable read. One small consistency note, not a hole: `_grant_ended`'s expiry compare (`:674`) is the same textual comparison the register's own `expire_grants` uses, so the two cannot disagree.

## Reading of my finding 3 — the outside-the-train page, and the batch's candidates

- words: **Complete, with one limit.** `_outside(now, hold)` (`bar_hook.py:516-584`) reads the shipped merged side once per base through `host.merged_into`, keeps `merged_from` (the first read's own instant, never re-taken) and `merged_through` (moved only after every row was compared), holds the read while a train runs, and compares each merged PR with `self._landed` — every merge the train's record ever named, across batches and restarts. `bar/train.py`'s `_batch_numbers` reads `merges` (and `landed_numbers`), never `prs`. `MergedSide`'s six nodes show the two dialects, the hold, the first-read start, a fresh comment not ending the walk, a closed row costing no `pr_state`, the all-ejected batch, and the restart. **The limit:** the first read is a starting point, so a merge made before the governor's first watch is never news — deliberate, stated in the module and asserted by `test_the_first_read_pages_nothing_older_than_its_start`, but a reader of the rule should know that "a merge between trains" means one after the watch began.
DONE

