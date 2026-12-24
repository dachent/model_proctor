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

## P6 — the assignment is one keyed field write

`arguspilot.assignment/v1` over the ticket, the plan locator, the plan digest, a
nonce and an expiry, signed with the governor's key for the call. The three
properties the acceptance row names:

1. **One write of one field, through the one remote-write path.** The lead's
   ruling of 2026-12-24 makes `set_field` a remote write like any other
   (LED-4), so `assignment.write(writer, adapter, one)` goes through
   `core/remote_writes.py` with kind `field_write` under the assignment's own
   intent key `bvh:<assignment id>` (plan 4.3a item 7): the gate's scan, the
   intent row, the attempt mark and the lookup that settles a lost reply are the
   writer's, and this module keeps no settling code beside it. What it adds is
   the text, the key, and the refusal when the write is not `CONFIRMED` — an
   assignment in doubt is not on the ticket, so nothing is dispatched and
   nothing is repeated. A confirmed write whose object carries another content
   hash is refused `schema_refused` (D3: `Delivery.state` alone is never the
   answer).
2. **A replay is refused by the interface.** The id is one per
   (ticket, locator, digest, nonce), so a second mint under a spent nonce
   carries another body under the same key: the interface answers
   `DUPLICATE_EVENT`, which is also the frozen suite's own scenario
   (`a replayed field write is refused`). The same assignment written twice is
   the same object.
3. **A lost reply is settled by the writer.** `RemoteWriter.send` looks the
   intent's key up when the reply is lost: found and the same means it landed
   and nothing is repeated; a second value under a spent key is refused
   `REQUEST_ID_REUSED`; nothing that cannot be confirmed is sent again.

`verify()` refuses a forged body (`grant_missing`), an expired one
(`grant_expired`), one that is not on the ticket (`grant_missing`) and one whose
plan moved (`version_conflict`), and it verifies a minted one (the clean twin).
The record is one `decision` event for the assignment id.

**The entry point as it ships.** `python core/assignment.py --probe <ticket>
--tracker <file.py:Class>` writes one value under one key, again under the same
key, and a second value under that key: exit 0 only when one object exists, the
repeat returned it, and the second write was refused `duplicate_event`. Its
control's seed is an adapter that applies the replay (`policy_refused`), its twin
is the shipped fake, and one test runs it from a relative path with the default
clock.

**Not shipped, and named so:** the plan's "the worker process gets no tracker
credential" leg of PLN-4 is sprint 1's `create_isolated_home` and
`SecretInChildEnv` (`harnesses/kimi-code/delegate/delegate.py`), and this lane
does not wire them. The lane brief's P6 sentence does not carry that leg, and
the plan labels it Detect ("lanes share the agent profile", 3.1). The report says
PARTIAL there.

**The unmanaged verbs.** `runner.py`'s parser surface (its verb tuple and each
verb's flags, by the `if name` they sit behind) is a recorded golden
(`Unmanaged::test_the_runner_verbs_are_unchanged`), and neither `runner.py` nor
`delegate.py` imports `assignment`: managed mode is an addition beside the
unmanaged verbs, not a change to them.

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
