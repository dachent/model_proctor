# S-PLN-B: the project config (CFG-1) and readiness (TRK-1)

Lane S-PLN-B of step `S-PLN`, sprint 2: package **P1** (CFG-1 config: schema,
validation, `data_policy`, tighten-only SOP) then **P3** (TRK-1 dependency graph
and readiness), in that order, on branch `step/S-PLN-B` cut from
`integration/s1` at `1c011f4`. The step's other six packages belong to other
lanes: the interface change and the fake are S-PLN-A's (P2), the plan layer is
P4-P7's and CFG-2 is P8's. This lane owns `core/project_config.py`,
`core/readiness.py`, their tests, their registry files, one validated publish key
in `core/scan_engine.py`, `contracts/project-config.schema.json` and this
document.

## The four open points of the #121 contract (R24)

Answered before P1's first commit, as the lead's ruling of 2026-12-24 accepts
them (`lanes/s1/sprint2-rulings.md`, section S-PLN). The test that keeps this
section honest is
`core/tests/test_project_config.py::Doc::test_the_four_open_points_have_an_answer`.

### A02 — what makes a plan "actionable"

A closed predicate, every clause of it required: (1) a recognised plan home with
a locator — the ticket itself (PLN-1, one home per project); (2) a digest that
reads back equal to the ledger's row (PLN-3); (3) the body inside the ticket's
ruled scope (AUT-4); (4) every command and path the plan names resolvable from
the project config, never typed into the plan; (5) no open
`BLOCKED_CLARIFICATION` marker; (6) the approval marker the port's
`is_approved_plan` recognises. "Unusable" is then two states and never one: a
**content** failure (no acceptance, contradicted by the ticket) is
`BLOCKED_CLARIFICATION` with a reason, and a **technical** failure (unreadable,
digest mismatch, tracker error) is UNKNOWN — a tracker outage is never reported
as a defective plan. P1 owns the config half of clause (4): a command the config
names is argv, not a string, so a plan can only name a command the config can
resolve. P4 owns the predicate itself.

### A06 — tracker-side concurrency

