# S7a-A: the SessionHost adapter (P3) and liveness, retry, stop, dead-man (P4)

Lane S7a-A of the S7a step, packages P3 then P4 (draft rows P3 and P4), under
the lead's rulings of 2026-12-24 and the review of `c5846fd` (12 blockers, all
accepted). Paths are R-S2-4's: `packages/arguspilot/` in place of `core/`.

## What the lane ships

| File | What it is |
|---|---|
| `packages/arguspilot/host_api_table.py` + `host_api_table.json` | the one table of the calls used, made by the script from the host's own API description (Kimi Code Server API 2.10.2) and committed: method, concrete path, body keys, query, envelope `{code,msg,data,request_id}` with `ok_code` 0, `data` keys and whether the document or S3's receipt supplies them |
| `packages/arguspilot/session_host.py` | the adapter: `title_for`, `bind`, `reconcile`, `ensure`, `prompt`, `steer`, `abort`, `cancel`, `session`, `prompts`, `turns`, `list_sessions`, `rename`, `meta`, `bootstrap`, `wake`, `release`, `row`; `HTTPTransport` (one overall limit per call), `SlotGate`; the outcome model `done` / `not_done` / `unknown` |
| `packages/arguspilot/host_instances.py` | the one reader of the host's instance records (server_id, host, port, pid, started_at, heartbeat_at), the live one chosen as the host's selector does; the bearer read stripped from `server.token` |
| `packages/arguspilot/gov/liveness.py` | the five-minute flag, wrapper-versus-child completion (unknown without a child list), the artifact rule, resume-once, watch deadlines |
| `packages/arguspilot/gov/retry.py` | one classified retry in the same session; the status decides first, the words only where there is no status |
| `packages/arguspilot/gov/stop.py` | observe, abort each queued prompt by id, cancel children first, read back; quiet from a read that succeeded and no process left of any started tree; a stop goes on after a failure; suspended, joined, proven, resumed starts |
| `packages/arguspilot/gov/deadman.py` | the heartbeat reader, the 15-minute verdict, an UNKNOWN page, the page and its read-back by id |
| `packages/arguspilot/tests/fake_host.py` | a real loopback HTTP server serving the table, checking every request against it and answering in the envelope; the shipped transport talks to it in every adapter test |

No file outside these, the tests and this document is changed; `docs/baseline`
and `docs/controls/pending.json` are the merge turn's.

## The seam

`6ee176e` carries the table and the adapter's signatures, and
`lanes/s1/S7a-A-seam.md` is what S7a-B and S7a-C build on. The row's `lane` is
the full `sprint/lane`; the title is `">> "` plus it, made only by `title_for`;
nothing compares a part of a name. `create` states the model through
`agent_config.model`.

## Acceptance: row, test, and what is not met here

| Item | Test | Verdict |
|---|---|---|
| AC12 | `test_session_host.Bind::test_every_start_records_instance_session_and_name` | PASS |
| AC13 | `test_session_host.Titles::test_a_child_names_its_parent_by_id_and_title` | PASS |
| AC14 | `Bind::test_an_unknown_create_keeps_the_slot_and_creates_no_second_session`, `::test_a_second_bind_on_one_lease_adopts_and_creates_nothing`, `::test_two_sessions_on_one_lease_are_refused_not_adopted` | PASS |
| AC15 | `Bind::test_a_create_that_never_lands_is_unknown_and_holds_its_slot` | PASS (unknown keeps the slot; the lane's completion is S7a-B's read) |
| AC16 | `Guard::test_a_wrong_bearer_sends_nothing_and_leaks_nothing`, `::test_a_token_of_the_wrong_shape_is_refused_typed`, `::test_a_session_bound_to_another_instance_is_refused`, `Contract::test_the_deadline_is_one_limit_for_the_whole_call` | PASS |
| AC17, AC21 | `Race::test_two_children_one_slot_one_starts`, `Race::test_a_wake_takes_a_slot_first` | PASS |
| AC19 | `Outage::test_unreachable_is_unknown_and_the_return_needs_the_row` | PASS (unknown + page; the row guards the return) |
| AC22 | `Bind::test_a_second_bind_on_one_lease_adopts_and_creates_nothing`, `Row662` | PASS |
| AC23 | `Bootstrap::test_a_session_in_neither_list_is_named_even_without_a_lease` | PASS |
| AC29 | none | **NOT_DONE**: the S3 receipt re-run on the real host; no live call is allowed here |
| 662 SES-1 | `Row662::test_swallowed_prompt_and_deleted_session` | PARTIAL: its model sentence is P5's; the steer's arrival in the running turn is the host's own failure (S3 finding 2) and is not claimed |
| 667 SES-1 | `Row667::test_each_owner_sentence` | PARTIAL: wake-takes-slot is P2's, the stop is P4's; the steer sentence stays UNPROVEN on host 2.10.x (S3) |
| AC2 | `test_gov_stop.ReadBack::test_a_lane_and_a_started_process_leave_nothing` | PASS |
| 609 GOV-1 | `test_gov_deadman.Page::test_a_stale_governor_pages_and_restarts` | PASS on the fixture; delivery **NOT shown** until W1 (Q8), restart is P6's |
| 617 GOV-2 | `test_gov_liveness.Artifact::test_done_without_its_artifact_is_refused` | PASS |
| 621 GOV-2 | `test_gov_liveness.Counter::test_in_progress_without_progress_is_flagged_in_five_minutes` | PASS |
| 627 GOV-3 | `test_gov_retry.Retry::test_rq5_28_stops_after_one_retry` | PASS |
| 628 GOV-4 | `test_gov_stop.ReadBack::test_an_unreadable_session_is_never_quiet`, `::test_a_failed_cancel_does_not_abandon_the_rest`, `::test_a_confirmed_gone_session_counts_as_stopped`, `::test_a_failed_job_kill_is_never_quiet`, `::test_children_first_and_a_stranger_untouched` | PASS |
| 640 GOV-4 | `test_gov_stop.Job::test_a_started_tree_is_killed_and_breakaway_is_refused`, `::test_a_process_that_cannot_be_joined_is_ended_and_refused`, `::test_a_suspended_start_puts_the_child_in_the_job` | PASS |
| 657 GOV-2/4/5/6 | `test_gov_liveness.Row657::test_each_sentence_has_its_own_case` | PARTIAL: P1's, P2's and P3's sentences are named there |
| 689 R096 | `test_gov_retry.R096::test_a_classified_retry_and_a_kill_of_a_lane_turn_resume` | PASS |
| D1/D2/D3 | `Bind::test_an_unknown_create…`, `test_gov_liveness.Turn::test_a_wrapper_that_exits_while_its_child_runs_is_not_complete`, `Prompts::test_a_cancel_alone_leaves_the_queue_running` | PASS |

