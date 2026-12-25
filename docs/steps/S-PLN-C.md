# S-PLN-C — the plan's home, its publish, and its watch (PLN-1, PLN-2, PLN-3, PLN-5)

Lane S-PLN-C of step S-PLN, sprint 2 (P4, P5, P7 of the draft), rewritten to
the lead's six rulings of 2026-12-24 after the review of `f4a2b18`. Builds on
`integration/s1` = `1c011f4`, merged with `step/S-PLN-A` and `step/S-PLN-B`.

| Package | Item | Module | Tests | Controls |
|---|---|---|---|---|
| P4 | PLN-1, PLN-2 | `core/plan_home.py` | `core/tests/test_plan_home.py` | `ctl-pln-1-plan-home` |
| P5 | PLN-3 | `core/plan_publish.py` | `core/tests/test_plan_publish.py` | `ctl-pln-3-plan-publish` |
| P7 | PLN-5 | `core/plan_watch.py` | `core/tests/test_plan_watch.py` | `ctl-pln-5-plan-watch`, `ctl-pln-5-plan-resume` |

The rulings also gave this lane one change in `core/ledger.py`
(`advance_plan(..., locator=None)`), with its test beside the ledger's own.

## The six rules, as the code keeps them

1. **Current plan by events (R1).** `plan_home.record_current()` writes one
   `plan_current` decision per fact — ticket, digest, locator, tracker version,
   author source, cause — in the same unit as the plan row;
   `plan_home.current()` reads the newest by `seq`. A repeat of the newest fact
   writes nothing; A, B, A writes three events and keeps two rows. Nothing
   reads a row's `rowid` or `created_at` to decide which plan a ticket has.
2. **No write over what you have not read (R2).** `publish()` takes
   `base_version` from the caller (the version of the read the plan was made
   on) and refuses a home whose version has moved (CONFLICT) or that holds
   another plan (CONFLICT — the harness never publishes over it). `drafted()`
   takes the same version, stores it with the draft event, and answers CONFLICT
   when the ledger's current plan has moved since or is the owner's. After the
   write the read-back is compared, accepted (`validate_delivery`) and made
   current only when it is still the version this publish made.
3. **One way out (R3).** `publish()` writes through
   `RemoteWriter.send(kind="plan_publish")`: the repo's lease, an intent row,
   the intent key = ticket, digest and base version, the look-up and the
   settling. No adapter `publish_plan` call exists beside it; a lost reply is
   settled from the look-up, not written twice.
4. **One dispatch gate (R4).** `dispatchable(conn, adapter, ticket)` reads the
   home fresh, requires the current event's digest **and** locator, and requires
   `Ledger.plan_digest` to approve the digest; an unknown author is refused,
   typed. It returns the digest the caller records in the run's start event —
   the call is written in `lanes/s1/S-PLN-C-seam.md` for S7a-B.
5. **The watch follows the run (R5).** `run_digest()` reads the digest the run
   started on from the run's own events; each different digest is recorded once
   per pause, with its cause; a pause whose event was lost is finished by the
   next tick; a revert is recorded once. `resume()` ends only a plan pause,
   only for a source the register knows as the owner's word, and sets the run's
   digest to the accepted one in the same unit as the state.
6. **The config decides (R6).** `publish()` validates the config through
   `project_config` only, builds the gate from the config's `data_policy` (never
   from a caller), requires the ticket in `data_policy.publish.targets` when the
   project names targets, and requires `publish.auto_publish_generated` or the
   owner's recorded go for a generated plan. The CLIs answer through the same
   function.

