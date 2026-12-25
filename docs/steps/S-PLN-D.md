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
  * **Verified from the field, now** (A2, D5, D8): `verify(adapter, expected,
    key=...)` with `Expected(ticket, lane, run, plan locator, plan digest, now,
    not_before, minted_nonce)` — nothing optional, and no default. It reads the
    field, parses the text (16 KB at most; a signature that is not 64 lower-case
    hex and a text that nests too deeply are typed refusals), checks the
    signature, then the ticket, the lane, the run, the locator *and* the digest,
    then the times: `issued <= now < expires`, finite, and a clock before
    `not_before` is refused. `not_before` is `newest_event_at(store, ticket)` and
    `minted_nonce` is `newest_nonce(store, ticket, lane)`, two readers here that
    answer in the ledger's own spelling; `NO_EVENT` is the one named value for
    "there is none yet". A nonce that is not the newest minted one for the ticket
    and lane is an older assignment and is refused (D8).
  * **Minted once, and recorded** (D8): `mint()` writes an `assignment minted`
    event whose id comes from the nonce, so minting a spent nonce again is
    `duplicate_event` and the newest nonce is a ledger fact.
  * **Used once, ever** (A4, D3): `use(ledger, conn, verified, ...)` takes only
    the `Verified` that `verify()` made — its mark is one object this module holds
    and no caller can write — and the ticket, the run and the lane must be the
    ones being started; the expiry is checked again there. It writes the
    `assignment used` event whose id comes from the nonce alone, in the caller's
    unit that starts the run, so a second use is refused whatever project, run or
    request it names.

**The signing key** reaches the governor through `kvget` on its standard input,
or in memory, and never by argument, environment variable or file: a key on a
command line is readable by every local process and kept by shells and process
logs (D7). The name it has in the vault and who fetches it are S7a's to fix; this
module only ever holds it as a call argument and never reads, stores or logs it.

**The control** drives all four: `python core/assignment.py --probe <ticket>
--tracker <file.py:Class> --lane <lane>` mints, writes, verifies and uses twice
against one adapter, and makes its own key in the process (`secrets`), so the
control carries no secret at all. Its seed is an adapter that keeps another value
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

A counted setting stated `present` with **no text** behind it (`required_checks:
""`) is `absent`, not present; every other text — `required: 0`, `none` — is the
platform's own answer and is read as one (D9: guessing at free text was wrong
more often than right, so `absent` is the adapter's word for a rule with nothing
behind it). `done_statuses` is compared as a set, so its order is not a change.

**The five reasons, counted apart** (R-S2-3): `absent`, `not_wanted`,
`unreadable`, `drifted`, `unknown`, each a field of each refusal and a count in
`counted`. A configured ref whose read fails is refused with its state `unknown`.

**The baseline moves by exactly two ways** (D1): a setting that has **no
entry** gets one, in a run that is ok; and an owner's *accept* for exactly that
setting and value replaces its entry. Nothing else moves an entry — a setting
already in the baseline is either at its accepted value or drifted, a covered
drift is covered for that run alone, and a refused run moves nothing. A ref or a
setting not read this time keeps what it had (B1).

**A grant names the value by its digest** (D2): `scope_of()` is the one function,
and the scope text is `settings:<ref>:<setting>@<digest>` for a cover and
`settings.accept:<ref>:<setting>@<digest>` for an accept, where the digest is the
first sixteen hex digits of the sha-256 of the **normalised** value (a
`done_statuses` list as a sorted set). The value itself would make a scope the
register must refuse: it takes no control character, no non-ASCII character and
no double blank, so a status list over several lines could never be granted. The
refusal prints both exact scope texts, ready to copy, with the old value and the
new one.

**A first read exists only when the ledger holds no event of this kind for the
project** (D4). An entry whose baseline cannot be read is refused with its event
named; one owner act frees it — an accept whose scope is `baseline:<event id>`
starts a new baseline — so nothing is stuck for ever.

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
