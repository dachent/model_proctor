# Onboarding a project onto the harness

A project joins this harness as one JSON file and one command. No harness module
names a project, and an onboarding changes no code: the config says who the
project is, and the harness reads it. The file lives with the project, never in
this repository, because it names that project's tracker, its code host and its
own data rules. This file, `docs/ONBOARDING.md`, is the whole rulebook; nothing
in it is done by an agent that you could not check.

Two things this build does not have are named where they matter: the production
adapter family refuses to start, and no command takes or restores a backup yet.
Neither is written below as though it existed.

## 1. The project config

Every harness command in this file is spelled as the script and its verb, because
this build installs no `arguspilot` name of its own: the ops verbs are
`python packages/arguspilot/ops.py <verb>`, and the rest are scripts with their
own names.
<!-- WIRE-B: when the one `arguspilot` name is installed, every
     `python packages/arguspilot/ops.py <verb>` below becomes `arguspilot <verb>`,
     and this paragraph and the test's command runner are the only other edits. -->

Validate the file. Exit 0 prints the config as the harness reads it, with the
defaults filled in; exit 2 prints one refusal — a code, the field's path, and the
rule it broke.

```powershell
python core/project_config.py --config <config-file>
```

Onboard it. This validates the config again, creates the store and records what
it read. Exit 0 writes `<state-root>/init.json` with the config's sha256; a
second init on the same state root refuses with `already_initialized` and exit 1,
because it would overwrite the record of the first.

```powershell
python packages/arguspilot/ops.py init --state <state-root> --config <config-file>
```

One example that validates. `acme-widgets`, its tracker and its repository are
invented.

```json
{
  "schema": "bvh.project-config/v1",
  "project_id": "acme-widgets",
  "tracker": {
    "kind": "jira",
    "url": "https://tracker.example.test",
    "project": "WIDG",
    "statuses": {
      "workable": ["In Progress"],
      "done": ["Done"],
      "held": ["Blocked"]
    },
    "blocks_link": "is blocked by",
    "blocker_wait": 20
  },
  "code": {
    "host": "bitbucket",
    "repo": "acme/widgets",
    "default_branch": "main"
  },
  "selection": {"keys": ["WIDG-101"]},
  "plan_home": {"kind": "comment", "allowed_authors": ["acme-owner"]},
  "verification": {
    "trusted_commands": [["python", "-m", "unittest", "discover", "-s", "tests"]],
    "verify_timeout_s": 1800,
    "stagnation_threshold": 2,
    "max_dispatches": 2
  },
  "publish": {"auto_publish_generated": false, "credential_profile": "acme-planner"},
  "settings": {"release_refs": ["refs/heads/release/*"]},
  "policy": {"stagnation_threshold": 2},
  "data_policy": {
    "scan": "secret-engine/v1",
    "fail_closed": true,
    "publish": {"surfaces": ["plan", "comment"], "targets": ["the ticket's own comment thread"]}
  },
  "owner_shell": "powershell",
  "agent_tools": ["shell", "file edit", "git commit"],
  "owner_only_steps": ["merge the change", "record Done"]
}
```

### Every key the owner decides

