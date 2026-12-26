# Reading of the second half (22 parts)

One section per part: the clause, the reader's own words (limits included), and the registry part it checks. Written by the lane's script from the reading.

## Reading of CTL-7#1 — "rule outside root `AGENTS.md` -> CI red"

- words: `core/tests/test_agent_files.py:95::RepoScanTest::test_repo_has_no_foreign_agent_rule_files` asserts `paths.agent_rule_files(ROOT) == []` over this repository, which is the scan the CI runs as a test suite; `core/paths.py::agent_rule_files` is the rule, and the real write refusal is `paths.resolve` (a harness write to another agent rule file). Limit: the cited node is the **clean** side — a scan that saw nothing would still satisfy it. The red for the rule is the same class's `:99::test_nested_claude_md_is_an_offender`, which plants `pkg/CLAUDE.md` and demands it be named; cite it with this one.

## Reading of CTL-7#2 — "R11: a shipped default contradicting a keyed register rule -> CI red"

- words: `core/tests/test_rule_register.py:253::KeyedDefault::test_a_default_that_contradicts_the_key_is_refused` writes a CI file whose Python is 3.11 against a register rule that requires 3.10, runs `rule_register.check` — the command CI runs — and gets `default_contradicts_rule`; `:266` is the green twin; `:257` and `:261` show that a comment (or a commented-out runner) does not satisfy the rule. The rule is the product's structural read of `ci.yml` (`core/rule_register.py:532-542`). Delete the comparison and all three red cases report green.
- part: CTL-7#3

## Reading of GOV-5#3 — "in-place seat change detected and recorded (refused only under a model-scoped profile, R20)"

- words: `packages/arguspilot/tests/test_gov_seats.py:235::Switch::test_an_in_place_switch_is_detected_and_scoped` reads a wire that names another model and asks `seats.switch` twice: the model-scoped orchestrator is `switch_refused` (refused true, scope `model_scoped`, observed model named), the shared seat is `switch_detected` (refused false, scope `shared`), and both records are written to the ledger as two `seat` events with those states. The rule is `gov/seats.py:482-527`. Limit: `switch` has **no product caller** — the tick's seat seam is `verdict_for` (`gov/seats.py:556`, installed at `gov/tick.py:312`), which judges the roster and never calls `switch`; so the clause's "detected and recorded" is a module rule in a real run, not a tick step. The node itself is the module the clause names, and deleting the model-scoped branch reddens its first two assertions.
- part: GOV-5#4

## Reading of GOV-5#4 — "unreplayed seat change recorded UNPROVEN"

- words: `packages/arguspilot/tests/test_gov_seats.py:280::Switch::test_a_change_without_replay_is_unproven` calls `seats.switch` with no replay and asserts `verdict == seats.UNPROVEN` and `replay == "none"`, then with a replay and asserts `REPLAYED` with the replay's own verdict carried. The line is `gov/seats.py:514` (`verdict = REPLAYED if replay else UNPROVEN`). Same limit as the row above: the function is called by the tests only. Delete the branch (a verdict always REPLAYED) and the first assertion is red.
- part: GOV-5#5

## Reading of LED-2#0 — "the governor is killed after each kind of remote write and before its result row: after the restart one remote object and one completed row exist, and a landed batch is attributed"

- words: two nodes. `core/tests/test_remote_writes.py:1045::Crash::test_one_remote_object_and_one_completed_row` forks a child for each of five kill points (before the intent, after `begin`, after `claim`, after the gated call, after `_returned`), kills it (`os._exit(9)`, child returncode 9), then reconciles in the parent and asserts one intent, state `CONFIRMED`, result `LANDED`, and exactly one object on the remote — a real kill, the shipped writer. `core/tests/test_sprint_ab.py:259::Survivors::test_a_merge_no_pull_request_names_is_unattributed` shows the attribution rule from its refusal side: a home-made merge no pull request names is `unattributed_commit` and `NOT_MEASURED`. Limit: the five points are the **stages** of one kind (a comment), not each kind; the kinds are `test_remote_writes.py::KillAfterTheWrite` ("each kind killed after its write", cited by `LED-4#4`), and the attribution half is shown only as the refusal of an unattributable commit.
- part: LED-2#1

## Reading of LED-2#3 — "a copied prompt id with other text is unattributed"

- words: `core/tests/test_owner_input.py:560::Attribution::test_a_copied_prompt_id_with_other_text_is_unattributed` records a governor prompt and a capture in which a steer carries the same id with other text: the row's attribution is `unattributed`, its `text_hash` is the recorded text's, `owner_count.read_log` names the id in `doubles`, and the count does not match. The rule is `core/owner_input.py`'s first-use reading (`:169-185`, the `other-text` reason), reached by the tick's close (`owner_input.capture(..., final=True)`). Delete the other-text branch and the copy is attributed to the governor — red.
- part: LED-2#4

## Reading of LED-3#1 — "agent cannot write receipts"

