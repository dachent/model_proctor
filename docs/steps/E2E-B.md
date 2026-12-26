# E2E-B — the onboarding rulebook

Lane E2E-B of sprint 2: package 2 of step S-E2Ea. Step row:
`HARNESS_V3_PLAN.md:431`; the readiness checklist and the monitor runbook are
section 4.10 (line 563); the deferred live rows are line 341; the rows the
document serves are CFG-1 (line 184), CFG-2 (line 185), STO-7 (line 178), GOV-1
(line 135) and OPS-1 (line 194). Lead brief `briefs/E2E-B.txt`; rulings
`sprint2-rulings.md`; lessons `s2-lessons1.txt`.

## The package

| Pkg | Delivers | Files |
|---|---|---|
| P02 | `docs/ONBOARDING.md`: every config key the owner decides with one invented example that validates; the live-sprint readiness checklist as a command and its passing answer with who does it; the one observation that closes each deferred live row; the monitor runbook; and recovery for a restore, a governor that does not start, a held lane and an `OUTCOME_UNKNOWN` row — plus the test that takes the commands, keys, paths and exit codes out of the document and checks them against the real command lines, the schema and the tree | `docs/ONBOARDING.md`, `packages/arguspilot/tests/test_onboarding_doc.py` |

No shipped module changes, so no registry row and no `docs/controls/pending.json`
row are needed.

## The rules the document carries

- **A project is a config, never a code change**, and the config lives with the
  project. The key table holds every leaf key of
  `contracts/project-config.schema.json`, checked both ways: a key in the schema
  and not in the table is red, and so is the reverse.
- **Every command in the document is real and the test runs it** in a store the
  document itself builds. A command that does not exist is not written as one: it
  says what is absent and which step adds it.
- **Exit codes are the commands' own**, not the document's intent: 0/2 for the
  config validator, 0/1 for `init` (a second init is `already_initialized`), 0/2
  for a governor tick with the refusal named in its JSON, 0/1 for the settings
  preflight and the A/B policy gate, 0/1 for the lease page, and 0 for the lock
  probe whose answer is a field.
- **The answer is the rows, not the exit code.** `doctor` exits 0 whenever it
  read the store, so the document's pass condition is over the rows, and it names
  the rows that read `NOT_RECORDED` on this build.
- **The owner is handed nothing an agent can do.** The two owner rows are the
  gate before general delivery and the governor's scheduled task; the document
  says in words that no agent registers one.
- **A claim about absent code is checked against the code**: the document says a
  restore has no command, and the test reads `core/backup.py` to see there is
  none.

## Acceptance rows of this package, and their carriers

| row | test |
|---|---|
| Every command in the document exists and takes the flags the document gives it | `test_every_command_is_a_command_of_this_tree` |
| Every config key the schema has is documented, and no other | `test_every_config_key_of_the_schema_is_documented` |
| Every path the document names is a file of the tree | `test_every_path_it_names_exists` |
| The example config validates with no code change | `test_the_example_config_validates` |
| A renamed verb, a dropped key and a missing file each turn the same checks red | `test_a_renamed_verb_is_rejected`, `test_a_dropped_key_is_rejected`, `test_a_missing_file_is_rejected` |
| The commands answer with the exit codes the document states | `test_1_…` to `test_13_…` in `RunAsWritten` |
| No plan id arrives without its meaning, and no machine-specific text is in it | `test_no_plan_id_arrives_without_its_meaning`, `test_it_carries_no_machine_specific_text` |

## What is not shown

- `scripts/install.py --governor-release` runs only its refusal leg (a governor
  root outside the declared one, exit 2). The install itself exports a commit,
  copies the interpreter, sets an ACL and runs one tick from the new release; no
  test of this package does that.
- No governor tick completes on this base: the production family is
  `not_implemented` until its tracker (S-PLN) and code host (S5) exist, and the
  test family needs an installed, locked release whose manifest the tick can read.
- The scheduled task is the owner's act and no script here registers one.

## Where the code and the plan disagree

- `gov/probes.py`'s docstring says the scheduled-task definition is built by
  `gov/install.py`; there is no such file (the installer is
  `gov/install_release.py`).
- Section 4.10 asks for five channels to be probed before a sprint (a push, a
  tracker transition, a write to `state\`, `spool\` and `custody\`, a mutating
  verb, and a prompt into a lane's session). The shipped probe covers writes to
  the state, custody and governor roots and a stop of a process it starts itself;
  the document says so and lists the rest as "by instruction only".
- `doctor`'s `tracker_read` and `restriction_read` are `NOT_RECORDED` with step
  S5, so the "age of the last tracker and restriction read" that 4.10 wants is not
  readable yet; the document names the rows.
- `ops.py reconcile` runs with the reader role, so it reports the open
  `OUTCOME_UNKNOWN` rows with `intents: not_given` and settles none: the lookup
  runs inside the governor, which needs a release first.