Every row that names a `session_host` or `gov/*` module is **PARTIAL until
P1/P2 wire a production caller**: nothing outside the tests imports these
modules yet, and the packages that will are S7a-B (dispatch, caps, stop, the
tick) and S7a-P1 (the tick and the page path).

## What the review found and what changed

Twelve blockers, all fixed in `6ee176e` and `53d2be0`: the host's own API and
envelope (not an invented table), quiet from a read plus job and tree, a stop
that goes on, no resend while the question is open, no second create on one
lease, no slot kept by a start that never reached the host, a wake that keeps
its slot while the outcome is unknown, a named difference even without a lease
id, a bearer that cannot reach an error, an UNKNOWN page, a status-first retry,
and PARTIAL rows where no production caller exists. The notes are done too: the
parent id is passed on, the guard reads the row, an empty instance file beside a
live one is skipped, `create` states the model, the stop waits before its
read-back, `complete` without a child list is unknown, and an unreadable
creation time is not alive.

Every point of the table above has its guard removed once and its test red on
the shipped path: 17 mutants, all red (`lanes/s1/S7a-A-mutants/p4-mutants-review1.txt`). The
half-last-line reader has no mutant of its own: the JSON loop tolerates a half
line by itself, so `half_line.split` is belt and braces there.

## Not done, not checked

- AC29 and the S3 receipt re-run: no live call here.
- The S3 receipt's own open line: `delivery: "steer"` makes a new turn on this
  host version, so "the steer reaches the running turn" stays UNPROVEN; the
  adapter sends what the host documents, and the seam note says so.
- The dead-man's delivery: the rule is the tracker's and is switched on in W1.
- The cap decision is P2's; the race tests use a one-slot gate as its stand-in.

## Review 3: H1 to H7

The request rule (H1) and the one validator (H2) are `session_host._call` and
`host_api_table.check`; the lane view (H3) is `lane_view` by three keys. H4 is
`gov/stop.py`'s `lives()` and the loop; H5 the transport's worker and the
shutdown beside the caller. H6 is **the slot table**, `session_host.SLOT_TABLE`
(it is also the code's data):

| state | event | state | slot | record |
|---|---|---|---|---|
| fresh | start | slot_taken | held | creating |
| fresh | lookup_found | adopted | own_or_new | created |
| fresh | lookup_failed | unknown | none | unknown |
| fresh | connection_refused | not_done | freed | not_created |
| slot_taken | create_done_readback_lost | unknown | held | unknown |
| slot_taken | create_refused | not_done | freed | not_created |
| slot_taken | create_unknown | unknown | held | unknown |
| unknown | lookup_found | adopted | own_or_new | created |
| unknown | lookup_failed | unknown | held | unknown |
| unknown | never_landed_after_settle | not_done | freed | record_closed |
| adopted | row_written | done | own_or_new | created |
| done | wake_unknown | unknown | held | unknown |
| unknown | restart_lookup_found | adopted | own_or_new | created |

The tests that carry the changed rules, by their names on this head: the
`Versions` class (V1 to V4), `test_host_facts.Drips` (H5, three drips),
`Review2::test_b3_a_process_with_no_readable_creation_time_is_never_quiet`
(H4, `stop()` itself), `SlotTable` (H6, the table's rows, the wake's look-up
first, the never-landed create, and the fixed-seed 1,000-step random walk) and
`Notes` + `BigEpoch` (H7). `docs/baseline` and `docs/controls/pending.json` stay
the merge turn's.

**UNKNOWN, stated:** the 2.11.0 description does not say what `submitted:false`
means beside a create that did land; the adapter reads it as UNKNOWN and settles
it only by the look-up (H2/V2). Nothing here guesses further.
