# S-PLN-D: the assignment (PLN-4) and the settings preflight (CFG-2)

Lane S-PLN-D of step `S-PLN`, sprint 2: package **P6** (PLN-4, assignment and
managed mode) then **P8** (CFG-2, the settings preflight), in that order, on
branch `step/S-PLN-D` cut from `integration/s1` at `1c011f4` with
`step/S-PLN-A` and `step/S-PLN-B` merged in. The step's other six packages
belong to other lanes: the interface change, the fakes and the conformance entry
point are S-PLN-A's (P2) and the project config and readiness are S-PLN-B's
(P1, P3); the plan layer is P4, P5 and P7's. This lane owns `core/assignment.py`,
`core/settings_preflight.py`, their tests, their registry files and this
document.

The lead's rulings of 2026-12-24 on CFG-2 and MRG-4 shape P8 and are followed
here: release refs from the config, `main` carrying both sets, drift holding
against the last accepted read with a typed grant as the only exception, the
done-status convention on the tracker, and "a rule with no effect is absent".

## P6 — the assignment: one text, one field write, one use

`arguspilot.assignment/v1` over the ticket, the plan locator and digest, a
request id, a nonce, a run id, a lane and its times, signed. The text written to
the field carries all of it **and the signature**, so `parse()` rebuilds and
re-signs what it reads: a verifier needs the text, the key and what it expects,
nothing else (ruling A1).

  * **Minted over a binding that was read back** (A2): `mint()` takes the plan
    binding `plan_publish.dispatchable()` answers — digest *and* locator, both
    read from the plan home now — and refuses `policy_refused` when either is
    missing.
  * **Written over the version just read** (A5, the field-write ruling): read the
    field, `RemoteWriter.send(kind="field_write", key=<the assignment's own
    intent key>)`, then read it back; `confirmed` only when the text read is the
    text sent, and another value there is `landed and overwritten`, refused
    `version_conflict` with its name. An expired assignment is refused before
    anything is sent (A3), and a write that is not confirmed refuses
    `adapter_unknown` naming the intent — no settling of this module's own.
  * **Verified from the field, now** (A2): `verify(adapter, expected, key=...)`
    with `Expected(ticket, lane, run, plan locator, plan digest, now,
    not_before)` — nothing optional. It reads the field, parses the text, checks
    the signature, then the ticket, the lane, the run, the locator *and* the
    digest, then the times: `issued <= now < expires`, finite, and a clock before
    the ticket's newest ledger event is refused (A3). `not_before` is what the
    caller read from the ledger; the module needs no store to verify.
  * **Used once, ever** (A4): `use(ledger, conn, assignment, ...)` writes the
    `assignment used` event whose id comes from the nonce alone, in the caller's
    unit that starts the run; a second use is refused whatever project, run or
    request it names.

The signing key is an argument for the call: the governor reads it with `kvget`
(the name is S7a's to fix) and passes it; nothing here reads, stores or logs it.

**The control** drives all four: `python core/assignment.py --probe <ticket>
--tracker <file.py:Class> --lane <lane> --key <key>` mints, writes, verifies and
uses twice against one adapter. Its seed is an adapter that keeps another value
(`version_conflict`), its twin the shipped fake.

**Not shipped, and named so:** the plan's "the worker process gets no tracker
credential" leg is sprint 1's `delegate` (`create_isolated_home`,
`SecretInChildEnv`); PLN-4 labels it Detect. The report says PARTIAL there.

**The unmanaged verbs** are untouched: `runner.py`'s parser surface is a recorded
golden and neither it nor the delegate imports this module.

## P8 — the settings preflight, one setting and one reason

