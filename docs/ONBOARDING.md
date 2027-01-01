# Onboarding a project onto the harness

A project joins this harness as one JSON file and one command. No harness module
names a project, and an onboarding changes no code: the config says who the
project is, and the harness reads it. The file lives with the project, never in
this repository, because it names that project's tracker, its code host and its
own data rules. This file, `docs/ONBOARDING.md`, is the whole rulebook; nothing
in it is done by an agent that you could not check.

Everything below is a command, a setting or a file you can check for yourself: a
command that does not exist is written as absent and names the step that adds it.

## 0. The hooks

The repository ships the hook, `.githooks/pre-push`; git has to be told to use it,
once per clone, and that is the whole setup:

```powershell
git -C <repo-root> config core.hooksPath .githooks
```

**What it reads.** One command, `python -B core/hooks_check.py --pre-push`, scans
**every commit the push brings** as content — the blobs of `remote..local`, a
merge against each parent, an annotated tag peeled to its commit; a new branch is
"what no remote ref has", and a remote commit this repository does not hold is the
same. The `-B` is not decoration: without it the interpreter writes
`core/__pycache__/*.pyc` into the project, and the next `git add -A` commits
bytecode that folds a split rule into the whole shape the scan refuses. A hook
that is installed is not yet a hook that refuses; the launch makes the
probe's record itself and nobody types anything for it.

