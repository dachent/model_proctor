# S7a-C — P5 (seats and the delegate worker) and P6 (install, lock, probes, alarm)

Step S7a of the harness v3 build, sprint 2, lane C. Packages in order: **P5**, then
**P6**. Built on `1c011f4` plus `step/S7a-A` (P3) and `step/S7a-B` (P1); the
step draft is `lanes/s1/S7a-plan-draft.md` with `briefs/sprint2-rulings.md` over
it. Paths follow R-S2-4: `packages/arguspilot/gov/`, `packages/arguspilot/tests/`,
and the one shipped installer entry point `scripts/install.py`.

## Files

| Package | Adds | Tests |
|---|---|---|
| P5 | `gov/seats.py` (seat table, per-leg preflight, inherited-token clearing, in-place switch), `gov/worker.py` (one worker through the delegate) | `tests/test_gov_seats.py`, `tests/test_gov_worker.py` |
| P6 | `gov/install_release.py` (export from a commit, manifest, lock, task definition, switch), `gov/probes.py` (local channels, the governor-stop record), `gov/alarm.py` (R4/R12 on fixture time), `scripts/install.py --governor-release` | `tests/test_gov_install.py`, `tests/test_gov_probes.py`, `tests/test_gov_alarm.py` |

## What each acceptance row rests on

| Row | Test | The guard |
|---|---|---|
| AC6 | `test_gov_seats.Orchestrator::test_a_dead_leg_or_an_unrecorded_model_fails` | a dead leg falls to the next route; the record names the model that will run; a pass with no model is refused; no roster is a refusal, not "alive" |
| AC7 | `test_gov_seats.Token::test_a_stale_inherited_token_is_cleared_first` | the profile reader raises if it is handed an inherited value; the record carries the order (`clear_inherited`, `profile`, `legs`) |
| AC8 | `test_gov_seats.Switch::test_an_in_place_switch_is_detected_and_scoped` | `refused` is the model-scoped profile's, never a shared one; both records land in the ledger |
| AC9 | `test_gov_seats.Switch::test_a_change_without_replay_is_unproven` | `verdict == UNPROVEN`, `replay == "none"`; a replay records `REPLAYED` |
| 5 row 616 | `test_gov_seats.Route::test_a_dead_route_fails_preflight` | dead route refused, its live twin passes |
| 5.1 row 642 | `test_gov_seats.Orchestrator::test_a_dead_leg_stale_token_switch_and_unproven_are_distinct` | the four sentences' outcome sets are pairwise disjoint |
| RUN-2 | `test_gov_worker.Launch` / `Refusals` / `Envelope` | the brief is a file, the env is an allowlist plus the injection, an unserved credential starts nothing, an unknown status is no reply |
| AC1 | `test_gov_alarm.Fixture::test_the_alarm_precedes_the_owner_timestamp` | fire time < owner line; a late twin must FAIL; a clean twin stays quiet |
| AC3 | `test_gov_probes.AgentStop::test_the_stop_is_recorded_and_the_task_restarts_it` | the stop is attempted on a child of the probe; the task definition's restart setting is in the record either way |
| AC24 | `test_gov_install.Lock::test_write_delete_and_rename_are_refused` | an unlocked twin reads not-locked; `locked` only on three refused attempts |
| AC25 | `test_gov_install.Release::test_a_changed_file_stops_and_another_revision_refuses` | dispatch stops and the page lands on the same tick; another revision refuses at start (PARTIAL: the dispatch stage is P2's, see `lanes/s1/S7a-C-q.md`) |
| AC28 | `test_gov_probes.Channel::test_each_channel_has_its_three_statements` | three statements per channel; `enforced` only on `refused`; an unknown channel is never enforced |
| export / switch / task | `test_gov_install.Export`, `Switch` | the commit, not the work tree; the switch waits for one completed tick and rolls back |

## The release: one order, one switch (review 1)

`gov/install_release.py` builds a release on a clean base and proves it before it
authorizes it, and `scripts/install.py --governor-release` is the one shipped
entry point (exit 0 installed/upgraded, 2 refused, 3 installed with an unproven
lock and nothing authorized, 4 the first tick did not complete and the previous
revision is authorized again):

1. export the **commit** into `<gov>/releases/<rev>.partial` (names from
   `git ls-tree`, hashes from the files that landed); a partial folder from a
   killed install is finished, a folder that is not the commit is refused;
2. copy the **runtime** (`runtime/python.exe`, `Lib`, `DLLs`, ...) and rename the
   partial folder to `<rev>`; write `config.json` (absolute paths, the adapter
   family) and `release-manifest.json` — so the manifest describes what is on disk;
3. **lock** it (`scripts/lock_release.py`) and prove it: a write, a delete and a
   rename of a real release file, each refused, **and the script's own two
   tries** — the login's write and the OWNER RIGHTS file's — both refused, or
   `set` is false and its reason names the try that was not; **only access denied
   (WinError 5)
   counts**, and a success is put back or the install refuses. The lock record —
   including the deny entries that existed before — is stored in
   `<gov>/locks/<rev>.json`, which `remove --state` reads;
4. compare the folder with its manifest again, then authorize (first install) or
   point (`previous` is only ever a released-and-locked revision);
5. an upgrade runs the definition's own command once; `confirm` keeps the switch
   only on a completed tick and checks the authorized revision is the one it
   confirms; two points in a row keep the revision that ran.

What a release costs here (P7, measured on this workstation, 3,160 files: 630 code
and 2,394 runtime): **77 s** end to end — export 5.6 s, compare with the commit
8.7 s, runtime copy 28.8 s (hashing while copying), the lock and its three
attempts the lock's own time, the compare after the lock 33.2 s (a full read of
everything the manifest names, which is the check itself), the folder walk for
extra files 10.1 s. Before P7 the same install took 155 s (the export and the
manifest each hashed the whole tree again). `Lib/test`, `Lib/idlelib`,
`Lib/tkinter`, `Lib/turtledemo` and `Lib/ensurepip` are left out of the copy: the
tick runs without them (the start test proves it). With the **real** lock the same install
takes 138 s and 158 s on a busy machine, of which **116 s and 132 s are the lock itself** (one
PowerShell pass over 3,160 targets plus the three attempts); the 77 s above is the install with a
proven lock whose ACL pass is stubbed, which is what the tests beside the one shipped-flag case
use. A real upgrade pays the lock again for the new release.

