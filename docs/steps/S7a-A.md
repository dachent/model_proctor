# S7a-A: the SessionHost adapter (P3) and liveness, retry, stop, dead-man (P4)

Lane S7a-A of the S7a step, packages P3 then P4, per the step draft
(`lanes/s1/S7a-plan-draft.md`, rows P3 and P4) with the lead's rulings of
2026-12-24 (`briefs/sprint2-rulings.md`). Paths are R-S2-4's: `packages/arguspilot/`
in place of `core/`, tests in `packages/arguspilot/tests/`.

## What the lane ships, and where

| File | What it is |
|---|---|
| `packages/arguspilot/session_host.py` | the one adapter to the host's session API: the endpoint table of record, the records a caller codes against, create-and-bind, lost-reply reconciliation by lease id, prompts and steers by governor id, abort/cancel, activity and turns, the bootstrap handover |
| `packages/arguspilot/host_instances.py` | the one reader of the host's own instance files: pid plus creation time is alive, one retry on a failed read, no unreadable file reads as empty |
| `packages/arguspilot/gov/liveness.py` | progress and the five-minute flag, wrapper-versus-child completion, the artifact rule, the resume-once rule and watch deadlines |
| `packages/arguspilot/gov/retry.py` | one classified retry, in the same session; unclassified and permanent failures are not retried |
| `packages/arguspilot/gov/stop.py` | observe, abort each queued prompt, cancel children first, read back; the job helpers are `core/hooks_check.py`'s, shared |
| `packages/arguspilot/gov/deadman.py` | the heartbeat reader, the 15-minute verdict, the page and its read-back by id |
| `packages/arguspilot/tests/fake_host.py` | the fake host S7a-B codes against: the same table, its own copy of it, and the knobs a test needs (a lost reply, a late create, an outage, a swallowed prompt) |

No file outside these and this document is changed. `docs/controls/pending.json`
is the merge turn's (this lane needs no new row: the modules live under
`packages/`, which `core/tests/test_control_codes.py` does not walk, and every
code they raise is one of the closed list of `core/interfaces.py`).

## The first commit is the seam, and S7a-B builds on it

`5f57ca8` carries `session_host.py`, `host_instances.py`, `tests/fake_host.py`
and the first nine tests of `test_session_host.py`. The endpoint table
(`session_host.ENDPOINTS`) and the fake's own copy (`fake_host.SHAPES`) are
compared by `Contract::test_the_fake_host_and_the_adapter_carry_one_table`: a
changed shape on either side fails, which is the "contract test against a fake
host that fails on a changed endpoint shape" of the owner's row.

## Decisions this lane took, with the ruling that allowed it

- **Q1, no frozen change.** No protocol was added to `core/interfaces.py`. The
  adapter's protocol lives in `session_host.py`, and its refusals use existing
  codes: `adapter_unknown` for an unresolved create or an unreachable host,
  `check_refused` for a stale instance or a wrong bearer, `key_lookup_missing`
  for an instance or session the host does not have, `adapter_refused`,
  `request_invalid`, `policy_refused`, `lease_not_held`, `lease_invalid`,
  `receipt_incomplete`, `illegal_transition`.
- **Q3, one job helper.** `gov/stop.py` calls `core/hooks_check.py`'s
  `_join_job` / `_job_kill_tree`, the pair `core/definitional.py` already uses;
  no third copy. A stop names a `ProcessIdentity` only: an image name
  (`policy_refused`) and a bare number, which may be a reused pid or a Git Bash
  job number (`request_invalid`), reach no kill.
- **The dead-man's delivery is not shown.** Ruling Q8: the delivery rule is the
  tracker's own scheduled task and is switched on in W1. `gov/deadman.py` posts
  and reads its page back **on a fixture** and records `assured: False`; the
  page's `restart` is recorded as `scheduled_task`, and the restart itself is
  P6's (`scripts/install_governor.py`).
- **The delegate heartbeat is not imported.** The governor loads nothing from
  `harnesses/` (STO-1), and the dead-man's window (15 minutes) is not the
  delegate's 60 s; `gov/deadman.py` reads its own heartbeat with
  `core/half_line.py`, the one rule for a half last line.
