# Independent second reading: second-c

One row per judgement: the id, the step, the reader's own words, and the registry part each placed test stands at. Written by the lane's script from the reader's table; anything of the machine it was read on is removed.

## Reading of CTL-3 S0, S5

- step: S0, S5
- verdict: AGREE
- words: `bar/bar_evaluator.py:400-402` is the only source of `paths_unruled` (`_ruled` over `_owner_ruling`: owner, directive/scope, verbatim, text hash): delete it and `test_bar_evaluator.py::Tier::test_a_t3_path_without_a_ruling_refuses` loses its only code, the four `test_gov_bar_final.py::Rulings` negatives lose theirs, and the two approvals flip; `test_an_unreadable_register_is_named` rides `bar_hook._rulings_reader`'s problem row. The tests insert the `rulings` rows directly (the columns `record_ruling` writes) and the tick reads them through the shipped `bar_hook`/`FakeHost`. Caveat: the evaluator checks the ruling's **text** names the path, not that the PR cites the ruling id; the S5 done-when's "a T3-path diff without a ruling gets no approval" matches, the plan's "owner ruling id" is satisfied by the row's `id`
- part: CTL-3#1

## Reading of LED-3 S2, S5

- step: S2, S5
- verdict: AGREE
- words: `core/receipt_store.py:594` `issue` → `_checked`: `TICKET_KEY.fullmatch` at :616 is the only producer of "one tracker key per receipt", so deleting it issues the 17-key/joined receipt (`counts` 0,0 vs 1,1) and `test_receipt_store.py::Shape::test_a_multi_ticket_receipt_is_refused` is red; the origin branch at :637-642 is the only `receipt_spool_supplied`/`receipt_origin_unknown`, and `test_pend_receipts_gate.py::Receipts` runs those through `receipt_store.py --scene` in a subprocess. The 17-key string is the attack, not a caller shortcut (the row says the case is module-only)
- part: LED-3#1
- part: LED-3#4

## Reading of AB-1 S11-inc, S10, S6

- step: S11-inc, S10, S6
- verdict: AGREE
- words: `done_ask.py:468-472` `_closing_verdict` refuses an empty `record.verdict_id` with "names no verdict", so deleting it lets the hand-made no-verdict record close and write the tracker (`test_done_ask.py::Verdict::test_a_done_without_a_verdict_or_a_waiver_is_refused` red); `closure_record.py:475-486` uses `closure_verdict.assess`, so the issuer refuses the no-verdict/INCOMPLETE record before it exists (`test_closure_record.py::Verdict`), and a waived FAIL issues with its waiver ids. The no-verdict record is store-written precisely because the issuer refuses it: defense in depth, with the issue-side test as the primary evidence
- part: AB-1#2
- part: AB-1#11

## Reading of AUT-1 S2, S6

- step: S2, S6
- verdict: AGREE
- words: `done_ask`'s close requires a grant whose scope is `grant_scope(ticket, record_hash)`: `world(grant=False)` gives `GRANT_MISSING`, no tracker write and state INTEGRATE, so removing the grant check closes; one grant lets TICKET close and the SECOND close is `GRANT_MISSING` without consuming it; `grant_register.require_grant`/`consume_grant` raise `GRANT_EXPIRED` on an expired grant and `GRANT_CONSUMED` on the second consume. The helper records/activates through `register.record_grant`/`activate_grant`, the shipped API
- part: AUT-1#1
- part: AUT-1#2

## Reading of AUT-7 S2, S6, S9

- step: S2, S6, S9
- verdict: AGREE
- words: `closure_record.issue` calls `verbatim_rule` (owner/verbatim check) and `acceptance_text(body, rule)`, binds a receipt to `VERBATIM_ITEM`, and hashes the notice's words appended (`"- " + GREEN + "\n" + RULE`): the proxy-receipt case is `ITEM_UNBOUND` naming the owner's rule with nothing written, and the hash mutant is the `Mutants` assertion; removing the rule from `acceptance_text`/the item list turns both red. The plan's measurement half is S9, outside this row's S6 claim
- part: AUT-7#6

## Reading of CLO-1 S6

- step: S6
- verdict: AGREE
- words: `closure_invalidate.check` compares the record's acceptance hash, landed commit and verdict through `is_current` and, on a change, answers legs `("withdrawn","paged","cleared")` and clears `store.current`; `done_ask` then refuses `RECORD_UNISSUED`, while the unreadable adapter is `DOUBT` (record kept, no page) and the close raises `ADAPTER_UNKNOWN`; the governor-down case finds the edit from the record's hash. Delete any of the three comparisons or the clear and `Amend`, `Doubt`, `Down` go red. The start check is the module / `closure_invalidate.py --scene` CLI (`Shipped`), not `gov/tick.py` — the row's hole 12 says so, and the gate still refuses the stale record
- part: CLO-1#3
- part: CLO-1#4

## Reading of CLO-3 S6

- step: S6
- verdict: AGREE
- words: `closure_residual.check`'s `owned` rule over findings (and remote writes, incidents, leases, restores) is the only producer of `residual_unowned`, so removing it makes `Unowned::test_an_unowned_residual_refuses_close` usable; `closure_invalidate.refuse` compares the store's open findings with the close request (`FINDING_MISSING` naming F-1, the twin naming it closes), and the unreadable store is `FINDINGS_UNREADABLE` with counts; deleting that comparison lets the close through and `Findings::test_a_finding_absent_from_the_close_request_refuses_close` is red. The store is the set, not the request, in that test (`open_finding` writes it before the close)
- part: CLO-3#1
- part: CLO-3#2

## Reading of CLO-4 S6, S0

- step: S6, S0
- verdict: DISAGREE
- words: see the DISAGREE above: the named tick tests assert `done_not_recorded` and `closed_not_on_tracker`; `done_outside_harness` is asserted only by `test_closure_drift.py::Drift::test_a_done_category_transition_made_outside_the_harness_is_flagged` at module level, not through the tick. The batch half is real: `done_ask._tickets`/`BATCH_REFUSED` makes two/twelve writes nothing, the one-ticket twin closes, and the ask's one-comment-per-key/hash is `Ask::test_one_ask_per_ticket_carries_its_record_hash`

## Reading of CLO-5 S6

- step: S6
- verdict: AGREE
- words: `closure_residual.check` reads the landed commit's runs: a red run is a `healed_check` residual, and only a **later** green of the same check on the same tree clears it (the `started_at`/check match), so an earlier green, another check's green, a null start or a claim on a green/not-run check leaves the residual with its named detail; removing the later-green comparison or the start/check match turns `Healed::test_a_later_green_run_on_the_same_tree_heals_it` (and the earlier-green/other-check/untimed cases) red. The `read_runs` reader is the boundary the shipped `done_ask.residual_source()` supplies
- part: CLO-5#1