- words: `core/tests/test_receipt_store.py:389::Spool::test_a_request_supplying_a_result_is_refused` builds a spool request whose receipt carries `origin: spool`, writes and reads it back through the state service, then asserts the store refuses it with `RECEIPT_SPOOL_SUPPLIED` and stores nothing (0, 0). `core/tests/test_paths.py:150::PathResolveTest::test_custody_delete_and_overwrite_refused` is the other half: write, overwrite, delete and rename of a custody receipt are all refused `gov_only` for the agent role. Delete the spool-supplied check and the request's receipt is stored — red; the path rule is the second door.
- part: LED-3#2

## Reading of LED-3#2 — "receipt missing an evidence field rejected"

- words: `core/tests/test_receipt_store.py:303::Evidence::test_a_missing_field_is_refused` empties each evidence field in turn — and then whitespace-only — and demands `RECEIPT_INCOMPLETE` naming that field with nothing stored; the complete twin is stored once (`:316`). The rule is `core/receipt_store.py`'s evidence-field validation through `ifc.Receipt.EVIDENCE_FIELDS`. Delete the field loop and an incomplete receipt is stored — red.
- part: LED-3#3

## Reading of LED-4#0 — "M07 stub detected"

- words: `core/tests/test_remote_writes.py:894::Drift::test_an_unattributed_write_is_flagged` sends one honest write through the writer, then places a keyed comment on the remote by hand (the stub outside the writer), and asserts `writer.drift(...)` names the hand-made key and **not** the honest intent's. `RemoteWriter.drift` (`core/remote_writes.py:1533-1570`) is called by the state service (`core/state_commands.py:908`, `:1448`), so the rule is on a shipped path. Delete the "remote object with no intent row" comparison and nothing is flagged — red.
- part: LED-4#1

## Reading of LED-4#4 — "after the restart one remote object and one completed row exist"

- words: the same `Crash` node as row 5, and this part is exactly its assertion: after the killed child and the parent's reconcile, one intent row `CONFIRMED` with result `LANDED`, and one object on the remote (the parent's reconcile loop in that node). Delete the settle-by-lookup (a second object or an unfinished row) and either `len(intents) == 1`, `state == "CONFIRMED"` or `len(objects) == 1` fails.
- part: LED-4#5

## Reading of MRG-2#2 — "cheapest-first order kept"

- words: `packages/arguspilot/tests/test_bar_manifest.py:72::Steps::test_the_cheapest_step_runs_first_and_all_of_them_pass` runs the shipped pre-push manifest (`bar/manifest.py:112`, the function `bar/cli.py prepush` calls) over this repository's own step file, whose entries are registry (8 s), scope (2 s), freeze (3 s), and asserts the runner was asked in the order scope, freeze, registry with every step passing. The order is `one.cheap()` (`bar/manifest.py:144`); run the file's own order instead and the assertion is red.
- part: MRG-2#3

## Reading of MRG-3#1 — "R24: a test that reads the base ref through a helper, green in its PR, fails in the B run whose base is the frozen head"

- words: `core/tests/test_merge_train.py:2058::DropTest::test_base_ref_test_green_in_its_pr_fails_on_the_frozen_base`: PR 2 adds a test that reads a file through the base ref; it is green on its own entry run (the assertion names that run), and red once PR 1's file is on the composed base — the train records a red attempt, ejects PR 2, and the base afterwards carries PR 1's file and not PR 2's. That is the train module's composed-base rule (the clause names the train). Test each PR on its own base instead and the composed run is green with no eject — red.
- part: MRG-3#2

## Reading of MRG-3#2 — "S5: a push goes through while a full run holds the suite lease"

- words: `packages/arguspilot/tests/test_bar_manifest.py:94::Steps::test_a_push_during_a_full_run_goes_through_and_takes_no_lease` passes the manifest a lease whose `held()` is true and whose `acquire()` raises: the run is ok, reports `lease_held` true, and nothing was acquired. The rule is `bar/manifest.py:142` (the held reading) plus the absence of any acquire on this path. Add an acquire and the test raises at once — red.
- part: MRG-3#3

## Reading of MRG-3#3 — "a manifest with another Python version reports an environment failure and no code finding"

- words: `packages/arguspilot/tests/test_bar_manifest.py:112::Environment::test_another_python_is_an_environment_failure_and_no_code_finding` runs the manifest at the real interpreter (ok), then with the manifest's Python set to 3.99: not ok, codes exactly `["environment_failure"]`, the environment text names python, and **no step ran** (`ran == ()`). The rule is `bar/manifest.py:81-97` (`python_ok`), asked before any step (`:123`). Delete that ask and the steps run and the failure becomes a step's — red on all three assertions.
- part: MRG-3#4

## Reading of MRG-4#2 — "a project whose only fault is on a configured `release/*` branch is refused with the branch named"