One public call, and it reads its own baseline (the lead's B3):

```python
report = settings_preflight.refuse_or_run(store, host, tracker, config,
                                          integration=("integration/s2",))
```

It refuses `policy_refused` naming the first refusal, or answers the report.

**What is mandatory** (CFG-2; the lead's rulings 2, 4, 5, B9):

| Where | Settings |
|---|---|
| `main` | `no_direct_push`, `owner_only_merge`, and the common set |
| `main`, each configured `integration/*`, each `settings.release_refs` entry | `pr_only`, `required_checks`, `no_force_push`, `no_deletion`, `governor_approval` |
| the tracker | `done_statuses`, one `owner_only:<status>` per name, `transition_automations_off`, `smart_commits_off` |

The platform's `done_statuses` must be exactly the config's
`tracker.statuses.done`, compared as a set; a difference is refused and named
(the lead's ticket ruling of 2026-12-24).

A setting stated `present` with nothing or with zero behind it (`required_checks:
""`, `required: 0`) is `absent`, not present. `done_statuses` is compared as a
set, so its order is not a change.

**The five reasons, counted apart** (R-S2-3): `absent`, `not_wanted`,
`unreadable`, `drifted`, `unknown`, each a field of each refusal and a count in
`counted`. A configured ref whose read fails is refused with its state `unknown`.

**The baseline** is kept per project, per ref and per setting (B1): a ref left
out of a run keeps its entry, and an entry moves only by an accepted read of that
very ref and setting. A refused run moves nothing. The ways out of a drift are
the setting's return to the baseline, a live typed owner grant naming that exact
value (`settings:<ref>:<setting>@<value>`, which covers the run and moves
nothing, so the refusal returns when the grant ends), or a second typed owner
act, an *accept* (`settings.accept:<ref>:<setting>@<value>`), which makes the new
value the baseline — for a loosening or a tightening alike. A first read exists
only when the store has no entry; an entry that cannot be read is refused.

**Reads and the record** (B4): the settings are read with no lock held, then one
short unit re-compares the baseline event and appends the verdict, so a second
writer is never blocked by a slow platform and a baseline that moved under the
run is `stale_revision`.

**Optional settings** are reported, never enforced: the project states one as not
wanted and the report carries that preference beside the state the platform
shows (still enforced reads `present`; R22). An optional setting no read states
is `unknown`.

**One thing this package cannot show** (ruling 5): that the governor's verdict is
really *needed* against the approval rule as a repo has it is S5's evidence. The
report says PARTIAL for that leg.

## Acceptance rows of the draft, and their tests

| Row | Test |
|---|---|
| 2 (the PLN-3 half of it) | `test_assignment.py::Mint::test_no_assignment_without_a_verified_plan` |
| 4 | `test_assignment.py::Verify::test_a_forged_expired_or_replayed_assignment_is_refused`; `::Unmanaged::test_the_runner_verbs_are_unchanged` |
| 10 | `test_settings_preflight.py::Mandatory::test_absent`, `::test_a_stated_absent_setting_is_refused`, `::test_stated_not_wanted`, `::test_unreadable_after_retries`, `::test_a_configured_ref_no_read_answers_is_refused`; `::Drift::test_a_loosened_setting_refuses_and_stays_refused` |
| 11 | `test_settings_preflight.py::Optional::test_a_stated_not_wanted_setting_is_reported_and_the_project_runs` |
| 12 | `test_settings_preflight.py::Mandatory::test_a_configured_ref_no_read_answers_is_refused`; `::Tracker::test_the_trackers_conditions_are_read_and_named` |
| 14 | `test_settings_preflight.py::Refs::test_a_config_without_the_key_is_refused`, `::test_every_configured_ref_is_read`; `::Release::test_one_failed_read_does_not_stop_dispatch`, `::test_dispatch_returns_with_the_first_good_read` |
| 15 | rows 10-12 here; the "the verdict is necessary against the approval rule" leg is **S5**'s and is PARTIAL in the report |
| 16 (the P8 half) | `test_settings_preflight.py::Config::test_dispatch_to_an_invalid_config_is_refused` |
| 23 | rows 10-14 |

Rulings 3 and 4 add three tests of their own:
`Drift::test_a_typed_grant_covers_it_and_its_expiry_brings_the_refusal_back`,
`Drift::test_a_grant_does_not_cover_an_absent_setting` and
`Tracker::test_every_done_status_needs_its_own_restriction`.

The controls: `ctl-pln-4-assignment` and `ctl-cfg-2-settings-preflight`, each a
seed refused through the shipped entry point and a twin that passes it.

## Pending rows this lane needs (not this lane's file)

`docs/controls/pending.json` gains one row per module, with the codes each one can
raise, as the walk derives them: `core/assignment.py` (`argument_missing`,
`adapter_unknown`, `adapter_refused`, `policy_refused`, `schema_refused`,
`grant_missing`, `grant_expired`, `version_conflict`, `duplicate_event`) and
`core/settings_preflight.py` (`argument_missing`, `request_invalid`,
`schema_refused`, `policy_refused`, `adapter_unknown`). `test_control_codes` is
red on this branch on exactly those two lines until the merge turn adds them.
