# E2E-B — the onboarding rulebook

Lane E2E-B: package 2 of step S-E2Ea (`HARNESS_V3_PLAN.md:431`), brought up to the
sprint 2 end state (base `origin/step/S2-train6`, 7d61abb) for sprint 3. The
readiness checklist and the monitor runbook are section 4.10 (line 563); the
deferred live rows are line 341. Rulings: `sprint2-rulings.md`; lessons:
`s2-lessons1.txt`.

## The packages

| Pkg | Delivers | Files |
|---|---|---|
| P02 | the rulebook: every project-config key with an example that validates, the governor's own config, the seven platform settings on both hosts, the readiness checklist as command and answer with who does it, the observation that closes each deferred live row, the monitor runbook, and recovery | `docs/ONBOARDING.md`, `packages/arguspilot/tests/test_onboarding_doc.py` |
| P02b | the document against the shipped code: the `arguspilot` name, the backup/restore/accept-restore/settle/probes verbs, `code.owner`, `project_sha256`, `anchor_issue`/`anchor_author`, the planner block, `publish.auto_publish_generated`, incidents that block a lane | the same two files |

No shipped module changes, so no registry row and no `docs/controls/pending.json`
row are needed.

## The rules the document carries

- **A project is a config, never a code change**, and the config lives with the
  project. The key table is the schema's leaf keys, checked both ways.
- **The one name to type is `arguspilot`** (`console.py --as arguspilot`, and the
  release's `bin\arguspilot.cmd`); `runproctor` is the narrower second name.
- **Every command the document prints is a command of this tree**, and the test
  parses each against the real CLI: the script, the verb from argparse's choice
  group, then the flags.
- **Every key it names is read by the code it names**: the governor's against
  `tick.CONFIG_REQUIRED`/`CONFIG_OPTIONAL`, the planner's against
  `gov/planner.py`, the seven settings against `core/settings_preflight.py`.
- **The exit code is the answer**, and the document states the one each command
  returns: `doctor` 0 only when clean, `settle` 1 while a row stays open, a
  restore 1 without `--replace`.
- **The owner is handed nothing an agent can do.** The owner rows are the gate
  before general delivery and the scheduled task; closing an incident is the
  owner's record, and the document says no command closes one.

## Acceptance rows of this package, and their carriers

| row | test |
|---|---|
| Every printed command exists, with its verb and flags | `test_every_command_is_a_command_of_this_tree` |
| The project keys are the schema's, and no others | `test_the_project_keys_are_the_schema_s` |
| The governor keys are the tick's | `test_the_governor_keys_are_the_tick_s` |
| The planner keys are `gov/planner.py`'s | `test_the_planner_keys_are_the_planner_s` |
| The seven settings are the preflight's | `test_the_seven_settings_are_the_preflight_s` |
| Every path exists, every quoted code is still in its module | `test_every_path_it_names_exists`, `test_every_code_it_quotes_is_still_in_its_module` |
| The example config validates | `test_the_example_config_validates` |
| The commands answer with the stated exit codes | `test_1_…` to `test_18_…` in `RunAsWritten` |
| A renamed verb, project key, governor key, setting or planner key, a missing file, a dropped row: each is rejected | the seven in `Mutants` |

## What is not shown

- `scripts/install.py` only in its refusal leg (a governor root outside the
  declared one, exit 2); a real install exports a commit, copies the interpreter,
  sets an ACL and ticks once.
- No governor tick completes on a fixture here: a release must be installed and
  locked, so the tick runs are the start refusals only.
- The network: no command in the document is run against a tracker, a code host
  or a model. The settings preflight judges a recorded read; the settle lookup is
  a recorded file.

## Where the code and the plan disagree, or a row is still owed

- `views.SOURCES` names `gov/upkeep.py` for the `anchor` row, which writes
  `anchor_state`; the row is `OK` with `anchor_issue` and `anchor_author` set,
  `NOT_CONFIGURED` otherwise (and that keeps the doctor at 1).
- The five remote probe channels are recorded `unknown`, "needs the test
  repository", and printed as exempt rather than as clean: the readiness line for
  them is "by instruction only", as 3.1 says.
- `status` carries no per-lane session age, so the monitor reads a lane's liveness
  from the code host and the tracker, as the document says.
- An incident is closed by the owner's `CLOSE <incident id>` line on its page,
  read by `gov/owner_channel.py` and closed through `gov/incident_close.py`.