**After an update, the hook is copied again.** The launch accepts only the
harness's own hook, by its digest; a hook installed before an update carries the
older digest and is refused `hook_not_shipped` until the shipped
`.githooks/pre-push` is copied into the project again (or `core.hooksPath` points
at the harness's own folder).

**What it does not see**, and what it refuses although harmless — read this before
trusting it as the whole gate:

- file names are never read, only the content of blobs, commit messages and tags;
- a credential kind with no rule is no hit: Stripe keys (`sk_live_…`), database
  addresses (`postgresql://user:…@host`), `Authorization: Basic …`;
- a value that carries a marker word (`example`, `dummy`, `placeholder`) is free,
  and so is an unquoted letters-only value with an underscore
  (`api_key: live_xxx` reads as a name);
- it refuses harmless text all the same: a long `sk-…` CSS class, a type name
  after `access_token:` in TypeScript, a sentence like `Bearer <a word>`.

The way out is the reviewed list: a hit you have read and accepted goes into
`.bvh/scan-reviewed.json` by path, rule and digest, on the default branch, with
your own command — never by loosening a rule or a marker.

**What is not in it.** The bar's own steps — the registry, the rule register, the
freeze, the placement, the scope gate and the baseline — compare a tree against its
base, and a throwaway checkout of the pushed commit has no base. They run at the
launch and in `packages/arguspilot/bar/cli.py`, which is where a real tree is
(`docs/steps/S3-O11.md` says which runs where).

**What a refusal says.** The scan's own answer on stderr, one code and its counts,
then `pre-push: the project's scan refused; the push is refused`; a checkout where
the scan is not present answers `pre-push: harness_unset: this project has no
core/hooks_check.py and names no installed harness` and the line to set one. The
text it read is never printed.

**A project that is not this repository.** One command puts the hook and both
settings into it, and ends with the hook's own check:

```powershell
python scripts/install.py --hooks <repo-root>
```

Run from a checkout of this repository (`--harness <folder>` names another copy
of it). It writes `<repo-root>/.githooks/pre-push` with the shipped hook's bytes,
sets `core.hooksPath = .githooks` and `bvh.harness = <harness>`, then runs
`core/hooks_check.py --repo <repo-root>` and prints its answer; exit 0 means the
hook is in force, 3 means it refused and printed why, 1 means the check failed.
**It never overwrites a hook the project already has**: a `core.hooksPath` naming
another folder, a `.git/hooks/pre-push` the project relies on, or a
`.githooks/pre-push` holding other bytes is refused by name, before anything is
written. The hook first looks for `core/hooks_check.py` in its own tree and,
finding none, runs the one the harness folder holds; with neither, the push is
refused with `harness_unset` and the line to set. Tried in a fresh project with
the shipped hook: a clean commit lands, and a commit carrying a key-shaped block
is refused (`scan_refused`, one hit). **The limits**, as `docs/steps/S3-O11.md`
states them: five files in this repository are made to be bad and are refused by
design (three calibration cases and one registry seed, named there), and the hook
is proven to refuse the project's own bad shapes and pass a clean one — not
proven to be the gate, since breadth and the project's own rules make a fake
expensive, not impossible.

## 1. The project config

The one name to type is `arguspilot`. In a working checkout it is
`python packages/arguspilot/console.py --as arguspilot init` (the same file, any
verb); once a release is installed the same verbs are
`<gov-root>/bin/arguspilot.cmd <verb>`. The second name is narrower on purpose:
`runproctor` offers `doctor` and `status` and refuses every other verb by name.

Validate the file. Exit 0 prints the config as the harness reads it, with the
defaults filled in; exit 2 prints one refusal — a code, the field's path, and the
rule it broke.

```powershell
python core/project_config.py --config <config-file>
```

Onboard it. This validates the config again, creates the state root if it is not
there, creates the store and records what it read. Exit 0 writes
`<state-root>/init.json` with the config's sha256; a second init on the same
state root refuses with `already_initialized` and exit 1, because it would
overwrite the record of the first.

```powershell
arguspilot init --state <state-root> --config <config-file>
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
    "default_branch": "main",
    "owner": "acme-owner"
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
| `tracker.kind` | yes | Exactly one provider, from `jira`, `bitbucket`, `github`, `fixture`; it also fixes the shape of a ticket key. This build has an adapter for `jira` only, and the governor refuses any other kind at start by name. |
| `tracker.url` | no | The tracker's address, as `https`, with no credentials in it. |
| `tracker.project` | no | The project the tickets live in, in the tracker's own words. On a `jira` tracker every selected key must begin with it. |
| `tracker.owner` | no | The tracker account whose comment is your word (AUT-2): a Jira account id, not a name. Without it a tracker comment cannot be matched to you, so nothing on the tracker answers; `code.owner` is the code host's account beside it. |
| `tracker.statuses.workable` | yes | The statuses that let work begin or go on, compared exactly. At least one. |
| `tracker.statuses.done` | yes | The statuses that mean finished, and must be exactly the platform's done-category list. At least one. |
| `tracker.statuses.held` | yes | The statuses that cannot start work. May be empty, and no text may appear in two lists. |
| `tracker.blocks_link` | no | Which link means "must be complete first": `is blocked by` (inward) or `blocks` (outward). Default `is blocked by`. |
| `tracker.blocker_wait` | no | How many off-board blockers one scan reads. Default 50. |
| `code.host` | yes | The code host's family, lower case: `bitbucket` or `github`, the two the bar has. |
| `code.repo` | no | The repository as `owner/name`. |
| `code.default_branch` | no | The branch a merge lands on, when the host's default is not it. |
| `code.owner` | no | The platform account that alone may merge into the repository. The host reads `no_direct_push` and `owner_only_merge` against it; name none and those two read unknown, and dispatch refuses by name. |
| `selection.keys` | one of three | The ticket keys to work, in the tracker's own key shape, with no duplicates, and each inside `tracker.project` when the kind carries a prefix. |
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
| `settings.not_wanted` | no | The settings the owner states as not wanted, by the preflight's own names (a name it does not read is refused when the config is read). A mandatory setting named here is refused at the reading, by name — the check is never taken out. |
| `policy` | yes | The floors, restated for a policy block; the section is required and may be `{}`, and a value that weakens a floor is refused. |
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
| `path_classes.extend` | no | Tier rows your project appends to the one path table the bar and the planner share: `{"extend": {"<path>": "<tier>"}}`. The table may only grow or stay equal — a `replace`, or a row that shortens or lowers it, is refused. |
| `owner_shell` | no | The shell your own commands are written for: `powershell` or `cmd`. |
| `agent_tools` | no | What the agent can do itself. A step one of these covers is never put to you as a question. |
| `owner_only_steps` | no | Steps only you can take. It adds to your mandate and never narrows it. |

A refusal names the field's path and never the value. The one worth meeting
early: any text that looks like a credential — user info in a URL, a
credential-named query or argument, a key-shaped value with no marker — refuses
the whole file. The second: a key from another project. On a tracker whose keys
carry a prefix, `selection.keys` outside `tracker.project` is refused at once
(`'OTHER-1' is not a key of project 'WIDG' on a 'jira' tracker`), not later as a
ticket the tracker does not have.

## 2. The governor's own config

The governor is one process the scheduled task starts. Its configuration is one
JSON file, outside the release folder — the installer writes it beside the
releases, `<gov-root>/config.json`, for a state root of the default place, and a
state root it is given keeps its own file (`<state-root>/config.<sha>.json`);
the release's record names the file in force, and you edit the keys it leaves to
you. The
release folder is the locked half (STO-1 R21: code, interpreter and venv, denied to
write, delete and rename for the login); the config is the owner's half, and it is
not in the release's manifest, so editing it breaks nothing. Every path in it is
absolute, and the installer creates the folders. One state root, one store:
`state` and `db` name the same root and the same file `arguspilot init --state`
made.

| key | required | what it is |
|---|---|---|
| `db` | yes | The store: `<state-root>/control.db` — the file `arguspilot init --state <state-root>` made, never a second one beside the governor. |
| `spool` | yes | Where requests wait for the next tick (`pause`, `resume`, `cancel`): `<state-root>/spool`. |
| `state` | yes | The state root: the init record, probes and the planner's own folders — the same `<state-root>` init was run on. |
| `custody` | yes | Where quarantined artifacts are held: `<gov-root>/custody`. |
| `gov` | yes | The governor's root: releases, the lock record, `bin\`, and this config beside them. |
| `manifest` | yes | The installed release's manifest. |
| `authorized` | yes | The revision the governor is authorized to run. |
| `adapters` | yes | The family, as a name or as the block below. |
| `project` | no | The project's config file (CFG-1). |
| `project_sha256` | no | The digest of the project config that was accepted. |
| `anchor_issue` | no | The ticket the chain head is posted to. |
| `anchor_author` | no | The account the chain head is posted as. |
| `planner` | no | The planner block, below. |
| `repo_checkout` | no | The checkout the governor reads for a tree the code host does not state (git), and for its own item receipts. |
| `targets` | no | The lanes to dispatch, one `bvh.target/v1` document each: `key`, `lane`, `repo`, `tracker_ticket`, `base_ref`, `data_policy`. |
| `cap` | no | The concurrency meter's own settings. |
| `page_ticket` | no | The ticket a page is written to. |
| `heartbeat_ticket` | no | The ticket the tick's heartbeat is written to. |
| `seats` | no | The model seat table: each seat's routes, tried in order. |
| `roster` | no | The delegate roster the worker starts from. |
| `policy` | no | The project's own hold predicates and dispatch policy. |
| `retry` | no | The retry settings the tick uses. |
| `backups` | no | The backup folder, absolute. Default `<db folder>/backups`. |
| `backup_interval_seconds` | no | The interval, a positive whole number. Default 3600. |
| `wal_ceiling_bytes` | no | The write-ahead log's ceiling. Default 512 MiB. |
| `wal_read_bound_seconds` | no | How long one read may hold the log open. Default 5. |
| `installed` | no | True when this config belongs to an installed release. |
| `rehearsal` | no | True for the first tick a schema change runs on the copy: every write the tick would send (the remote writer and the session host) is not sent. |
| `lock` | no | The file that keeps one governor on one state root. |
| `lock_root` | no | The folder the tick's own start lock is taken in (the installer's lock is its own): default `state`. |
| `sessions` | no | Where the host's session records are kept. |
| `instance_id`, `host_pages`, `host_ttl_seconds` | no | The session host's instance name, its page channel and the lease a start takes. |
| `fake_host`, `fake_tracker`, `fake_code_host` | no | The test family's stand-ins: read only when `adapters` is `fake` and refused for every other family. Never set on a real project. |
| `bar` | no | A bar hook registered by name, for tests. |

An unknown key is refused at start by name, never ignored.

### The `adapters` block

`adapters` is a family name — `fake`, `kimi-code` — or a block the installer writes
and you may edit, with these keys (the installer's `--credentials` and
`--transports` files fill it, `--project` fills `project`):

```json
"adapters": {
  "family": "kimi-code",
  "credential_profile": "acme-governor",
  "profiles": {"acme-governor": ["pwsh", "-File", "C:/Tools/acme-cred.ps1", "governor"]},
  "tracker_site": "https://acme.atlassian.net",
  "tracker_account": "gov-bot@acme.example",
  "tracker_credential_profile": "acme-jira",
  "tracker_owner_account": "5b10ac8d82e05b22cc7d4ef5",
  "tracker_cloud_id": "acme-cloud-id",
  "code_transport": "acme_hosts:code_from_profile"
}
```

`family` is the adapter family the tick wires. `credential_profile` names a profile
and `profiles` maps that name to the **argv that prints the credential at the call**
— never a value, and nothing stores, logs or prints it. The tracker is Jira Cloud
REST v3 through the **shipped** transport: `tracker_site` is
`https://<label>.atlassian.net`, `tracker_account` the API account's e-mail, and
`tracker_credential_profile` names the profile whose command prints the API token
(`tracker_credential` names a reader instead); `tracker_cloud_id` is optional and
is what lets the settings read the automation rules. There is **no**
`tracker_transport`: a factory is refused in production by the adapter's own
guard, and the installer refuses the key by name. `code_transport` and
`session_transport` name this machine's transports as `module:attr`; a name that
holds no colon, or a key outside those two, is refused. A family that is not `fake`
needs a transport for each host it calls; the `fake` family takes the test
stand-ins above instead.

### The project it governs

The project's `tracker` block may name `states`: the harness state to the
project's own word (`{"DONE": "Done"}`). A state without an entry stands for
itself; the adapter sends the platform's word on a transition and compares it on
the way back, two harness states on one word are refused, and `DONE`'s word must
be one of the project's `tracker.statuses.done`.

`project` names the project's config file and `project_sha256` the digest that was
accepted. With neither named, the store's own `<state-root>/init.json` record is
the accepted digest. A file whose digest differs is refused at start, the two
digests printed: a config a lane wrote cannot become the rule set, and onboarding
the file again is the act that accepts it. Onboarding records the digest, so do it
before the governor starts.

### Where the chain head is posted

`anchor_issue` and `anchor_author` are the ticket the governor posts the chain
head to and the account it posts as. Without them nothing is posted; once a tick
has run, the doctor's `anchor` row says which of the two is missing.

### The planner block

A missing or harness-written plan is drafted by one planner child and challenged by
the council, with a round record bound to the plan's digest. The block has no seat
of its own: the draft runs on the worker's route, with the worker's environment
allowlist and read-only tools.

| key | what it is |
|---|---|
| `command` | The argv of the drafting child, with the placeholders the planner fills (`{brief}`, `{ticket}`, `{work}`). No `command`, no planning: the block reports `not_configured` and drafts nothing. |
| `council_command` | The argv of the council run. Absent, the shipped `council.py run` is used. |
| `author` | `{"id": ..., "family": ...}` — who the generated plan is attributed to. |
| `reviewers` | The council's reviewers, by seat. An empty list refuses the council step rather than running an empty council. |
| `chair` | The council's chair. |
| `declarations` | Per ticket: `{"declared": ..., "declaration": {...}}` — the tier the ticket is admitted at. A ticket with no declared tier and no carried one is not drafted; one page says so. |
| `timeout_s` | The drafting child's time limit. Default 900. |
| `council_timeout_s` | The council child's time limit. |
| `allow_env` | Environment names the child may inherit. |
| `inject` | A named credential to inject into the child, never a value in the file. |

The planner starts nothing while the lane is held, while the lane has an open
incident, or while the cap has no room beside the live planner and council
children; each tick names which of the three stopped it.

## 3. Live-sprint readiness

Before your first live sprint, every line below must give the answer beside it.
"Agent" is a harness lane running the command and recording the output; "owner"
is you alone. The commands that need a value you supply take it in angle
brackets.

| check | command | passes on | who |
|---|---|---|---|
| The target's config validates with no code change. | `python core/project_config.py --config <config-file>` | exit 0 | agent |
| The store exists and records the config it was onboarded with. | `arguspilot init --state <state-root> --config <config-file>` | exit 0, and `<state-root>/init.json` names the config's sha256 | agent |
| The seven settings the project relies on are the settings it has. | `python core/settings_preflight.py --input <read-file>` | exit 0 | agent |
| The adapters pass the frozen conformance suite, once, before the first dispatch. | `python core/conformance.py --interface <name> --adapter <path.py:Class>` | exit 0 on the project's own adapter; a red suite refuses the first dispatch | agent |
| The project's A/B settings tighten the gate and do not disable it. | `python packages/arguspilot/ab_spec.py --check-policy <policy-file>` | exit 0; the file is a `bvh.ab.policy/1` document — `packages/arguspilot/ab_policy.json` is the shipped one and an example of every key | agent |
| The local channels are probed from the monitor's own context. | `arguspilot probes --state <state-root>` | exit 0, and no channel reads `unknown`; the record lands at `<state-root>/probes.json`, which is the file `doctor` reads (`--out <record-file>` keeps a copy elsewhere) | agent |
| The doctor is clean. | `arguspilot doctor --state <state-root>` | exit 0 | agent |
| A governor release is installed and authorized. | `python scripts/install.py --governor-release <revision> --gov-root <gov-root> --state-root <state-root> --project <config-file> --credentials <credentials-file> --transports <transports-file>` (a dry run: `--family fake` instead of the two files) | exit 0 installed and authorized; 2 refused; 3 installed but the lock unproven; 4 the new release's first tick did not complete | agent |
| The governor starts by itself. | none: the scheduled task is registered by you | the governor's task exists and has restarted it at least once | owner |
| Gate before general delivery is passed. | none | you have recorded it | owner |

`<gov-root>` is the governor's own root: `C:\Dev\scratch\bvharness\gov` on this
workstation, or the folder `BVH_PATH_GOV` names when it is set. A release is only
written there — the installer refuses any other folder with `policy_refused` and
names the root. `--state-root` is the §1 state root, so the install and `init`
write one store and one init record. `--project` is refused by name before
anything is copied: the `kimi-code` family's first tick is built from the project's
config, and an install without it would copy the release and then roll back
(`argument_missing`, exit 2, nothing written). A fixture's governor — CI and the
smoke legs — adds `--family fake`, which builds the test stand-ins and needs no
transport or credential; never on a project.

**The two machine-local files the `kimi-code` family needs.** Without them the
row above installs and then exits 4: the release's first tick refuses with
`code.host needs a credential: the block names no credential_profile and no
code_credential reader`. Both files are JSON, both hold **names, never a
value** — the credential itself is printed by the command the file names, at the
moment it is used, from the machine's own vault.

* `--credentials <credentials-file>`: the profile's name and, for that name, the
  argv that prints each credential (the vault entry is named in that argv):

```json
{
  "profile": "acme-governor",
  "profiles": {
    "acme-governor": ["pwsh", "-NoProfile", "-File",
                      "C:/Tools/acme-credential.ps1", "gov-code-host"]
  }
}
```

* `--transports <transports-file>`: the `module:attr` names of this machine's
  transport functions — `code_transport`, and optionally `session_transport`;
  nothing else is accepted, and `tracker_transport` is refused by name (the
  tracker speaks the shipped Jira REST v3 transport):

```json
{
  "code_transport": "acme_hosts:code_from_profile"
}
```

* `--tracker <tracker-file>`: the tracker's own names — `tracker_site`,
  `tracker_account`, `tracker_credential_profile` (a profile from
  `--credentials`), `tracker_owner_account` (the owner's **accountId**, the only
  one a Done transition's condition is read against), and optionally
  `tracker_cloud_id`:

```json
{
  "tracker_site": "https://acme.atlassian.net",
  "tracker_account": "gov-bot@acme.example",
  "tracker_credential_profile": "acme-jira",
  "tracker_owner_account": "5b10ac8d82e05b22cc7d4ef5"
}
```

A dry run needs neither file: `--family fake` with the same row builds the test
stand-ins, and the first tick completes against them.

**The read-file the settings preflight judges.** `settings_preflight.py --input`
takes a recorded read of the platform — schema `bvh.settings-preflight/v1`, the
refs the config governs, one object per setting and the ref it was read on:

```json
{
  "schema": "bvh.settings-preflight/v1",
  "project_id": "acme-widgets",
  "refs": {"main": "refs/heads/main", "integration": [], "release": []},
  "read": {"refs/heads/main": [
    {"name": "no_direct_push", "state": "present", "value": "a pull request rule"},
    {"name": "owner_only_merge", "state": "present", "value": "an update rule"},
    {"name": "pr_only", "state": "present", "value": "the same pull request rule"},
    {"name": "required_checks", "state": "present", "value": "strict"},
    {"name": "no_force_push", "state": "present", "value": "a non-fast-forward rule"},
    {"name": "no_deletion", "state": "present", "value": "a deletion rule"},
    {"name": "governor_approval", "state": "present", "value": "the governor-bar check"}
  ]},
  "tracker": [
    {"name": "done_statuses", "state": "present", "value": "Done"},
    {"name": "transition_automations_off", "state": "present", "value": "none"},
    {"name": "smart_commits_off", "state": "present", "value": "none"},
    {"name": "owner_only:Done", "state": "present", "value": "the owner's account"}
  ],
  "not_wanted": [],
  "baseline": {}
}
```

Each row is `{"name", "state", "value"}`, the state one of `present`, `absent`,
`unknown`; `value` is the platform's own words, or null. Every mandatory setting
must appear: seven on `main`, and on the tracker `done_statuses`,
`transition_automations_off`, `smart_commits_off` and one `owner_only:<status>`
for each done status. Nothing in this build exports such a file yet, and no row
in the plan adds an exporter: the governor reads the platform itself on every
start and on the MRG-4 cadence
(`core/settings_preflight.py::refuse_or_run`) and records its own verdict, which
the doctor reads as `restriction_read`; the `--input` form is the recorded-read
form a fixture carries, and this example is the file it takes.

**The conformance row.** `--interface` is `CodeHost` or `TrackerAdapter` (the two
frozen interfaces in `core/interfaces.py`). `--adapter` is `<path.py>:<Class>`, a
class that constructs with no arguments and implements the interface; the suite
runs in `implemented` mode and counts a skip as a failure. The shipped
`core/tests/fakes/fake_tracker.py:FakeTracker` is one example. The two real hosts
are built from a transport rather than from no arguments, so they are not that
form: the same frozen suite runs them through the bar's own test
(`packages/arguspilot/tests/test_gov_bar_real.py`) over a recorded transport, and
that is the run a project's own host is judged by.

`doctor`'s exit code is the answer: 0 only when every row is `OK` — read, fresh,
of the shape it should have. `UNREADABLE`, `STALE`, `UNKNOWN` and `NOT_RECORDED`
each exit 1, and a `NOT_RECORDED` row names the module that owes it, so a figure
nobody records is a hole in the evidence and not a green tick. On a fresh store
`last_tick`, `backup`, `usage`, `tracker_read`, `restriction_read`,
`governor_restarts`, `code_host_429`, `anchor` and the nine probe channels read
`NOT_RECORDED`; `probes` fills the four local channels, and a channel it records
as `unknown` keeps the doctor at 1 and names itself. Five channels — a push, a
tracker transition, a spool write, a mutating verb, a prompt into a lane's session
— are exempt by name with their reason, "needs the test repository": they are
printed, never counted as clean.

The `chain anchor` row is written by the governor each tick (`gov/upkeep.py`) and
read by the doctor: it is `OK` when the governor's config names both `anchor_issue`
and `anchor_author`, `NOT_CONFIGURED` when one of them is missing — and that word
keeps the doctor's exit at 1, because a governor that posts no chain head is not
clean — and `NOT_RECORDED` before the first tick. So the doctor can be clean only
in a governor configured with both.

### The seven settings, on both hosts

`code.owner` is the account these reads compare against, so name it. Each setting
is read from the ref the config governs — `main`, each `integration/*` ref and
each `settings.release_refs` entry — and one that is absent, stated as not wanted,
unreadable after the retries, drifted since the last accepted read, or readable
with its outcome unshown refuses dispatch and names itself.

| setting | GitHub | Bitbucket |
|---|---|---|
| `no_direct_push` | A branch rule that requires a pull request, with no bypass but the owner. | A push restriction whose allowed users are empty or only `code.owner`. |
| `owner_only_merge` | An update rule whose only bypass is the owner. | A `restrict_merges` restriction naming exactly `code.owner`. |
| `pr_only` | The same pull-request rule. | Follows from the push restriction. |
| `required_checks` | Required status checks, strict or with an explicit list. | `require_passing_builds_to_merge`. |
| `no_force_push` | A `non_fast_forward` rule. | A `force` restriction. |
| `no_deletion` | A deletion rule. | A `delete` restriction. |
| `governor_approval` | A required check named `governor-bar`, the governor's own. | The governor's account listed as a required default reviewer. |

One more is read and reported beside them, never required: `required_approvals`
(GitHub's approving-review count, Bitbucket's `require_approvals_to_merge`). How
many approvals a rule asks for is the project's own business; the harness reads it
and records it.

The settings preflight reads a recorded read of the platform, not the platform:
the file names every ref it read and what each setting says, and the command
judges it. A setting that drifted also prints the two owner acts that could cover
it — a cover for this run, or an accept that makes the new value the baseline.

### What this build adapts

The tracker adapter is `jira`; a config naming another kind is refused at start by
name. The code hosts are `bitbucket` and `github`. Tracker and code-host
credentials are profile names in the family block, never values: the profile's
argv prints the credential at the moment of the call, and nothing stores, logs or
prints it.

## 4. The deferred live rows

Each row closes on one observation from the first live sprint, and on nothing
else. A sprint without that observation leaves the row open and holds nothing
back.

| row | the observation that closes it |
|---|---|
| Config-only onboarding of a real target | `core/project_config.py` exits 0 on that project's config and `arguspilot init` exits 0, with no change to the harness's code. |
| Pinned skills in a worker's child home | One real dispatch whose child home holds `skills.pins.json` naming the role and each skill's hash, and the skill's invocation seen in that child's own log. The log is written by the child, so it detects the invocation and does not prove it. |
| The whole mission on that target | Your Done after a landed receipt, in this order: ticket, plan, code, verify, pull request, governor approval, your merge, the closure record with the A/B verdict, your Done — killed and resumed at a state you chose. |
| The fault boundaries at states you choose | A kill during a write, at a state you chose, resumed to the same ledger state with no duplicate remote write. |

## 5. The monitor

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
arguspilot doctor --state <state-root> | Out-File -Encoding utf8 <doctor-file>
arguspilot export-evidence --state <state-root> --out <export-file>
```

The export carries the status and the evidence rows with a sha256 over the whole
file, so a reading is bound to what was produced. The status it carries states
its own `read_at` and the snapshot it was read against. A per-lane line — the
session the governor has bound and the age of the last turn it saw — is what the
live sprint's monitor needs, and `status` carries it as `lanes`: one entry per
bound session with its lane, the last turn's time and its age (`null` before the
first turn). A lane whose last branch and last ticket state are both old is
UNKNOWN rather than healthy. A reading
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
the probe starts itself. The five remote channels — a push, a tracker transition,
a spool write, a mutating verb, a prompt into a lane's session — are recorded
`unknown` with the reason "needs the test repository": they are listed to you
before the sprint as "by instruction only", never printed as healthy.

## 5a. Three things train 8 added

**The dead-man.** `packages/arguspilot/gov/deadman.py` is the check that runs when
the governor does not: run it from a timer that is not the governor's own task, one
run reads the store's heartbeat and pages once when it is more than fifteen minutes
old.

```powershell
& "<release>/runtime/python.exe" -X pycache_prefix="<release>/.pycache-never-read" -B "<release>/packages/arguspilot/gov/deadman.py" --config "<release>/config.json"
```

Exit 0 is "the heartbeat is fresh, nothing to page"; a stale heartbeat is one page
on the off-machine channel and exit 0 with `"state": "paged"`. `--now` fixes the clock for a drill and takes **epoch seconds** (a date
string is not accepted); `--state` reads another state root than the config's.
The page itself goes through the outbound gate, so a project with no
`data_policy` gets a page with `"state": "not_delivered"` and the gate's own
reason — the dead-man runs and says it could not write.

**The owner's `PLAN` line.** When a run's plan digest moves while the run is open,
the tick pauses the lane and pages you with the exact line it takes:

```
PLAN <KEY> <digest>
```

One whole line on the ticket, written by the account `tracker.owner` names, and a
comment the governor wrote is never read as it. It is recorded as your ruling with
the platform's comment id as its source and ends the pause **for that digest only**
— a line naming yesterday's plan is refused by the plan watcher and the pause stays.

**The owner's `RULING` line.** A definitional question (one measurement, several
candidates) is paged with one line per candidate:

```
RULING <ruling id> <candidate>
```

One whole line decides that ruling through the register's own writer
(`definitional.decide_definitional`, which re-checks your source and the ruling's
stored measurement); a candidate the question never named decides nothing, and a
relayed or agent comment is data.

## 5b. What works, and how you see it

Every "works" in this file is one command and one answer. What only a live run can
show is listed as not yet shown.

| statement | the command | what it prints | shown |
|---|---|---|---|
| the config is valid and read as the harness reads it | `python core/project_config.py --config <config-file>` | the normalised config, exit 0 | yes, walked below |
| the store is created and records the config's sha256 | `arguspilot init --state <state-root> --config <config-file>` | `init.json` with a 64-hex digest | yes |
| a second init refuses | the same command again | `already_initialized`, exit 1 | yes |
| the doctor reads its rows | `arguspilot doctor --state <state-root>` | one JSON line with `clean`, `not_clean`, `exempt` | yes |
| the channels are probed | `arguspilot probes --state <state-root> --out <record-file>` | one row per channel with its `outcome` | yes |
| the hooks are set and the gesture refuses | `python core/hooks_check.py --repo <repo-root>` | `{"ok": true, ...}`, exit 0 | yes |
| the backup is taken and a restore drills | `arguspilot backup`, then `restore --replace` | `"state": "taken"`, `"outcome": "passed"` | yes |
| the governor ticks, posts its page and takes your word | the governor's own task, one tick | the tick record and the page comment | **not yet shown**: needs an installed, locked release and a platform |
| the dead-man pages you once | `python packages/arguspilot/gov/deadman.py --config <gov-config>` | `"state": "paged"` | **not yet shown**: needs the off-machine channel |
| the whole mission, your merge and your Done | none | — | **not yet shown** (the deferred live rows, section 4) |

## 6. Recovery

### Back up, restore, and accept the restore

A backup is a copy of the store taken by the backup API, with a record beside it
and a sha256 over the whole copy. Take one now, through the tick's own decision:

```powershell
arguspilot backup --state <state-root>
```

Exit 0 and `"state": "taken"`; the answer names the backup's id, its path under
`<state-root>/backups`, its sha256, its event count and the chain head it holds.
Exit 1 with `store_missing` when there is no store to copy.

A restore refuses while a governor holds the store, refuses a damaged backup
before touching anything (record, hash, chain, count and head), and refuses a
backup that has a non-empty write-ahead log beside it. Restoring over a store that
is there is your deliberate act, so it needs `--replace`:

```powershell
arguspilot restore --state <state-root> --backup <backup-file> --replace
```

Exit 0 and a drill record with `"outcome": "passed"`, and the store that was there
is kept beside the new one as `<db-file>.replaced-<stamp>` — nothing is deleted.
Without `--replace` on an existing store it exits 1 with `schema_refused` and says
so. `--drill-id` names the drill in your own records.

A restored store's chain head is posted by the governor, and a post that would
contradict the restored history waits for you. Accepting it writes one event:

```powershell
arguspilot accept-restore --state <state-root> --actor <your-account> --reason "<why>"
```

Exit 0 names the acceptance; with no withheld post it exits 1 with
`anchor_missing` and says to let the governor post first. Under one login the
actor cannot be proven, so the record says **stated, not proven**, and the
governor pages it once — that page is the honest limit, not a refusal.

### A governor that does not start

Run one tick by hand. Exit 0 is one completed tick; exit 2 is a refusal before the
first tick, and the JSON names the reason and the call that refused. A release
manifest present means the tick's own task line is the one that starts it, with
the safe-start flags the installer writes; a hand start without them is refused.

```powershell
& "<release>/runtime/python.exe" -X pycache_prefix="<release>/.pycache-never-read" -B "<release>/packages/arguspilot/gov/tick.py" --config "<release>/config.json" --once
```

| code | what it says | what you do |
|---|---|---|
| `argument_missing` | the production family is built from the project's config and none is named | give `adapters` the family block, with `project` as the file |
| `schema_refused` (the digest) | the project config is not the one accepted; both digests are printed | onboard that file again, then start |
| `schema_refused` (the store) | the store is missing | `arguspilot init` first |
| `schema_refused` (the manifest) | the release manifest cannot be read | `scripts/install.py --governor-release` |
| `adapter_unknown` | the config names a family this build does not have | `fake` or `kimi-code`, nothing else |
| `policy_refused` | a Python bytecode cache prefix is in force **with bytecode writing on** (the cache would land outside the lock), or the prefix it names holds files (bytecode planted there would be loaded) | start the tick with `-B` and a prefix nothing writes — the installed task does both (`-X pycache_prefix=<release>/.pycache-never-read -B`); clear `PYTHONPYCACHEPREFIX` otherwise |
| `schema_refused` | the store is missing, or the release manifest cannot be read | `arguspilot init` for the first; `scripts/install.py --governor-release` for the second |

A tracker kind other than `jira`, or a code host outside the bar's two, is
refused at start by name in the same way.

### A held lane

A pause and a resume are requests into the spool, and the governor is the only
thing that applies them. Both exit 0 with `"queued": true`, which means queued
and not done.

```powershell
arguspilot pause --state <state-root> --scope <lane-scope>
arguspilot resume --state <state-root> --scope <lane-scope>
```

A pause that will not clear is one of two things: no governor is running to apply
it, which `doctor` shows as the oldest spool request growing past five minutes
into `STALE`, or a hold the governor keeps — `doctor` counts the holds and the
governor's published board names each held lane with its reason. Leases are read
apart: this prints one line per live lease and a line starting `PAGE` for one that
is overdue, and exits 0 with no page row and 1 with one.

```powershell
python packages/arguspilot/run_lease.py status --db <db-file>
```

One more reader answers "what may happen next" for a session the ledger has
imported: exactly one action, or a named reason with no action. A store with no
imported session refuses, names the session and exits 1 with `policy_refused`.

```powershell
arguspilot next --state <state-root> --sid <sid> --tickets <ticket-key>
```

### An incident that blocks a lane

A scan or a withheld anchor opens an incident against a lane. Until it is closed
that lane does nothing: the governor refuses to start or wake it with
`lane_blocked` and the incident's id, the outbound gate refuses its writes the
same way, and the planner names `planner_blocked` instead of drafting. `doctor`
counts them in `open_incidents`.

You close one with one line on the ticket where the governor posted the page —
after that page, in a comment whose author is the account `tracker.owner` names,
and nothing else in the comment:

```
CLOSE <incident id>
```

`gov/owner_channel.py` reads it on the next tick and closes through the incident
store, with the platform's comment id as the source. Refused, and nothing closes:
a comment by any other account (recorded `relayed`), a line written before the
page, a line naming another incident, a second use of one comment, and a comment
that is not that one whole line (recorded `unclear`, and the governor answers with
the line it would take).

### An OUTCOME_UNKNOWN row

An outbound write whose return mark never arrived: it was sent, and nothing yet
says whether it landed. `doctor` counts them in `outcome_unknown`.

```powershell
arguspilot reconcile --state <state-root> --tickets <ticket-key>
```

It exits 0 and its `not_settled` answer says how many rows it left and why: the
board read settles no remote row. The governor's own lookup settles them every
tick. To settle one between ticks, record what the code host or the tracker
answered and give that file:

```powershell
arguspilot settle --state <state-root> --lookup <lookup-file>
```

The file is one JSON object with `"schema": "bvh.lookup/1"` and an `objects` map
from the write's key to one answer — `{"found": true, ...}`, `{"found": false}`
or `{"code": "<refusal>"}`. With no open row it exits 0 and says "nothing to
settle"; with an open row and no `--lookup` it exits 1 with `lookup_required` and
says the governor's own lookup is what settles it; with a lookup it settles what
the file proves and exits 1 while any row is still open.
