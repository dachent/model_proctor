# Reading of the eight named parts, with the bytecode question

One section per part, in the reader's own words, with the registry part the reading checks. Written by the lane's script from the reading.

## Reading of AB-1#4 — "a compare that finds the planted difference in one path and misses a second gives NOT_MEASURED"

- words: **AGREE with a limit.** `core/tests/test_sprint_ab.py::PlantedCheck::test_one_of_two_paths_found_and_the_second_missed_is_not_measured` hands `ab_files.plant` a comparison that walks only A's declared paths, so `replay/r2.json` is blind: `found` false, `untried == ["replay/r2.json"]` and the found path stays tried. `::test_a_second_declaration_that_hides_its_plant_is_not_measured` repeats it with the real comparison and a second declaration whose digest hides the plant, and the path is still untried. **The limit:** the node stops at the plant's answer. The clause's verdict word is the caller's (`core/sprint_ab.py:979-982`: `planted_checked` false → `_stop(result, NOT_MEASURED, "planted_not_tried", …)`), and no test asserts `planted_not_tried` — `git grep` finds it in the product only.
- part: AB-1#5

## Reading of AB-1#9 — "a project whose last runs never ended well is named before the sprint"

- words: **AGREE.** `packages/arguspilot/tests/test_ab_spec.py::LastRuns::test_last_runs_never_ended_well_is_named_before_the_sprint` drives the shipped `ab_spec.py --pre-sprint` CLI: one good report exits 0 and reports the project; a good report beside an `incomplete` one exits 1 with `ab_last_runs_bad` and `named == ["orchard"]`; `ab_spec.pre_sprint` gives the same for the incomplete and failed shapes. Red without the rule: the incomplete run is not named and the CLI exits 0.
- part: AB-1#10

## Reading of CFG-2#0 — "R21: preflight and dispatch run together (S-E2Eb)"

- words: **AGREE.** Three states of the same mandatory setting, each through the governor's tick (`packages/arguspilot/tests/test_gov_settings_gate.py::Reading`): `done_statuses` **absent** (`test_an_absent_setting_refuses_the_dispatch`), **readable with its outcome not shown** (`test_a_setting_whose_outcome_is_not_shown_is_unknown_and_refuses`), and **drifted** — the platform's done words are not the config's (`test_a_drifted_done_set_refuses_the_dispatch`). Each leaves `dispatch["started"] == []`, the settings state `refused`, the setting named in the dispatch's own refused row and in the settings reason; the twin (`Twin::test_a_readable_project_starts_the_lane`) starts `t-1` with settings `ok`. The gate is the tick's own (`dispatch` asks `wiring.settings_verdict` → the preflight), which is the "run together" the clause states. Red without the gate: the lane starts under a refused reading.
- part: CFG-2#1

## Reading of PLN-1#1 — "generated plan challenged and sent back once in S-E2Eb, on recorded council outputs (R17"

- words: **AGREE.** `packages/arguspilot/tests/test_mission_e2e.py::GeneratedPlan::test_the_sent_back_plan_is_not_dispatched_and_the_revision_is` runs the mission's `plan-publish` state through the shipped `plan_publish.publish` and the council CLI over recorded outputs, and asserts: the challenge ran (`challenge_rc` 0, verdict FAIL or NOT CONVERGED); of the two texts the ticket ever published, every non-PASS round is on the **draft** and only the draft (sent back exactly once); exactly one PASS and it is at the revision; the sent-back text does not dispatch (`challenged_dispatch` refused `plan_publish_refused`) and the dispatchable digest is the revision. A note, not a limit: this is one sentence of the S-E2Eb row, and the registry enters it under three AT ids (`PLN-1#1`, `PLN-2#1`, `PLN-4#1`) with the same node.
- part: PLN-1#2

## Reading of PLN-2#1 — "generated plan challenged and sent back once in S-E2Eb, on recorded council outputs (R17"

- words: **AGREE**, the same node and grounds as PLN-1#1 (one plan sentence, entered once per AT). Red without the rule: an unchallenged draft would dispatch and the `challenged_dispatch` assertion fails.
- part: PLN-2#2

## Reading of PLN-4#1 — "generated plan challenged and sent back once in S-E2Eb, on recorded council outputs (R17"

- words: **AGREE**, the same node and grounds; the AT's own subject (the managed assignment) is another part's, not this clause's.
- part: PLN-4#2

## Reading of STO-1#4 — "planted `.pyc` never imported by the governor"