| key | required | what it does |
|---|---|---|
| `schema` | yes | The version tag, written as `bvh.project-config/v1`. |
| `project_id` | yes | The one name the ledger, the leases and the config agree on: lower case, no space. |
| `tracker.kind` | yes | Exactly one provider, from `jira`, `bitbucket`, `github`, `fixture`. It also fixes the shape of a ticket key. |
| `tracker.url` | no | The tracker's address, as `https`, with no credentials in it. |
| `tracker.project` | no | The project the tickets live in, in the tracker's own words. |
| `tracker.statuses.workable` | yes | The statuses that let work begin or go on, compared exactly. At least one. |
| `tracker.statuses.done` | yes | The statuses that mean finished, and must be exactly the platform's done-category list. At least one. |
| `tracker.statuses.held` | yes | The statuses that cannot start work. May be empty, and no text may appear in two lists. |
| `tracker.blocks_link` | no | Which link means "must be complete first": `is blocked by` (inward) or `blocks` (outward). Default `is blocked by`. |
| `tracker.blocker_wait` | no | How many off-board blockers one scan reads. Default 50. |
| `code.host` | yes | The code host's family, lower case, from the adapters this build has (`bitbucket`). |
| `code.repo` | no | The repository as `owner/name`. |
| `code.default_branch` | no | The branch a merge lands on, when the host's default is not it. |
| `selection.keys` | one of three | The ticket keys to work, in the tracker's own key shape, with no duplicates. |
| `selection.epic` | one of three | The epic to work, instead of named keys. |
| `selection.milestone` | one of three | The milestone to work, instead of named keys. Exactly one of the three is set. |
| `plan_home.kind` | yes | Where the plan lives: `comment`, on the ticket itself, which is the only home. |
| `plan_home.allowed_authors` | no | The authors whose comment counts as your plan. Absent or empty means nobody may edit it. |
| `verification.trusted_commands` | yes | The commands that verify a change, as argv lists, never a joined command line and never a shell. |
| `verification.verify_timeout_s` | no | The verifier's budget. At least 600 and at most 86400; it may be raised, never lowered. |
| `verification.stagnation_threshold` | no | How many failing dispatches switch the lane. 1 to 3; it may be lowered, never raised. |
| `verification.max_dispatches` | no | How many dispatches one task gets. 1 to 3; fewer, never more. |
| `verification.dispatch_timeout_s` | no | The dispatch budget, which must nest inside the verifier's and the ceiling built from `grace_s`. |
| `verification.grace_s` | no | The grace between asking a child to stop and killing it. At most 60. |
| `verification.lanes` | no | The lanes a task may take, from `cheap`, `substantial`, `marathon`. |
| `publish.auto_publish_generated` | no | Whether a generated plan is published without asking. False when absent; true needs `credential_profile` and an open `plan` surface. |
| `publish.credential_profile` | no | The credential profile that holds the issue-edit scope. |
| `settings.release_refs` | yes | The release branches the settings preflight reads, as full `refs/heads/...` names with at most one trailing star. May be empty. |
| `policy.verify_timeout_s` | no | The same floor restated; a value that weakens one is refused. |
| `policy.stagnation_threshold` | no | The same floor restated; a value that weakens one is refused. |
| `policy.max_dispatches` | no | The same floor restated; a value that weakens one is refused. |
| `data_policy.scan` | yes | The scan every outbound write runs through. The only wired engine is `secret-engine/v1`. |
| `data_policy.fail_closed` | yes | Whether an unscannable write is refused rather than sent. |
| `data_policy.allow` | no | Text the scan lets through, by its own markers. |
| `data_policy.allow_markers` | no | Words inside a key-shaped value that mark it as documentation. |
| `data_policy.pattern_sets` | no | The pattern sets to run. `default` is the one set this build has. |
| `data_policy.publish.surfaces` | no | What may be published: `plan`, `comment`, `status`, `anchor`, `export`. Absent opens nothing. |
| `data_policy.publish.targets` | no | Where those surfaces may go, in your words. |
| `owner_shell` | no | The shell your own commands are written for: `powershell` or `cmd`. |
| `agent_tools` | no | What the agent can do itself. A step one of these covers is never put to you as a question. |
| `owner_only_steps` | no | Steps only you can take. It adds to your mandate and never narrows it. |

A refusal names the field's path and never the value. The one worth meeting
early: any text that looks like a credential — user info in a URL, a
credential-named query or argument, a key-shaped value with no marker — refuses
the whole file.

## 2. Live-sprint readiness

Before your first live sprint, every line below must give the answer beside it.
"Agent" is a harness lane running the command and recording the output; "owner"
is you alone. The commands that need a value you supply take it in angle
brackets.

| check | command | passes on | who |
|---|---|---|---|
| The target's config validates with no code change. | `python core/project_config.py --config <config-file>` | exit 0 | agent |
| The store exists and records the config it was onboarded with. | `python packages/arguspilot/ops.py init --state <state-root> --config <config-file>` | exit 0, and `<state-root>/init.json` names the config's sha256 | agent |
| The settings the project relies on are the settings it has. | `python core/settings_preflight.py --input <read-file>` | exit 0 | agent |
| The doctor has nothing unreadable, stale, unknown or unrecorded. | `python packages/arguspilot/ops.py doctor --state <state-root>` | exit 0 | agent |
| The project's adapters pass the frozen conformance suite, once, before its first dispatch. | `python core/conformance.py --interface <name> --adapter <path.py:Class>` | exit 0 on the test project; a red suite refuses the first dispatch | agent |
| The project's A/B settings tighten the gate and do not disable it. | `python packages/arguspilot/ab_spec.py --check-policy <policy-file>` | exit 0 | agent |
| The local channels are probed from the monitor's own context. | `python packages/arguspilot/gov/probes.py --roots <roots-file> --out <record-file> --no-stop` | exit 0, and every channel's `outcome` is `refused` or is listed to you as "by instruction only" | agent |
| A governor release is installed and authorized. | `python scripts/install.py --governor-release <revision> --gov-root <gov-root>` | exit 0 installed and authorized; 2 refused; 3 installed but the lock unproven; 4 the new release's first tick did not complete | agent |
| The governor starts by itself. | none: the scheduled task is registered by you | the governor's task exists and has restarted it at least once | owner |
| Gate before general delivery is passed. | none | you have recorded it | owner |

