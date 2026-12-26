# WIRE-C — the `kimi-code` adapter family (sprint 2)

Owner: WIRE-C lane. Base: `step/S7b` (7d0d158) into `integration/s2`. One PR, when the
lead says so; the packages below land in this order, each with its own commit.

## What the step delivers

`gov/adapters.py` builds the production family from the project's own config
(`contracts/project-config.schema.json`, CFG-1) instead of refusing it:

| family | tracker | code host | session host |
|---|---|---|---|
| `fake` | the strict fake, or `tests/durable_tracker.py` behind `fake_tracker` | the strict fake, or `tests/durable_code_host.py` behind `fake_code_host` | S7a-A's fake host behind the real adapter |
| `kimi-code` | `jira_adapter.JiraTrackerAdapter` over the port's live calls (S6) | `bar.hosts.GitHubHost`/`BitbucketHost` over an HTTP transport (S5) | `session_host.SessionHost` over the host's own instance record and bearer (SES-1) |

- **From the config only.** `tracker.kind`, `tracker.blocks_link`, `tracker.statuses`,
  `code.host`, `code.repo`. The project's config is named by the family block's
  `project` (a file or the validated object); the installer writes that block when it
  is given a project (`install_release.write_config(..., project=...)`).
- **Refused at start, by name.** A `tracker.kind` other than `jira`; a `code.host`
  outside the bar's two; no `code.repo`; no HTTP transport for the code host; no
  credential; a profile with no command; an unreadable host bearer; a name that cannot
  be imported; a key the block does not read.
