# S-PLN-C — the plan's home, its publish, and its change (PLN-1, PLN-2, PLN-3, PLN-5)

Lane S-PLN-C of step S-PLN, sprint 2. Packages in order: P4, P5, P7 of
`S-PLN-plan-draft.md`. Builds on `integration/s1` = `1c011f4`, merged with
`step/S-PLN-A` (the frozen TRK-2/CFG-2 interface) and `step/S-PLN-B`
(CFG-1 config, TRK-1 readiness). This lane changes no frozen file.

## What each package ships

| Package | Item | Module | Tests | Registry |
|---|---|---|---|---|
| P4 | PLN-1, PLN-2 | `core/plan_home.py` | `core/tests/test_plan_home.py` | `ctl-pln-1-plan-home` |
| P5 | PLN-3 | `core/plan_publish.py` | `core/tests/test_plan_publish.py` | `ctl-pln-3-plan-publish` |
| P7 | PLN-5 | `core/plan_watch.py` | `core/tests/test_plan_watch.py` | `ctl-pln-5-plan-watch` |

Each module also carries a CLI (`--plan` / `--plan` / `--watch|--resume`) so
its control has a shipped entry point, a seeded violation and a clean twin, as
`core/control_registry.py` requires.

## The rules this lane had to settle, and why

1. **The plan's digest is the tracker's, never re-derived.** An owner-authored
   plan is used as-is (PLN-2), so the `plans.digest` recorded is the digest
   `PlanView.digest` states for the body the tracker holds. A body read back
   with CRLF is the discriminator: recomputing here — normalised or not —
   records a value the tracker never stated (test
   `Read::test_an_owner_plan_is_consumed_with_its_own_digest`). The one
   normalisation for CRLF and LF lives in `plan_home.digest_of`
   (`ledger.text_hash`) and is used only for a text whose digest the harness
   must mint (a draft) and for comparing two renderings of one plan on the
   publish read-back (`plan_home.same_text`).
2. **"No plan" is `ADAPTER_REFUSED`, not `ADAPTER_UNKNOWN`.** The frozen
   `read_plan` returns a `PlanView`, not an optional. A home that holds
   nothing says `ADAPTER_REFUSED` (or returns an empty `PlanView`); a tracker
   that cannot be read says `ADAPTER_UNKNOWN` and the ticket is refused
   UNKNOWN, never drafted over. This is the one interface reading P4 needs and
   it is named for S-PLN-A's fake and suite in `S-PLN-C-q.md`.
3. **F-A02 as the two states the draft proposes.** Content-unusable — no
   approved marker, or an open `BLOCKED_CLARIFICATION` line — is
   `plan_not_actionable`; technical — unreadable tracker, no locator, no
   digest — is `plan_unknown`. Neither is drafted and neither is dispatched.
   Not implemented from A02's closed list, and said so in the report: "the
   body inside the ticket's ruled scope" (AUT-4, S6's scope diff) and "every
   command and path it resolves from config" (a plan-text parse no acceptance
   row of P4 asks for).
4. **The record is written through `Ledger`, not `StateCommands.apply`.** The
   draft cites `state_commands.py:409`; the code has
   `Ledger.record_plan`/`advance_plan`/`append` and the plans/plan_rounds API
   in `core/ledger.py`. Readiness (P3) uses a `StateCommands` handler verb
   because its answer is driven by a spool request; P4/P5/P7 are called from
   the governor's tick and their record belongs in the caller's unit. The code
   wins, and the plans rows go through the ledger's own revision CAS.
5. **One publish, one row.** `plans` has `UNIQUE (ticket_key, digest)`, so a
   draft row moves to VERIFIED in place when the platform states the same
   digest, and a platform digest of its own supersedes the draft with a new
   row. The row's locator follows the plan to where it was published: an
   `UPDATE` of that one column inside `store.unit`, because `advance_plan`
   moves state and times, not the locator. That gap is named for the lead.
6. **A failed read does not pause, and a changed plan is not adopted.** Watch
   answers `unreadable` (the run goes on, the next tick reads again) rather
   than pausing at the first network fault or passing on a lie. A material
   change pauses the run and records it; it never replaces the published row —
   that takes a new publish (P5) and then the owner's resume.
7. **A pause ends only by the owner's act.** `resume` requires an owner source
   id (`plan_pause_owner_only`), and a resume that accepted nothing pauses
   again on the next tick. The watcher never resumes on its own.

## Acceptance rows this lane carries

| Row (step draft B) | Test |
|---|---|
| 1 — existing plan reaches RunProctor with the same digest | `test_plan_home.py::Read::test_an_owner_plan_is_consumed_with_its_own_digest` |
| 2 — unpublished plan never dispatched | `test_plan_publish.py::Dispatch::test_a_plan_without_a_read_back_is_not_dispatchable`, `::test_a_draft_row_is_not_a_published_plan` |
| 3 — edit race loses no content | `test_plan_publish.py::Race::test_a_publish_over_a_moved_version_loses_nothing`, `::test_an_adapter_that_ignores_the_version_is_caught_by_the_digest` |
| 9 — a material edit pauses, an unrelated edit does not | `test_plan_watch.py::Pause::test_a_new_digest_pauses_and_a_label_edit_does_not`, `::test_the_same_body_under_a_new_locator_pauses` |
| 13, 17 — fail-closed blocks, permissive passes | `test_plan_publish.py::Gate::test_fail_closed_blocks_and_permissive_passes` |
| 22 — the edit race observed, not claimed | `test_plan_watch.py::Pause::test_a_new_digest_pauses_and_a_label_edit_does_not` |

Row 2's second half ("mint falls back to the last `plans` row") is P6's
(`test_assignment.py::Mint::test_no_assignment_without_a_verified_plan`), and
P6 is not this lane.

## Records this lane needs in `docs/controls/pending.json`

The merge turn adds them; this lane does not edit that file.

| id | module | codes | acceptance test |
|---|---|---|---|
| `ctl-pln-plan-home` | `core/plan_home.py` | `plan_home_refused`, `plan_not_actionable`, `plan_unknown` | `core/tests/test_plan_home.py::Usable::test_an_unusable_plan_is_refused_not_dispatched` |
| `ctl-pln-plan-publish` | `core/plan_publish.py` | `plan_publish_refused` | `core/tests/test_plan_publish.py::Dispatch::test_a_plan_without_a_read_back_is_not_dispatchable` |
| `ctl-pln-plan-watch` | `core/plan_watch.py` | `plan_watch_refused`, `plan_pause_owner_only` | `core/tests/test_plan_watch.py::Resume::test_a_pause_ends_only_by_the_owners_act` |

## Not checked here

- The fake adapters of S-PLN-A were not on the branch; each test file carries
  a local fake and says so. P4's `ADAPTER_REFUSED` reading needs A's fake to
  answer the same way (`S-PLN-C-q.md`).
- A02's AUT-4 leg and the plan's trusted-command leg (item 3 above).
- No live tracker, no live code host: fixtures only.