- words: `core/tests/test_settings_preflight.py:288::Mandatory::test_a_configured_ref_no_read_answers_is_refused` configures two release refs, the second a branch no read answers, and asserts the refusal's rows are exactly `[(refs/heads/release/gone, unknown)]` — the fault named by its own branch, with the main and the other release reading clean. The rule is `core/settings_preflight.py`'s per-ref reading; skip an unreadable release ref (or let it pass) and the refusal either does not happen or names nothing — red.
- part: MRG-4#3

## Reading of MRG-5#3 — "B run with an undeclared dropped test = FAIL"

- words: `core/tests/test_ab_acceptance2.py:203::G1CountsPerArm::test_a_suite_dropped_in_silence_is_a_fail` builds a sprint whose scene drops a suite with no `dropped` row, runs the shipped `collect` then `compare` (`core/tests/ab_acceptance2_lib.py:371-380`) and asserts `FAIL` with reason `undeclared_change` and the lost test id and its file in `undeclared`. The rule is `core/sprint_ab.py:789-809` (B1: an id A ran and B does not must arrive at a name B ran, or a true row must name it). Delete that loop and the scene's `expected 0` hides the lost suite — red.
- part: MRG-5#4

## Reading of SES-1#0 — "every started lane has a recorded host instance and session id"

- words: `packages/arguspilot/tests/test_session_host.py:176::Bind::test_every_start_records_instance_session_and_name` binds a lane through the shipped `session_host.SessionHost` adapter over a fake host into a real `control.db`: the row carries sid, name, lane, host instance id, host session id, lease id, import stamp, read-back and state; the lane is the full name; the read-back is `>> s1/lane`; the lease id is looked up in the host's listing **before** the create (two `list` calls first); and the intent is written before the call (`creating`, `created`). The clause names this adapter; delete the row write or the pre-create look-up and the assertions fall.
- part: SES-1#1

## Reading of SES-1#1 — "a child's name is `>> ` plus its parent's name"

- words: `packages/arguspilot/tests/test_session_host.py:163::Titles::test_a_child_names_its_parent_by_id_and_title` binds a parent and a child through the same adapter and asserts the child's title is `>> >> s1/lane` and its row's `parent_sid` is the parent's session id; `:156` shows the title made in one place (`title_for`). Delete the prefix rule in `session_host.title_for` and the title assertion is red.
- part: SES-1#2

## Reading of STO-2#1 — "an expired lease with a living or unreadable child is held and with none is reclaimed"

- words: `core/tests/test_lease_store.py:410::Reclaim::test_a_living_or_unreadable_child_holds` takes a lease with a live child recorded, and `reclaim` refuses `LEASE_CHILD_ALIVE` both when asked with no processes and when asked with the live one; a child whose creation time cannot be read refuses `LEASE_CHILD_UNREADABLE`; after the child dies, the same lease is `reclaimed` and the lane holds nothing. The rule is `core/lease_store.py`'s reclaim walk (and `:427`'s N2 re-read inside the transaction is the neighbour). Delete the child check and a live tree's lease is reclaimed — red.
- part: STO-2#2

## Reading of STO-3#0 — "agent delete and overwrite in custody denied through the state service"

- words: `core/tests/test_paths.py:150::PathResolveTest::test_custody_delete_and_overwrite_refused` refuses write, overwrite, delete and rename of a custody receipt with `gov_only`, and `:139::test_state_writes_refused_for_the_agent` refuses a write to `control.db` (with `:143` for its WAL and SHM). The rule is `core/paths.py::resolve`, the one write-path source. Limit: the nodes drive `resolve` for the agent role directly; they do not send a request through the state service and read its answer, and `core/state_commands.py` resolves only its own spool paths, so the clause's phrase "through the state service" is the path rule the governor's writes use, not a route the node exercises. Delete the custody/state refusal for the agent role and both nodes are red.
- part: STO-3#1

## Reading of STO-3#2 — "governor deletion without a manifest diff refused"

- words: `packages/arguspilot/tests/test_gov_release.py:100::Compare::test_one_readable_file_among_unreadable_fails` deletes one release file and asserts the compare is not ok, with counts found 2 / read 1 / failed 1 and the file named in `missing` (the comment says it outright: a compare that left it out would report one of one and pass); `:114::test_a_changed_file_is_not_a_pass` changes a file's bytes and asserts it is named in `changed` — the hash, not the name. The rule is `gov/release.py`'s compare, the tick's release check. Delete the missing/changed reporting and the deletion reads as a pass — red.
- part: STO-3#3

## Reading of STO-6#2 — "config naming an unwired scan refused"

- words: `core/tests/test_project_config.py:590::Policy::test_an_unwired_scan_is_refused` loads a config whose `data_policy.scan` names `secret-engine/v9`, and the shipped loader refuses it `policy_refused` with "unwired" in the words; `:577` and `:583` are the neighbouring shape and unknown-key refusals. The rule is `core/project_config.py:793-797` calling `interfaces.validate_data_policy`, whose scanner check is `scanner_unwired` (`core/outbound_scan.py:35`). Delete the wired check and the config loads — red.
- part: STO-6#3