`doctor`'s exit code is the answer: 0 only when every row is `OK` — read, fresh,
of the shape it should have. A row that is `UNREADABLE`, `STALE`, `UNKNOWN` or
`NOT_RECORDED` exits 1, and a `NOT_RECORDED` row names the module that owes it,
so a figure nobody records is a hole in the evidence and not a green tick. On
this build `last_tick`, `backup`, `usage`, `tracker_read`, `restriction_read`,
`governor_restarts` and `code_host_429` read `NOT_RECORDED`, so the doctor line
above cannot be met yet; the modules that owe them are named in the row.
<!-- WIRE-B: the exit code and the module owner are in place (2026-12-25); the
     seven rows close when the governor's tick and the two read steps land. -->

The settings preflight reads a recorded read of the platform, not the platform:
the file names every ref it read and what each setting says, and the command
judges it. One mandatory setting that is absent, stated as not wanted,
unreadable, drifted since the last accepted read, or readable with its outcome
unshown refuses and names the setting; one that drifted also prints the two owner
acts that could cover it.

The governor cannot dispatch to a real project on this build: the production
adapter family (`kimi-code`) refuses to start with `not_implemented`, naming its
missing tracker (S-PLN) and code host (S5). The test family (`fake`) starts, and
smoke runs use it.

## 3. The deferred live rows

Each row closes on one observation from the first live sprint, and on nothing
else. A sprint that produces no such observation leaves the row open and holds
nothing back.

| row | the observation that closes it |
|---|---|
| Config-only onboarding of a real target | `core/project_config.py` exits 0 on that project's config and `ops.py init` exits 0, with no change to the harness's code. |
| Pinned skills in a worker's child home | One real dispatch whose child home holds `skills.pins.json` naming the role and each skill's hash, and the skill's invocation seen in that child's own log. The log is written by the child, so it detects the invocation and does not prove it. |
| The whole mission on that target | Your Done after a landed receipt, in this order: ticket, plan, code, verify, pull request, governor approval, your merge, the closure record with the A/B verdict, your Done — killed and resumed at a state you chose. |
| The fault boundaries at states you choose | A kill during a write, at a state you chose, resumed to the same ledger state with no duplicate remote write. |

## 4. The monitor

The monitor is a second model session — a harness profile with repository read
and tracker browse — told to change nothing. Under one Windows login that is an
instruction and not a refusal: the session has your file rights and can reach
what any lane can. The readiness probes above are what turns the instruction
into a refusal on the channels they find refused; the rest you accept as "by
instruction only" when you decide to start.

Its interval is yours. Each interval an agent captures the two files below, and
the monitor reads them with git, the code host and the tracker. It runs no
harness verb itself:

```powershell
python packages/arguspilot/ops.py doctor --state <state-root> | Out-File -Encoding utf8 <doctor-file>
python packages/arguspilot/ops.py export-evidence --state <state-root> --out <export-file>
```

The export carries the status and the evidence rows with a sha256 over the whole
file, so a reading is bound to what was produced. The status it carries states
its own `read_at` and the snapshot it was read against. A per-lane line — the
session the governor has bound and the age of the last turn it saw — is what the
live sprint's monitor needs and the status does not carry yet, so read a lane's
liveness from the code host and the tracker, and treat a lane whose last branch
and last ticket state are both old as UNKNOWN rather than healthy. A reading
older than two intervals, or missing, is UNKNOWN too, never healthy.

What it watches, because a short smoke run cannot show it: the age of the last
completed tick, the WAL's size, the open `OUTCOME_UNKNOWN` rows, holds and
leases, the age of the oldest spool request, the age of the last backup, the
governor's restarts, the code-host requests and 429 replies of the last hour,
lanes with no pushed branch, statuses with no read id, and restriction drift.

A row's state is one of five words, and they are not interchangeable. `OK` was
read and is inside its bound; `STALE` was read and is older than it;
`UNREADABLE` is missing or cannot be read; `NOT_RECORDED` is a figure no step
writes yet, named with its step; `UNKNOWN` is a shape that is neither absence nor
a reading.