The **task definition** names `"<release>/runtime/python.exe" -B
"<release>/packages/arguspilot/gov/tick.py" --config "<release>/config.json"
--once` — absolute, quoted, no interpreter outside the lock — and is never
registered (S11f). A test starts exactly that command from a foreign folder with a
space in the path and gets one completed tick.

Known, reported to the lead: `gov/release.py`'s `inside` asks whether the entry's
own folder *is* the release root, so a nested release (every tree cut from a
commit) reports `inside: False` and `ok` false although every file was read and
none differs; and its `sha256_of` cannot open the runtime's deep paths without
the `\?\` spelling, which the installer's own comparison uses.

## When the host app has moved on by itself

`versions.lock.json` names `kimi_code`; that entry is the **host-capability gate**
(RUN-1): the session adapter's behaviour is bound to the host version, so S3's
receipt is void when it changes. The app updates itself, so this happens without
anyone here acting: on 2026-12-24 the lock named 2.10.1 and the machine ran
2.10.2, and the shipped preflight said `kimi_code: locked 2.10.1, observed 2.10.2`
and refused (exit 4).

The lock is now set to the version the shipped tool reads, and the control's seed
(`docs/controls/registry/core__preflight.json`) keeps the old version in its lock
and names the new one as observed — the seed *is* the "the host moved on" case,
and its twin matches. What the governor does when it moves on again, and what it
never does:

  * **the start is refused.** `gov/seats.py` checks the same lock before a seat is
    used (RUN-1 at session start); a component that does not match makes every leg
    dead, so the seat does not start and no prompt is sent.
  * **both versions are named.** The refusal reads
    `the host does not match its lock (kimi_code: locked 2.10.1, observed 2.10.2)`,
    and the record carries `locked` and `observed` apart.
  * **one page, by a stable key.** The refusal record carries
    `page: {reason: host_capability_moved, key: bvh:host-capability-<locked>-<observed>,
    once: true}`; the key is the pair of versions, so every tick of a moved-on host
    is one page and a new pair is one more. The page itself goes through the
    governor's one page path (`gov/pages.py`), which refuses a second comment for
    a key it already delivered.
  * **nothing accepts the new version by itself.** There is no code path that
    writes `versions.lock.json`; a new version arrives only as a reviewed commit,
    and until it does the governor is down and says why.

### It moved again: 2.10.2 to 2.11.0

On 2026-12-25 the app updated itself from 2.10.2 to 2.11.0 and the preflight
refused again. The measurement (lane S-LOCK) found no used call with a changed
route, method or body schema. The table had already been made from the 2.11.0
description (S7a-A), so regenerating it from the running host plus the 2.10.2
description reproduced the committed file; the answer changes it carries are
`meta`'s new `prompt_submit_ack` capability, `prompt`'s answer (the status enum
is now only `queued`, `submitted` is required, `aborted` is added, `turn_id` is
dropped), and `turns`' typed `prompt_ids`.

One request rule changed and broke the stop: 2.11.0 refuses a POST with an
empty body under a JSON content-type (`50001`), so the adapter's `abort`, which
sent no body, never reached the host and every queued prompt survived. `abort`
now sends `{}`; the fake refuses an empty JSON body the same way and answers an
abort of the running prompt as 2.11.0 does (`{"aborted": true}`, turn
`interrupted`), and the test is red before the repair and green after. S3's
`abort` difference sentence stays as the 2.10.1 fact: a started prompt answered
`aborted: false` there; on 2.11.0 it answers `{"aborted": true}` and its turn
reads `interrupted`, and an id that already ended answers 40402.

The stop line still has the shape S3 found: a bare `:cancel` stops the blocked
turn and its process tree but leaves the prompt queue to start a new turn, and
on 2.11.0 that queued turn ran to completion. `:abort` each queued prompt, then
`:cancel`, still ends quiet (measured), and the shipped adapter's cancel of a
running blocked turn reads `interrupted` with no helper left.

What a later self-update costs — this is the whole procedure, and it writes no
lock by itself:

1. Fetch the running host's `/openapi.json` and regenerate the table with the
   shipped script, passing the previous description so both versions are named:
   `python packages/arguspilot/host_api_table.py <new-host-api.json>
   packages/arguspilot/host_api_table.json <previous-host-api.json>`. Read the
   diff: only what the new version serves may change, and every S3 difference
   line stays unless a live measurement drops it.
2. Re-run the session spike against the running host — one parent, two
   children, one grandchild, one bystander, the model named at create — and
   compare each S3 acceptance line with the receipt. A line that is not
   measured is not a pass.
3. Drive `session_host` against the running host with a session of your own:
   `meta`, `create`, `bind`, `prompt`, `session`, `cancel`, `release`; a cancel
   of a running blocked turn must read `interrupted` and leave no helper; and
   aborting the running prompt must read `done`. Then drive the shipped
   `gov.stop.stop` with two queued marker prompts: every queued prompt gone,
   activity quiet and no marker at +305 s; a third prompt sent between its
   listing and its cancel must be seen by the read-back (not quiet is not
   done).
4. Only then move `versions.lock.json` and the `core__preflight` control seed
   (the old version locked, the new one observed, the twin on the new version)
   in one reviewed commit. Nothing here writes the lock.

The regeneration is one command and seconds; the spike is the cost — a blocked
turn, the queue/cancel observations and the five-minute marker wait put a full
run at roughly half an hour.

## Red proofs

`lanes/s1/S7a-C-red-p5.log` (ten mutations) and `lanes/s1/S7a-C-red-p6.log`
(eight mutations): each guard broken once, the guarded test named red. The scripts
are `lanes/s1/S7a-C-mutate-p5.py` and `-mutate-p6.py`.

## Known limits

- AC1 is measured on **S10's corpus** (`packages/arguspilot/replay_corpus/fixtures`,
  merged from `step/S10-C`): R4 fires at the first process arm (1795299374027)
  before the owner's cap question (1795299441759); R12 fires at the first agent
  spawn (1795367542939) before the owner's question (1795367813236). The run's own
  verdict is INCOMPLETE because the four recordings hold no clean twin for R4/R12;
  the clean twin and the late-alarm twin are invented, in the same shape, in the
  test.
- The model roster is supplied by the caller (STO-1 R9 / ruling Q3); P2's dispatch
  reads it through the shipped catalog and passes the ids.
- The governor-stop probe is the same login attempting `PROCESS_TERMINATE` on a
  process it started: under one login that is `possible`, and the record says so.
- The scheduled task is a definition; registering it is an owner act and no code
  path here does it.
- On this workstation a `git` process costs about two seconds and an ACL pass
  about eight, so `test_gov_install.py` takes ~110 s here; the same five `git`
  calls are sub-second on a clean runner, which I could not measure.