Optimistic concurrency on the tracker's own version: `publish_plan(..., 
expected_version)` returns `VERSION_CONFLICT` over a version that moved, which
the frozen interface already requires (`core/interfaces.py`,
`core/contract_suite.py`'s plan-version case); plus a digest re-read after the
write, so a platform that ignores the version is still caught. No lock, no
last-write-wins, and one settle window per adapter before a lost reply counts as
a lost write. An ETag is an adapter's private way of obtaining that version, not
a contract term. P5 publishes and P6 binds the digest; P1 only validates the
config the adapters are selected from.

### A11 — `auto_publish_generated` and its default

The field is `publish.auto_publish_generated` in CFG-1, **false when absent**.
When it is true the config must also name the credential profile that holds the
issue-edit scope (`publish.credential_profile`), because publishing is an act and
the plan's posture is fail-closed (STO-6, AB-1: validation refuses a loosening).
The true value is permission to publish what the governor generated; it never
overrides PLN-3's read-back. P1 validates both rules here; the read that acts on
them is P6's.

### A24 — dependency direction

One direction in the interface. The project's config declares which link means
"blocks" as `tracker.blocks_link`, default `is blocked by` (the provider's inward
link), and every adapter normalises into `TicketView.dependencies` = the keys
that must be complete before this one. A link an adapter cannot classify is not a
dependency and is reported; two links between one pair in opposite directions is
a T3 finding and refuses readiness. P1 validates and defaults the key name; P3
reads the normalised edges and takes the default from there.

## P1 — CFG-1: one config, one validator, one policy

Config files are JSON, versioned by `schema: "bvh.project-config/v1"`, read
through `core/gate_base.py` so an empty or unreadable file fails with counts
rather than reading as an empty project. The shape is
`contracts/project-config.schema.json`; `core/project_config.py::validate` is the
one validator and `load` is the one reader. Refusals are `interfaces.InterfaceRefused`
with an existing code — `schema_refused` for shape, `policy_refused` for the
policy — because no new code is added to `interfaces.CODES` (R-S2-3) and every
refusal is a row the merge turn adds to `docs/controls/pending.json`.

What it refuses, exactly:

| Refused | The rule | The test |
|---|---|---|
| a missing `project_id` | required, non-empty text | `Schema::test_a_config_without_a_project_id_is_refused` |
| two tracker providers | `tracker` is one object with one `kind`; a list, a second block or an unknown key under it refuses | `Tracker::test_two_providers_are_refused` |
| a command string where argv is required | `verification.trusted_commands` is a list of argv lists, each item a non-empty string, following `task_schema._require_str_list` | `Commands::test_a_command_string_is_not_argv` |
| a value that loosens a shipped default | see the floors below | `Loosen::test_a_weaker_timeout_is_refused` |
| an unreadable or invalid `data_policy` | through `interfaces.validate_data_policy`, which is `scan_engine.validate_policy` | `Policy::test_an_invalid_data_policy_is_refused` |
| a `data_policy` naming an unwired scan | the same call; `scanner_unwired` | `Policy::test_an_unwired_scan_is_refused` |
| a publish key of the wrong shape | the one publish key (`data_policy.publish`), see below | `Policy::test_a_publish_surface_key_is_validated` |
| a missing, wrong-typed or malformed `settings.release_refs` | the key is required; a list of ref names or patterns, empty allowed | `Settings::test_missing_release_refs_is_refused`, `::test_refs_that_are_not_a_list_are_refused` |

Tighten-only means the config may only narrow what the shipped modules ship. Each
floor is read from the module that owns it, never repeated as a literal:

| Setting | Shipped value | A config may |
|---|---|---|
| `verification.verify_timeout_s` | `timeout_stack.DEFAULT_VERIFY_TIMEOUT_S` (600) | raise it, never lower it |
| `verification.stagnation_threshold` | `decisions.STAGNATION_THRESHOLD` (3) | lower it, never raise it |
| `verification.max_dispatches` | `decisions.DEFAULT_MAX_DISPATCHES` (3) | lower it, never raise it |
| `verification.dispatch_timeout_s` + `grace_s` | `timeout_stack.stack_layers` / `validate_stack` | only values whose stack nests with `MIN_REPORT_MARGIN_S` |
| `verification.lanes` | `decisions.LANES` | a subset, never a lane the plan does not have |

`settings.release_refs` is the one key the CFG-2/MRG-4 ruling of 2026-12-24
(point 1) adds here: the release refs a project's settings are read on, as names
or patterns, **required** and allowed to be empty — a project that releases from
no extra branch states that. S-PLN-D reads the list from this config; a ref no
read answers is UNKNOWN and refuses dispatch. A ref with a space, or the same ref
twice, is refused: a pattern that matches nothing would leave a branch unread in
silence.

`data_policy` stays one field with one validator, and gains exactly one validated
key: `publish` (`surfaces` from the plan's own outbound-write list, `targets` as
destination names). That is where plan line 178 puts "what may be published and
where"; an unknown key is still `unknown_key`, and the key is validated in
`core/scan_engine.py` so a config and an outbound write cannot disagree. Absent
means nothing beyond what the scan already permits: no surface is opened by
omission.

## P3 — TRK-1: the board, judged

The adapter offers the **board**: every ticket of the selection that is not
finished, with its state and its links, the members of a cycle included. This
module alone judges it (lead ruling 2026-12-24, points 1-3, and the first
review's scenes):

- **ready** = the ticket's own state lets work begin or go on, *and* every
  blocker is complete. Everything else is in `blocked`, one entry per ticket,
  with the reason and the blocker named;
- a blocker on no page is read with `read_ticket`; one that cannot be read leaves
  its dependent `blocker_unknown`. **Complete** = the tracker says done and, where
  our ledger knows the blocker, its ledger state is DONE too (`not_landed`
  otherwise);
- a **cycle** blocks its members and whatever hangs on them, each named with the
  cycle, and the rest of the board stays ready — one event records it all;
- **EMPTY** is an honest empty board (exit 0); **BLOCKED** is work that exists and
  cannot start (exit 3), never `[]` that reads as "nothing to do" (D4);
- keys are compared exactly: a ticket whose links are unusable is `unreadable`,
  one whose own key is unusable stops the scan.

`scan()` is the read and nothing else: it runs outside every transaction, reads
until two reads in a row agree in keys, states and links (at most three; else
`board_moving`), then reads the off-board blockers. Any fault of the read — a
403, a timeout, a page that is not a page, paging that cannot be shown complete
— is BLOCKED with its page and reason, recorded. `judge()` is pure, and the
scan's digest is the hash of what was read.

The record is one `decision` event written through
`state_commands.StateCommands.apply` with a `StateRequest` for the module's own
handler verb `readiness_scan`: **the command carries the finished read**, the
handler re-derives its digest and refuses a mismatch, reads our ledger's ticket
states inside its own unit, and does no network work — so a second scan meets no
lock, which two processes prove. A24's `tracker.blocks_link` is read from the
config and a board in both directions between one pair is a cycle of two.

The adapter in this lane's tests is a local fake: S-PLN-A's `core/tests/fakes/`
is not on this branch, and the report says so.

## Files

| File | Package |
|---|---|
| `docs/steps/S-PLN-B.md` | this document |
| `core/project_config.py` | P1 |
| `contracts/project-config.schema.json` | P1 |
| `core/scan_engine.py` (one validated publish key) | P1 |
| `core/tests/test_project_config.py` | P1 |
| `docs/controls/registry/project_config.json` | P1 |
| `core/readiness.py` | P3 |
| `core/tests/test_readiness.py` | P3 |
| `docs/controls/registry/readiness.json` | P3 |

Not this lane's, and not touched: `docs/controls/pending.json` (the rows this
lane needs are listed in its report for the merge turn), `docs/baseline/*`,
`.github/workflows/ci.yml`, `core/state_schema.py`, and the three files of the
freeze — `core/interfaces.py`, `core/contract_suite.py` and
`core/outbound_gate.py` — which belong to S-PLN-A alone.

## Open points this lane does not close

- S-PLN-A's interface change (`set_field`, `read_settings`) and its fakes: P3
  codes against the frozen interface as it stands today and a local fake.
- Publishing a plan is P5's; `data_policy.publish` is validated here and read
  there.
- The rows `docs/controls/pending.json` needs for `core/project_config.py` and
  `core/readiness.py` are in the lane report.