What pages you does not depend on the monitor: the off-machine dead-man, a
restriction that drifted, progress that stopped, and an open scan incident.

The harness tells its own words from yours: it never reads a comment it wrote,
and when its account is the same as yours, or cannot be read from the adapter, it
takes no grant, ruling, release or close from that channel and says so
(`owner_account_shared`, `owner_account_unknown`). Your words passed on by another
session are recorded as a relay and approve nothing; a relay may not start work
under this build.

The probes cover the state, custody and governor folders and a stop of a process
the probe starts itself. They do not cover a push, a tracker transition, a
mutating verb or a prompt into a lane's session; those are reported by hand
until a later step probes them.

## 5. Recovery

### Restore a backup

There is no command for this on this build. Nothing calls the backup module's
take or restore from a verb, so the drill — take a backup, stop the governor,
restore under it, restart — cannot be run from a shell yet; the verb comes with
the governor's backup case (S7b). The doctor shows the age of the last backup and
reads `NOT_RECORDED` with the step that fills it. What the module already holds,
and a restore will hold to: it verifies before it writes and again after, it
refuses while a governor is running, and it refuses a backup with a non-empty
write-ahead log beside it.
<!-- WIRE-B: when the backup and restore verbs land, this section becomes the two
     commands and their exit codes, the doctor row for the backup age is read
     rather than NOT_RECORDED, and the test's backup claim (no __main__ in
     core/backup.py) is replaced by a run of the verb. -->

### A governor that does not start

Run one tick by hand. Exit 0 is one completed tick; exit 2 is a refusal before
the first tick, and the JSON names the reason and the call that refused.

```powershell
python packages/arguspilot/gov/tick.py --config <gov-config> --once
```

| code | what it says | what you do |
|---|---|---|
| `not_implemented` | this family has no tracker or no code host yet (`kimi-code`: tracker S-PLN, code host S5) | smoke runs use `fake`; a real target waits for those steps |
| `adapter_unknown` | the config names a family this build does not have | correct the name to `fake` or `kimi-code` |
| `policy_refused` | a Python bytecode cache prefix is in force **with bytecode writing on** (the cache would land outside the lock, STO-1 R22), or the prefix it names holds files (bytecode planted there would be loaded, STO-1[4]) | start the tick with `-B` and a prefix nothing writes — the installed task does both (`-X pycache_prefix=<release>/.pycache-never-read`); clear `PYTHONPYCACHEPREFIX` otherwise |
| `schema_refused` | the store is missing, or the release manifest cannot be read | `ops.py init` for the first; `scripts/install.py --governor-release` for the second |

### A held lane

A pause and a resume are requests into the spool, and the governor is the only
thing that applies them. Both exit 0 with `"queued": true`, which means queued
and not done.

```powershell
python packages/arguspilot/ops.py pause --state <state-root> --scope <lane-scope>
python packages/arguspilot/ops.py resume --state <state-root> --scope <lane-scope>
```

A pause that will not clear is therefore one of two things: no governor is
running to apply it, which the doctor shows as the oldest spool request growing
past five minutes into `STALE`, or a hold the governor keeps. Leases are read
apart. This prints one line for every live lease and a line starting `PAGE` for
one that is overdue; it exits 0 with no page row and 1 with one.

```powershell
python packages/arguspilot/run_lease.py status --db <db-file>
```

One more reader answers "what may happen next" for a session the ledger has
imported: it prints exactly one action, or a named reason with no action. A store
with no imported session refuses, names the session and exits 1 with
`policy_refused`.

```powershell
python packages/arguspilot/ops.py next --state <state-root> --sid <sid> --tickets <ticket-key>
```

### An OUTCOME_UNKNOWN row

An outbound write whose return mark never arrived: it was sent, and nothing yet
says whether it landed. The doctor counts them in `outcome_unknown`, and a count
above zero is a row waiting for a lookup.

```powershell
python packages/arguspilot/ops.py reconcile --state <state-root> --tickets <ticket-key>
```

It exits 0 and reports `"intents"` with the state `not_given`, because the
command runs with the reader role and no adapter is wired to it: it reports the
open rows and settles none of them. Only a lookup settles one — the same key, the
same kind and the same content hash is landed, anything else is doubt — and the
lookup runs in the governor, so until a governor release is installed the row
stays open and the count is the honest answer.
<!-- WIRE-B: when the reconcile names the rows it did not settle, replace
     "reports the open rows and settles none of them" with that answer and drop
     the `intents: not_given` claim from the paragraph and from test_6. -->