One view validator, `plan_home.view()`, reads every `PlanView` these modules
see: a number for a field, a text for a view, a half-filled view or no view is
`plan_unknown`; both fields empty is the planless answer. The planless answer
is an answer, not a refusal (the lead's ruling of 2026-12-24): `ADAPTER_REFUSED`
and `ADAPTER_UNKNOWN` mean "not known" and draft nothing.

## Acceptance rows this lane carries

| Row | Test |
|---|---|
| 1 existing plan, same digest | `test_plan_home.py::Read::test_an_owner_plan_is_consumed_with_its_own_digest` |
| 2 unpublished plan never dispatched | `test_plan_publish.py::Dispatch::test_a_plan_without_a_current_event_is_not_dispatchable`, `::test_a_drafted_plan_without_a_pass_is_not_dispatchable` |
| 3 edit race loses nothing | `test_plan_publish.py::Publish::test_a_home_that_moved_since_the_plan_was_made_is_conflict`, `::test_a_base_version_that_is_no_longer_the_home_is_conflict`, `::test_a_b_a_makes_a_current_again` |
| 9 material edit pauses, unrelated does not | `test_plan_watch.py::Pause::test_a_new_digest_pauses_and_a_label_edit_does_not`, `::test_the_home_adopting_a_new_plan_does_not_hide_the_change` |
| 13, 17 fail-closed blocks, permissive passes | `test_plan_publish.py::Config::test_fail_closed_blocks_a_key_shaped_plan`, `::test_a_permissive_policy_publishes_the_same_plan` |
| 22 the race observed, not claimed | `test_plan_watch.py::Pause::test_a_new_digest_pauses_and_a_label_edit_does_not` |

## Records this lane needs in `docs/controls/pending.json`

The merge turn adds them; this lane does not edit that file. The code sets are
the control-code walk's own output for the three modules.

| id | module | codes | acceptance test |
|---|---|---|---|
| `ctl-pln-plan-home` | `core/plan_home.py` | `plan_home_refused`, `plan_not_actionable`, `plan_unknown`, `argument_missing`, `schema_refused` | `test_plan_home.py::Read::test_an_unattributed_plan_is_refused_where_authors_are_named` |
| `ctl-pln-plan-publish` | `core/plan_publish.py` | `plan_publish_refused`, `key_lookup_missing`, `version_conflict`, `argument_missing`, `schema_refused` | `test_plan_publish.py::Dispatch::test_a_plan_without_a_current_event_is_not_dispatchable` |
| `ctl-pln-plan-watch` | `core/plan_watch.py` | `plan_watch_refused`, `plan_pause_owner_only`, `argument_missing`, `schema_refused` | `test_plan_watch.py::Resume::test_a_pause_ends_only_by_the_owners_act` |

## Not checked here

- A02's AUT-4 leg (the body inside the ticket's ruled scope, S6's diff) and its
  trusted-command leg: no P4 row asks for them.
- The dispatch that calls `dispatchable` is S7a-B's; this lane ships the call
  and the seam note, not the dispatch.
- A live tracker or code host: A's fakes only. The registry seeds drive
  `publish()`, `watch()` and `resume()` themselves over a store the seed
  builds with the shipped calls; a seed document names the home it reads
  (`_DocumentHome` in the two CLIs), which is the one seam a seed has.

## J1-J5: the Jira home (n4)

- **J1** `JiraTrackerAdapter.read_plan` computes the digest from the text that
  stands there, never the one a note states. A comment edited after its approval
  is a text nobody approved: it is not dispatched and nothing is published over
  it. An edited older comment changes nothing for the newest plan.
- **J2** one documented form of the plan's text (`jira_plan.document_text`):
  `\n` breaks only, exactly one at the end; a form feed or U+2028 is text. `publish`
  normalises what it digests and sends, the adapter's payload returns the same
  form, so a round trip gives the same digest and an approval stored under the
  old form (a text already ending in one break) keeps its meaning.
- **J3** the home's plan is the newest plan comment: a plan note of ours, or a
  comment whose text is an approved plan (an owner's hand-written one). The
  version is the count of plan candidates.
- **J4** `core/tests/test_plan_jira.py` drives the real adapter over
  `SceneTransport`: publish, second publish, A-B-A, a lost reply, a kill after
  the write, an edited comment, an owner's comment — each with its positive
  path, and the tick path over the same home.
- **J5** `our_digests`' body-hash leg is gone (the writer hashes the text with
  its key line, so a body's own hash never matched); the intent key's digest
  prefix is what `whose()` reads.