- **The cap is P2's.** The adapter takes its slot through a gate
  (`session_host.SlotGate` calls the store's `acquire_slot`); the dynamic cap
  decision is `gov/caps.py`'s (P2). A last-slot race is proven with a one-slot
  gate in the tests, which is the cap's stand-in, not its second implementation.
- **A wake is a start.** `SessionHost.wake` takes a slot before its prompt
  (AC21); a refused wake gives it back.

## Acceptance: the row, its test, what is not covered

| Item | Test | Note |
|---|---|---|
| AC12 | `test_session_host.Bind::test_every_start_records_instance_session_and_name` | `read_back` is the host's own answer, and the test counts the read |
| AC13 | `test_session_host.Names::test_a_child_is_the_parent_name_prefixed` | |
| AC14 | `test_session_host.Recover::test_a_lost_create_reply_makes_no_second_session`, `::test_a_governor_stop_between_create_and_commit_reconciles_the_same_one` | the wait is observed before the second look-up |
| AC15 | `test_session_host.Recover::test_an_unresolved_create_holds_the_slot` | the store still holds the slot |
| AC16 | `test_session_host.Guard::test_a_stale_instance_or_wrong_bearer_sends_nothing` | no request is made, and no bearer is in the error, the row or the host's own text |
| AC17 | `test_session_host.Race::test_two_children_one_slot_one_starts` | |
| AC19 | `test_session_host.Outage::test_unreachable_refuses_and_rereads_on_return` | the page is recorded, and the prompt after the return goes to the new instance |
| AC21 | `test_session_host.Race::test_a_wake_and_a_create_one_slot_one_starts` | |
| AC22 | `test_session_host.Bootstrap::test_a_late_create_makes_no_second_session` | |
| AC23 | `test_session_host.Bootstrap::test_a_session_in_neither_list_is_named` | three differences, each named |
| AC29 | not in CI | S3's receipt re-run once through the adapter on the real host; **not run by this lane** (no live host call is allowed here), so it is NOT_DONE until the owner's host or S11f carries it |
| row 662 (SES-1) | `test_session_host.Row662::test_retry_swallowed_prompt_deleted_session_and_model` | the model sentence is P5's and is not claimed |
| row 667 (SES-1) | `test_session_host.Row667::test_each_owner_sentence` | wake-takes-slot is P2's, the stop is P4's |
| AC2 | `test_gov_stop.ReadBack::test_a_lane_and_a_started_process_leave_nothing` | the lane's helper and the job's child are dead; a bystander still runs |
| row 609 (GOV-1) | `test_gov_deadman.Page::test_a_stale_governor_pages_and_restarts` | delivery `read_back` on the fixture, `assured: False`; the restart is P6's |
| row 617 (GOV-2) | `test_gov_liveness.Artifact::test_done_without_its_artifact_is_refused` | |
| row 621 (GOV-2) | `test_gov_liveness.Counter::test_in_progress_without_progress_is_flagged_in_five_minutes` | 299.9 s no flag, 300 s a flag |
| row 627 (GOV-3) | `test_gov_retry.Retry::test_rq5_28_stops_after_one_retry` | |
| row 628 (GOV-4) | `test_gov_stop.Host::test_a_lane_and_its_child_are_quiet_and_a_bystander_runs` | the three observations are asserted before the cancel |
| row 640 (GOV-4) | `test_gov_stop.Job::test_a_started_tree_is_killed_and_breakaway_is_refused` | a real tree and a real job object; breakaway is refused by the job |
| row 657 (GOV-2/4/5/6) | `test_gov_liveness.Row657::test_each_sentence_has_its_own_case` | the sentences P1, P2, P3 and P5 own are named there, not claimed here |
| row 689 (R096) | `test_gov_retry.R096::test_a_classified_retry_and_a_kill_of_a_lane_turn_resume` | |
| D-table 1 | `test_session_host.Recover::test_a_lost_create_reply_makes_no_second_session` | the fake lands the first create late |
| D-table 3 | `test_gov_stop.ReadBack::test_a_queued_prompt_left_behind_fails_the_stop` | a cancel that leaves a queued prompt fails the stop |
| D-table 2 | `test_gov_liveness.Turn::test_a_wrapper_that_exits_while_its_child_runs_is_not_complete` | |

Proposed in the draft and not built here: `test_gov_liveness.Row657`'s P1/P2
cases, `test_gov_caps.*`, `test_gov_targets.*`, `test_gov_dispatch.*`,
`test_gov_holds.*` (P2), `test_gov_tick.*` (P1), `test_gov_seats.*` (P5).

## What each test fails on: the mutants

Each guard was broken once and the named test went red; the runs and their
output are in `lanes/s1/S7a-A-mutants/p3-mutants.txt` and `p4-mutants.txt`, 31
mutants, all red, the tree restored green after each. They cover: two sessions
on one lease, the bound instance, the caller's bearer, the published instance,
a child's name, the read-back, the slot before the start, a slot gate's
refusal, the lease inside the row's transaction, the lost prompt reply, the
re-created session, the handover difference, the stated wait, the retry of an
unreadable file, a reused pid, two live instances, the five-minute window, a
live child, the artifact, the resume-once, a seen watch, the second retry, an
unclassified failure, children-first order, the image name, the abort before
the cancel, a killed helper, the job kill, the dead-man window, an edited body,
and a half last line.