- words: **AGREE with a limit.** `packages/arguspilot/tests/test_gov_bytecode.py::Planted` is the strongest kind of node: its bed is a real release built by the smoke, its `definition` **is** `install_release.task_definition(release)`, and `case.tick()` runs the definition's own `argv` in its own process. `test_the_interpreter_is_told_to_read_no_planted_bytecode` asserts exactly one `pycache_prefix=`, the `-X` beside it, `bytecode_off`, and no `PYTHONPYCACHEPREFIX` in the environment; `test_a_planted_pyc_is_never_imported_and_the_manifest_stands` plants a pyc on `gov/clock.py` with a forged header (magic, mtime, size) and a payload that writes a marker and raises, and asserts the marker is absent, the tick exits 0 with a report, and the release manifest is unchanged. Red without the flag: the tick dies at import with no report and the marker on disk (the test's own docstring shows the mutant run). **The limit is the whole bytecode question below:** the rule is in the task's *flags*, and the process itself refuses only a *bad* prefix, never a missing one.
- part: STO-1#5

## Reading of STO-6#3 — "in-repo fixtures carry no tool output"

- words: **AGREE.** `core/tests/test_scan_engine.py::FixtureOutputTest` walks the fixture roots with the scan engine's own `fixture_scan` (more than 20 files seen, no hits), plants one block under each of the closed headers and gets the one named while a binary file is not counted as a fixture body, and refuses a header list emptied to go green or widened to sweep in this repository's own `tool.result` events. CI runs `core/tests`, so the walk is the red. Red without the rule: a pasted tool transcript in a fixture is not named.
- part: STO-6#4

## Reading of the bytecode question

- words: — every other start of a governor process

The shipped task's start and its restart are covered: `install_release.task_definition` puts `-X pycache_prefix=<release>/.pycache-never-read` and `-B` in both `arguments` and `argv`, and the task's repetition and RestartOnFailure re-run that same argv. The running tick also refuses a prefix with bytecode writing on or one that already holds files (`gov/tick.py:604-620`). What is **not** covered:

1. **The train child — DISAGREE for this start.** `bar/train.py:226-237` (`command`) builds `[python or sys.executable, core/merge_train.py, …]` with **no `-X` and no `-B`**, and `bar/train.py:293-298` (`start_script`) starts it with `subprocess.Popen(argv, cwd=_REPO)` and no environment change. The parent's `-X` is a command-line option, not an environment variable, and `tick._environment` sets only the in-process `sys.dont_write_bytecode` — so the child neither inherits the prefix nor has writing off. A `__pycache__` entry planted beside `core/merge_train.py` or anything it imports is read by a process that can push with the governor's App identity (`--land`), and the child writes `core/__pycache__` into a governed root — the very cache R22 keeps out. The repair is one line in `command`: start the script the way the definition starts the tick (`-X pycache_prefix=<the same never-written folder> -B`), or export `PYTHONPYCACHEPREFIX` and `PYTHONDONTWRITEBYTECODE` from `_environment` so every child inherits both.
2. **The dead-man command — DISAGREE for this start.** `gov/deadman.py:550-607` (`main`) imports `adapters`, `ledger` and `outbound_gate` from the release and opens the store with the config's credential, and **no shipped definition starts it with any flag** (`install_release.py` names only the tick's task; `git grep deadman packages/arguspilot/gov/install_release.py` is empty). Whoever registers the off-machine task — the owner's W1 step — runs `python gov/deadman.py --config …` with the default interpreter: a planted pyc beside any module it imports runs in the process that holds the tracker credential and the policy. The repair: a task definition for the command, built by the same function and carrying the same two flags (and `_environment`'s check, or its own).
3. **The long smoke's own governor start — a check-level gap.** `tests/smoke/smoke_s7b1.py:315` starts the governor as `[sys.executable, "-B", <tick>, …]` — `-B` only. The smoke therefore reads a `__pycache__` (the very mechanism the clause is about), and it no longer mirrors the shipped start; the CI-sized case in `test_gov_bytecode.py` uses the definition, so the *product* is tested, but the smoke that says it runs "the real governor" runs it differently.
4. **A start that names no prefix is accepted.** `tick._environment` refuses a prefix with writing on and a prefix that holds files, but `prefix` `None` passes (it sets `dont_write_bytecode` and returns `{"pycache_prefix": None}`). So a governor started by hand, by a debugging command or by any launcher other than the task reads bytecode without a word. If the rule is "the governor never imports planted bytecode", the process should at least **name** a start with no prefix (a named state, not a silent pass), or refuse it where the release manifest is present.

The asks are inside the tick (no separate governor process), and the operator's `ask.py filter` is not the governor; the lane sessions the dispatch starts are the agent's own processes under their own credential.
DONE

