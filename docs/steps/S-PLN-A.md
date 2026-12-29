# S-PLN-A — TRK-2: the conformance suite, the frozen read surface, the fake

Sprint 2, build lane S-PLN-A. Basis: the S-PLN step plan (draft) package P2,
enlarged by the lead ruling **R-S2-1** (the one frozen change of sprint 2), by the
rulings of 2026-12-24 (paging, `read_plan`, `RunView`, `field_write` over a
version, the board, the ticket link, the settings patterns) and by review1 and
review2. The common rules are `briefs/s2-common.txt`; the branch `step/S-PLN-A` is
cut from `integration/s1` = `1c011f4`.

## What this lane delivers

### 1. The frozen interface change (lands first; the other lanes code against it)

`core/interfaces.py`:

| addition | why (plan row) |
|---|---|
| `TrackerAdapter.read_field(key, field) -> FieldView(value, version)` and `set_field(key, field, value, expected_version, intent_key) -> Delivery` | PLN-4: the field holds the value exactly over the version that was read; another version is `VERSION_CONFLICT` and nothing is written; the key lives in a note comment written after the field; one key spent on another write is `DUPLICATE_EVENT` |
| `TrackerAdapter.read_settings() -> List[SettingView]` | CFG-2 / MRG-4: the tracker conditions as the tracker states them — `done_statuses` (`present`, one status per line) and one `owner_only:<status>` `present` per named status, because one name for the whole done category hides a transition nobody restricted; a rule with no effect (zero approvals, an empty list) is `absent`, not `present` (lead rulings of 2026-12-24) |
| `CodeHost.read_settings(ref) -> List[SettingView]` | CFG-2 / MRG-4: one ref's branch restrictions, on `main`, `integration/*` and every configured `release/*` |
| `SettingView(name, state, value)`, `SETTING_STATES` | R22: `present` / `absent` / `unknown`, where `unknown` (readable, outcome not shown) is neither of the other two and refuses dispatch at CFG-2 |
| `read_plan` (text) | PLN-2: a home that was read and holds no plan is an **answer** — `PlanView(locator="", digest="", version=<the first publish's expected_version>, body=None)` — and every refusal means "not known" (no draft, no dispatch); an unknown ticket stays `ADAPTER_UNKNOWN`, a half-empty view is a refusal |
| `RunView.started_at: Optional[str] = None` | MRG-1: the host's own start time, UTC with `Z`; `None` is "the host does not say" and a consumer that needs an order refuses; two runs of one commit keep the host's order |
| `REMOTE_WRITE_KINDS` += `field_write`, `KIND_TABLE` row, `CONTROL_VERSION` 3 and 4 (the intent's expected version and value) | LED-4: a field write is a remote write; the tracker answers `Found(kind="field")` whose hash is the field's current value, and the listing (the note) decides; the intent table's closed `CHECK` is widened by a rebuild migration (create `_new`, copy, drop, rename, re-run the objects) — a v2 store is migrated by `upgrade_with_copy` with every row kept, or refused `upgrade_required` |
| `publish_plan` (text) | PLN-3: the tracker gives a published plan **its own locator**; an outbound `PlanView` may carry `locator=""` and the read-back still names one, so a published plan never reads as an empty home |

`core/contract_suite.py` (the shared suite, so every adapter is checked the same
way): the new refusal cases and success calls, and seven TrackerAdapter scenarios
(the whole board offered and nothing judged, a cycle offered as it is,
dependencies one way and an unreadable link not free, the conditions with their
state and the done statuses one by one, a planless home answered and a first
publish at its version, a replayed field write, the plan edit race) plus five on
CodeHost (branch restrictions with their state and a pattern's weakest, a run's
time and two runs' order, and the merge/PR scenarios the suite already had). The
seed contract gains the fixture declarations those rules need (`planless_key`,
`board_keys`/`open_keys`, `cycle_keys`, `blocked_pairs`,
`unreadable_link_key`, `tracker_settings`, `host_settings`, `host_patterns`,
`count_settings`, `field_name`, `unwritable_field`, `second_ticket_key`,
`run_ids`/`run_commit`); a scenario that needs one and does not find it
**fails**, never skips.

**Paging (lead ruling, 2026-12-24).** A selection is read with the query the
frozen signature already takes: `page` (from 1) and `page_size`, one page per
call, and the reader goes on until a page comes back **empty**. A short page is
not the end, because a server may cap the size below what was asked; a repeated
page, a page whose keys were all read already, a key twice on one page, or
`MAX_PAGES` (20) reached is `pagination_unverified` and never an order, so no
"ready" is ever built from a part. `TrackerAdapter.list_ready`'s docstring in
`core/interfaces.py` states the convention (prose only: no signature moved, so
its freeze hash did not), the fake caps its page size at two so a reader that
stops at a short page loses the rest, and the tests hold one server that caps the
size and one adapter that ignores `page`.

`core/outbound_gate.py`: `set_field` is a gated write (every argument scanned,
the lane's incidents checked, the `data_policy` applied); `read_settings` is a read
and is passed through, on both proxies and on both interfaces.

One leak fixed in the same change: `core/state_schema.py::_open_readonly` left its
read-only connection open when the file is not a database. The freeze tool
reports **no table or vocabulary definition moved** for it
(`core/interface_freeze.py --check` names only the interface and suite
definitions this change moves), so it is a source-only edit and needs no schema
note. Each change of a gated definition has its own note under
`docs/baseline/interface-notes/` (the interfaces, the refusals, `SettingView`,
`FieldView`, `RunView`, the intent table, the remote-write vocabulary and
`suite:contract`, one note per change); `core/interface_freeze.py --check` names
the note count it accepts.

### 2. The fakes and the shipped entry point (TRK-2's P2 as the draft has it)

| file | what it is |
|---|---|
| `core/conformance.py` | the shipped entry point: `--interface <Name> --adapter <path>:<Attr>`, one JSON document, exit 0/1. Three refusals: `argument_missing`, `adapter_unknown`, `adapter_refused`; a **skip** is a failure, and an import-time `sys.exit` is `adapter_unknown` |
| `core/tests/fakes/fake_tracker.py` | the test-only `TrackerAdapter`: seven tickets (four open, three finished in a run longer than the page), a cyclic pair, an unreadable link, one value per ticket and field, conditions with one `unknown` |
| `core/tests/fakes/fake_code_host.py` | the test-only `CodeHost` as a platform behaves: branches with ancestry, a PR that follows its head ref, approvals bound to a head and shown in `pr_state`, a merge that moves its base and happens once, `compare` by ancestry, and restrictions for `main`, `integration/s1` and `release/1.0` plus a pattern's weakest |
| `core/tests/fakes/honest_tracker.py` | the second shipped double (review2 S6): opaque `etag-` tokens, a 300 ms late search and listing, its own page size — it passes the whole suite, so a later change cannot refuse a real platform |
| `core/tests/test_fake_adapters.py` | the fake passes the suite through `core/conformance.py`, and the entry point's three refusals |
| `core/tests/test_no_fake_import.py` | no product module imports the fakes (a static walk, with a self-check) |
| `docs/controls/registry/conformance.json` | `ctl-conformance-adapter-passes`: a refusing adapter is refused with its code, the shipped fake passes the same entry point |

`core/remote_writes.py` (this lane's part of LED-4): `KIND_TABLE`'s `field_write`
row (kind `field`, the note listing decides) and `status_write`'s (listing and the
ticket's state); `begin` stores the write's `expected_version` and `intended_value`
(migration 4), and a resend reads them from the row; a field write settles by
`read_field` first (LANDED / LANDED AND OVERWRITTEN / NOT_LANDED_CONFLICT), and a
write found landed without its note gets the note **once**, by the writer, in send
and in reconcile (`_ensure_note`).

### The numbered sentences (review2 S1)

`core/interfaces.py` numbers the sentences an adapter owes, and `SENTENCES` in
`core/contract_suite.py` maps each number to the one scenario that runs it;
`test_contract_suite.py::SentencesTest` compares the two lists both ways. Each
number's wrong adapter is named here, and each is a test in
`ReadinessSettingsAndReplayTest`.

| Number | The sentence | The wrong adapter that must be red |
|---|---|---|
| T1 | the adapter offers the board and judges nothing | `JudgesOpen` |
| T2 | the filter runs before the paging; no page before the last is empty | `PagesFirst` |
| T3 | one call is one page, and an empty page ends the read | `SamePage`, `Stale`, `Endless` |
| T4 | dependencies are the blockers; an unreadable link is not "free" | `Reversed`, `AnotherKey`, `Free` |
| T5 | the write's key lives in a note comment written after the field | `Applies` (no note, and writes twice) |
| T6 | `Found(kind="field").body_hash` is the hash of the current value | `KeyHashed` |
| T7 | the done category is named status by status | `HalfRestricted`, `OneName` |
| T8 | a pattern answers the weakest, and no effect is `absent` | `Strongest`, `ZeroPresent` |
| T9 | a run states its own time, parsed, or `None` | `Local`, `Nonsense`, `TwoTimes` |

## Each sentence of a method's text, its scenario, and its twins

What the suite does not hold is not in the text as a rule (review1's principle).
Each row: the sentence, the scenario that carries it, a broken adapter that must
fail it, and the honest ones that pass (the bench, the strict double, the fake).

| Sentence | Scenario | Broken twin (must be red) | Honest twin |
|---|---|---|---|
| `list_ready` offers every unfinished ticket of the selection, judging nothing | `every page of the board is offered, nothing judged` | `JudgesOpen` (drops a blocked ticket), `FirstPage` (loses a tail) | bench, strict, fake |
| the filter runs before the paging, so no page before the last is empty | same | `PagesFirst` (pages the raw selection; with a gap longer than the page an empty page appears mid-read and a finished ticket comes back) | same |
| a page repeats nothing and adds something | same | `SamePage` (ignores `page`), `Stale` (a page that adds nothing), `Endless` (never ends) | same |
| the board carries the state and the dependencies it read | same | `Bare` (loses the dependencies) | same |
| a fixture's gap of finished tickets is longer than the page | same | `NoGap` (a fixture the two readings answer alike) | the shipped fixtures |
| a cycle is offered as it is | `a cycle is offered as it is, not hidden` | `Hides` (drops a member) | same |
| dependencies are the blockers; an unreadable link is not "free" | `dependencies point one way, and an unreadable link is not free` | `Reversed`, `AnotherKey`, `Free` | same |
| a planless home is an answer; a first publish takes its version; a published plan names a locator and keeps its digest | `a planless home is answered, and a first publish uses its version` | `Refuses`, `NoLocator`, `Stale`, `AnyVersion` | same |
| an unknown ticket is `ADAPTER_UNKNOWN`, never an empty home | case `read_plan(PROJ-404)` | `EmptyHome` | same |
| a field write reads a version, holds the value, leaves its key in a note, hashes the value alone | `a replayed field write is refused` | `Applies`, `NoReadBack`, `AnotherReadBack`, `KeyHashed`, `NotWritten` | same |
| a status write reads its listing and the ticket's state before "absent" | `KIND_TABLE` sweep + `test_a_transition_that_landed_while_the_search_lags_is_sent_once` | the row back to `False`; the state branch removed | `StrictTracker` |
| the tracker conditions: `done_statuses` per name, one `owner_only:<status>` each | `the tracker conditions are read with their state` | `HalfRestricted`, `OneName`, `Short`, `Loose` | same |
| a ref's restrictions; a pattern's weakest; a rule with no effect is `absent` | `the branch restrictions are read with their state` | `ZeroPresent`, `Strongest`, `Silent` | same |
| a run states its time (UTC with `Z`, fractions allowed); the order is the host's | `a run states its time, and two runs keep their order` | `Local`, `Nonsense`, `TwoTimes` | `Fractions` |
| a skip is a failure; a file that exits on import is one typed refusal | the `conformance` CLI tests | `SkippingTracker`, `exits.py` | the shipped fake |

## The tests that carry the rows

| row (plan 5 / 5.1) | test | red without it |
|---|---|---|
| 5.1 R092, D3, D13 (TRK-2) — the fake passes the suite | `test_fake_adapters.py::Suite::test_the_fake_passes_every_case` | the fake answers permissively or lacks a method: `check_interface` fails on a success call or a scenario |
| TRK-1 the board and its paging (the suite's half) | `test_fake_adapters.py::Board` (4), `::Cycle`; `test_contract_suite.py::ReadinessSettingsAndReplayTest` (`FirstPage`, `SamePage`, `Stale`, `Endless`, `PagesFirst`, `NoGap`) | a reader that treats a short page as the end loses a key; a page repeated, a page with nothing new, a read that never ends, or a filter after the paging each fail |
| CFG-2's read surface (R22) | `test_fake_adapters.py::Settings::test_a_setting_whose_outcome_is_not_shown_reads_unknown`, `::test_a_ref_the_host_does_not_know_is_refused_not_unfettered` | the reference answers every ref, or reports `unknown` as `present` |
| PLN-4's field write (the suite's half) | `test_fake_adapters.py::FieldWrite` (5) | a spent key writes twice, a delivery without the value, another value, a note behind a refused write, an unwritable field answered as delivered |
| W2 the note is part of settling | `test_remote_writes.py::Round4Test::test_a_landed_field_write_without_its_note_gets_the_note_once`, `::test_a_kill_between_the_note_and_the_row_posts_no_second_note` | the writer posts no note, posts it twice, or posts one for a write that did not land |
| W5 a late find by the listing alone | `begin` answers `landed` and `send` settles; `claim` never calls it illegal | a late find read as `retry` and then `illegal_transition` |
| STO-6/STO-7 on the new write | `test_outbound_gate.py` sweeps (`TRACKER_WRITES` now includes `set_field`) | the proxy calls the inner adapter without `check_write`: the `set_field` subtests of the write sweep, the raw-text sweep and the argument sweep fail |
| the scenarios have teeth | `test_contract_suite.py::ReadinessSettingsAndReplayTest` (twenty-nine negative controls) | any of the rules is removed from a scenario |
| the entry point as it ships | `test_fake_adapters.py::Refusals::test_the_entry_point_runs_as_it_ships` (relative paths, the real clock, the shipped fake), `::test_every_failing_point_is_named_not_only_the_first`, `::test_the_cli_refuses_its_own_wrong_shape_with_a_code`, `::test_a_constructor_that_raises_is_one_refusal_without_a_traceback` | `conform` swallowing the result, or a wrong shape answered with a traceback or with exit 0 |
| the leak | `test_state_schema.py::VersionTest::test_a_file_that_is_not_a_database_leaves_no_connection_open` | the old `_open_readonly` leaves the handle open (the closed-check sees `file is not a database`) |
| LED-4 `field_write`, the migration both ways | `test_state_schema.py::FieldWriteMigrationTest` (3), `test_outbound_gate.py::FieldWriteThroughRemoteWriterTest` | the fixture's v2 store refuses a `field_write` row and the upgraded one takes it; with an empty migration the upgrade errors (the old `CHECK` stays); a lost reply makes a second object |
| PLN-3 the published plan keeps a locator | scenario `a planless home is answered…` (second publish never empties the locator) | the fake stores the outbound `locator=""` and the home reads as empty |
| CTL-1 on the entry point | `docs/controls/registry/conformance.json`, run by `core/seed_runner.py --all` | a seed that passes, or a twin that fails |

## What is not done here, and what the merge turn owes

- **`docs/controls/pending.json`.** `core/conformance.py` raises three codes of
  the closed list (`argument_missing`, `adapter_unknown`, `adapter_refused`) and
  `core/tests/test_control_codes.py` requires a pending row naming them for the
  module. That file is not this lane's, so the three rows are listed in the
  lane's report for the merge turn; until they land, that one test is red for
  this module and nothing else.
- **`docs/baseline/baseline.json`.** `scripts/count_tests.py --check` reports
  `core/tests: 3224 -> 3318`. The baseline is the merge turn's, by the count tool.
- **`docs/steps/S-PLN.md`** (the lead's step document, with the four open-point
  answers) is not this lane's file.
- The real Jira and Bitbucket legs of TRK-2 are **not CI** (the draft's row 20):
  they are a host receipt at S11f, and this step does not claim them.
- **A ruled limit (D1's neighbourhood):** a platform that silently turns a field
  back to its old value is written again at each new attempt — the writer cannot
  see a revert it has no version for.
- **W3, a ruled limit:** a platform whose version is the value's hash cannot see a
  value set back to the old one; with the note lost, a resend can overwrite that
  revert. Named in `TrackerAdapter.read_field`'s text and in the seam file.