- **Credentials are names.** The tracker keeps `jira_plan`'s own admitted transport
  (`acli` and its sign-in unchanged; an injected transport only under
  `ARGUS_SELFTEST` with that module's token). The session host reads the bearer
  beside the instance record at use time. A code host's reader comes from the
  machine's `credential_profiles` — a name to an argv list that prints the
  credential, run per call, output held only for that call, stderr never repeated; a
  timeout, a non-zero exit, empty output or more than one line is a named refusal.
  Every named profile is resolved once at start and thrown away.
- **Statuses are the project's words.** `adapters.statuses()` is the one mapping
  (`workable`, `done`, `held`) from `tracker.statuses`; the tracker's finished filter
  is the project's `done` list; a status in no list is unknown and `core/readiness.py`
  holds that ticket with the same names from the same call (R1).
- **Writes** go through the gate and the remote-write intents as they already do: the
  tick wraps the raw pair (`gated_tracker` / `gated_code_host`), `gov/pages.py` writes
  through `RemoteWriter`, the session host's intents are its own. The builder returns
  the raw adapters, once, reused.

## Files

- `packages/arguspilot/gov/adapters.py` — the family (P1).
- `packages/arguspilot/gov/install_release.py` — `write_config`/`install_release` take
  `project` and write the block (P1).
- `packages/arguspilot/gov/tick.py` — one key, `fake_code_host`, in the optional list
  (P2; the lead's ruling of 2026-12-25, J4 in `test_gov_join.py`).
- `packages/arguspilot/tests/durable_code_host.py` — the mission lane's double. The
  family no longer reads it (`fake_code_host` left the config when E2E-A's
  platform double replaced it); the file stays while `mission_runner.py` imports
  it, and that is the E2E lane's to remove.
- `packages/arguspilot/jira_adapter.py` — `comment_body`, the exported builder
  `plan_body` already is for plans (P4, the lead's ruling on Q2).
- `packages/arguspilot/gov/http_transport.py` — the shipped transport: https only,
  the platform's certificate checked, no redirect followed, one time limit, a bounded
  answer; the code host's default when the block names none (P5).
- `packages/arguspilot/tests/test_gov_adapters_kimi_install.py` — the installed form
  (the shipped installer into a temp tree, then a first tick as a process) and the
  accepted hash (P5).
- `packages/arguspilot/gov/pages.py` — stores the adapter's bytes; a writer verdict
  other than CONFIRMED/LANDED is a refused page (P4).
- `packages/arguspilot/tests/kimi_fixtures.py` — the recordings and the invented
  project (P1).
- `packages/arguspilot/tests/test_gov_adapters_kimi.py` — build, refusals, answers,
  statuses, the `fake` family's file-backed host, the frozen suite on the tracker, and
  the writer+adapter page proofs (P1/P2/P4).
- `packages/arguspilot/tests/test_gov_adapters_kimi_tick.py` — a tick of its own, the
  lane start, one page over two ticks, and a kill inside the page write (P3).

## The join (sprint 2's wiring branches)

The family passes the project's merge owner (`code.owner`) to the host, so the
seven CFG-2 names read present on both real hosts and each one missing refuses;
`gov/wiring.py` reads the project through `adapters.read_project` (one read, the
accepted hash compared), so a config changed after the install refuses the start.

## P4 — the body a write is known by (audit, per kind)

The writer hashes `body_with_key(body, key)` (a field write hashes the value), and the
tracker reports the hash of the bytes that stand. Per kind, for `JiraTrackerAdapter`:

| kind | caller's body | posted bytes | same? |
|---|---|---|---|
| `comment` (ask, withdraw, invalidate page, done-ask page) | `jira_adapter.comment_note(...)` | note + key line | yes — already |
| `page` (`gov/pages.py`) | **was** the bare text; now the adapter's `comment_body` | note + key line | fixed here |
| `plan_publish` | `plan_home.written_body` → `adapter.plan_body` | plan note + text + key | yes — already |
| `status_write` (`transition_wrapper`) | `jira_adapter.transition_note(...)` | note + key | yes — already |
| `field_write` (`assignment`, `closure_record`) | the value | the value; the key lives in its note | yes — the lookup hashes the value |
| `anchor_post` | no producer in this tree | — | stated, nothing to repair |
| `approval`/`check` (code host) | not this adapter | — | out of scope |

Proof (`PageWrites` in `test_gov_adapters_kimi.py`), the real `RemoteWriter` and the
real adapter over the recording: landed → `CONFIRMED`, one comment, key line once;
reply lost after the post → settled by the lookup, `CONFIRMED`, one comment; another
text under our key → refused, nothing written, the row not confirmed.


## Acceptance items → tests

| item | test |
|---|---|
| the three real adapters from the project's config | `Build.test_the_project_config_builds_the_three_real_adapters` |
| one construction, reused | `Build.test_one_construction_is_reused_and_no_second_copy_is_made` |
| unknown kind/host refused by name | `Refusals.test_a_tracker_kind_with_no_adapter_is_refused_by_name`, `...code_host_outside_the_bar_s_two...` |
| credential as a name; missing/refused at start | `Refusals.test_a_missing_credential_is_refused_at_start`, `test_a_profile_named_with_no_command_is_refused_by_its_name`, `test_a_profile_s_command_that_fails...`, `test_a_profile_that_does_not_answer_within_its_time...`, `test_a_named_profile_is_run_at_start_and_again_at_each_call` |
| bearer absent | `Refusals.test_an_unreadable_bearer_is_refused_at_start` |
| the project's words | `Build.test_the_finished_filter_is_the_project_s_own_words`, `test_a_status_in_no_list_is_unknown_and_holds_that_ticket` |
| 401/403/404/429/unreadable named, never "no tickets" | `Answers.*` |
| the frozen suite on the tracker | `Suite.test_the_tracker_conforms_in_implemented_mode_with_no_skips` |
| a governor process: one ticket read, a lane started, a page written once | `test_gov_adapters_kimi_tick.Smoke.test_a_tick_runs_the_family_and_starts_a_lane`, `test_one_condition_is_one_page_over_two_ticks` |
| a kill during the write, settled by the real lookup | `Smoke.test_a_kill_during_the_page_write_is_settled_by_the_real_lookup` |
| the `fake` family's file-backed code host | `FakeFamily.test_a_fake_code_host_is_kept_in_a_file_beside_the_tracker` |
| the shipped transport | `Transport.*` |
| the installed form and the accepted hash | `test_gov_adapters_kimi_install`; `Binding.*` |
| the credential's life and its drop on a 401 | `Cache.*` |
| the session host's store and slot gate with the tick | `Slots.*` |
| a word in no list, held, one verdict per board | `Smoke.test_a_status_in_no_list_holds_the_ticket_and_is_named_once` |

## Known limits (see the lane report)

- The bar's `CodeHost` does not pass the frozen suite: no `contract_seed`, a tuple
  where the interface says a list, and argument checks after a platform read. That is
  `bar/hosts.py` (S5), and WIRE-D repairs it (the lead's ruling of 2026-12-25); the leg
  stays FAIL here until their branch is merged. The family wires the host as it stands.
- The gate forwards the frozen methods only, so `gov/pages.py` reads the adapter's
  `comment_body` from the adapter below the gate (`_inner`, the seam
  `remote_writes._watch` uses). A forwarding method on the gated adapter would be the
  cleaner place; `core/outbound_gate.py` is S-PLN-A's file.


# WIRE-C, package B: one working folder and branch per lane

`gov/lane_workspace.py` is the one maker: a worktree per lane under
`paths.get("wt")` (`<wt>/<repo>/<lane>`), branch `step/<lane>` at the base the
code host holds, a `worktree` lease counted against the `wt` cap, the intent
before the act and the folder read back after it. A start refuses by name when
the config names no `repo_checkout` (`order_no_folder`): no start without its own
folder, for every family. A refusal after the bind — the host shows another
folder, the order refuses once written — closes the session, gives the folder,
the slot and the lease back, and is the row.

## Host receipt: the session's workspace (2.11.0, 2026-12-26)

The lead read the live app with one empty test session:

| field | what the host answered |
|---|---|
| call | `POST /api/v1/sessions` with `title` and `workspace_root`, **no** `workspace_id` |
| envelope | `code` 0 |
| `workspace_id` | `wd_<folder name>_<12 hex>` (the folder's own name) |
| `cwd` | the `workspace_root` text, exactly as sent (forward slashes stay forward) |
| `GET /api/v1/sessions/{id}` | the same three (`workspace_id`, `cwd` = the text) |

The fake host and `tests/smoke/host_server.py` answer in that shape; a start
compares the folder with separators and case normalised (`os.path.normcase`), so
a root sent with forward slashes and the folder as the OS spells it are one
folder.

## B's acceptance, item → test

| item | test |
|---|---|
| a start places the lane in its own folder | `test_gov_lane_workspace.Start.test_a_start_places_the_lane_in_its_own_folder` |
| two lanes of one repo, two folders | `Start.test_two_lanes_of_one_repo_take_two_folders` |
| a committed lane starts again (base is an ancestor; uncommitted work named) | `Restart.test_a_committed_lane_reuses_its_folder_and_names_uncommitted_work` |
| a branch that survives a release is attached; ahead of the remote refused; a kill between branch and folder | `SecondRound.*` |
| killed before / after the worktree: reused once | `Kill.*` |
| the lease outlives the tick process and the 24 hours | `Lease.test_the_lease_outlives_the_process_and_the_day` |
| a full `wt` class, and no reading, refuse | `Caps.*` |
| dirty folder refused and kept; release only when pushed | `Release.*` |
| a host that shows another folder: closed, folder/slot/lease back | `Start.test_a_host_that_does_not_confirm_the_folder_refuses_the_start` |
| an order refused after the bind: closed and given back | `Start.test_an_order_refused_after_the_bind_closes_the_session_and_gives_back` |
| no checkout = no start, by name | `NoFolder.test_a_start_without_a_checkout_is_refused_by_name` |
| a folder with forward slashes confirms | `ForwardSlashes.test_a_folder_sent_with_forward_slashes_confirms` |

## The tick's stage order (the join's one decision, train 7)

The lanes that build stages each brought their own place in `gov/tick.py`'s
`_tick`. The join keeps **one** order, written here once; a later lane adds its
stage to this list rather than choosing a new place.

| # | stage | why here |
|---|---|---|
| 1 | store, host, drain, release, spool | the tick's own opening; a changed release stops every later stage's work from starting |
| 2 | **the landed-tree record** (`at_receipts.stage`) | it reads each target's base head and its runs; the holds and the item receipts read what it recorded, so it runs **before the holds** |
| 3 | stops, holds, cap, incidents | a hold and the cap decide whether anything may start this tick; they run after the landed tree is known and before any start |
| 4 | the owner channel (`owner_channel.stage`) | the owner's own act is read before any closing decision, so a close this tick can obey it |
| 5 | standing rules, turns, dispatch | a turn's own record decides the wake, and the dispatch answers it |
| 6 | planner, alarm, closure drift | reads over what the dispatch left |
| 7 | **receipts** (`receipts.stage`), then **item receipts** (`item_receipts.stage`) | the plan and lane receipts are judged first, then the items they cover |
| 8 | **bar** (`_bar`) | the bar's checks read the receipts above; receipts run **before the bar** |
| 9 | sweep, sessions, asks, backup, wal, anchor, figures, record | the tick's own bookkeeping and closing record |
| 10 | **closing** (CLOSING, when it lands) | **after the item receipts**: a close settles what the receipts recorded, never before them |

The two rules the lead named that the table enforces: **receipts before bar**
(row 7 before row 8), and **the landed-tree record before holds and item
receipts** (row 2 before rows 3 and 7). **The owner channel before closing**
(row 4 before row 10) and **closing after item receipts** (row 10 after row 7)
hold as the CLOSING lane lands.
