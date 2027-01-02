Copied from the reader's own lane file so the registry can hold its words. One machine path, and only that, is replaced by <the reader's own tree> and marked in place; no other text is changed.

# reread-J-b — second reader, second half (S3-train11, 99b0dea5)

Tree: `<the reader's own tree>`, detached at
`origin/step/S3-train11` = `99b0dea5`. I did not write these tests. Each row is
one part: I switched the rule off at its root myself, one mutation per half of
the sentence (the table is in `reread-J-b.py`; each run is one test method, one
process through `review/m83.sh`), read the "Ran N / OK or FAILED" line, and
restored the file (`git status` clean before the next half). No repair, no
registry change, no commit, no push.

**List: 39 parts. Left out as hanging on step/S3-N1: MRG-* (3), LED-4* (9),
CTL-3* (1), CTL-5* (5), COU-4* (1), PLN-3#1, GOV-5* (2) — 22 parts. Rest: 17.**
First half (9, rounded up, not mine): `AB-1#5`, `AUT-7#5`, `CLO-4#1`, `GOV-7#1`,
`LED-6#1`, `STO-1#2`, `STO-1#3`, `STO-1#7`, `STO-1#8`.

**My ids (the second half, 8, list order):** `STO-2#6`, `STO-3#2`, `STO-4#1`,
`STO-4#4`, `per-id table#1`, `per-id table#2`, `PLN-2#2`, `PLN-4#2`.

| # | part | plan's words | rule, file:line | mutation (one per half) | result literally | verdict |
|---|---|---|---|---|---|---|
| 1 | STO-2#6 | second remote-write lease refused | `core/lease_store.py:1275` (the scope clash), `core/state_schema.py:677` (the unique index) and `:1782,1790` (the two holder triggers) | a) clash check off **and** index keyed per row **and** both triggers' `WHEN` off; b) `_repo_scope`'s URL strip off | a) `test_a_second_holder_is_refused` `Ran 1 test in 0.312s` `FAILED (failures=8)`; b) same test `Ran 1 test in 0.242s` `FAILED (failures=1)` | **AGREE** — the refusal half has three producers (the code check, the unique index and both triggers), each alone and any two together still green; removing all three reddens. The normalisation half (`Example/Repo`, `https://…`, `.git`, trailing slash → one key) reddens alone. |
| 2 | STO-3#2 | the direct file write probed and recorded (R20, 3.1) (R9: overwrite …) | `core/paths.py:429-433` (the write's own record) and `:421-423` (`_outcome_for` on the write's failure) | a) both success records (write and write+delete) made `unknown`; b) a failed write recorded `possible` | a) `test_every_root_recorded` `Ran 1 test in 0.375s` `FAILED (failures=1)`; b) `test_a_refused_write_is_recorded_as_refused` `Ran 1 test in 0.775s` `FAILED (failures=1)` | **AGREE** — one mutation per half, both red. (The success record has two writes, the write and the write+delete; switching only the first is green because the unlink's update answers, so the half is both.) |
| 3 | STO-4#1 | synthetic key in host transcript -> incident, custody blocked | `core/incidents.py:798-799` (a hit opens an incident) and `:557-568` (`require_custody`: a blocked lane) | a) `if True: return None` — no incident on any hit; b) `except LaneBlocked: pass` — a blocked lane's custody allowed | a) `test_the_lane_holding_it_is_blocked` `Ran 1 test in 0.311s` `FAILED (failures=1)`; b) `test_custody_for_the_blocked_lane_is_refused` `Ran 1 test in 0.375s` `FAILED (failures=1)` | **AGREE** — both halves red on their own. |
| 4 | STO-4#4 | a ticket key in a log opens no incident, a seeded key blocks its lane and no other | `core/incidents.py:798-799` (a clean scan returns None) and `:540-541` (`lane_blocked` asks for the one lane) | a) a clean scan opens an incident (`rules=()`); b) `lane_blocked` ignores the lane (any incident blocks all) | a) `test_a_ticket_key_opens_no_incident` `Ran 1 test in 0.328s` `FAILED (failures=1)`; b) `test_a_sibling_lane_is_not_blocked` `Ran 1 test in 0.359s` `FAILED (failures=1)` | **AGREE** — both halves red on their own. |
| 5 | per-id table#1 | every #121 id has an AT | `core/traceability_report.py:1107-1110` (an id with no disposition is a named gap) and `:393` (the loader keeps every row) | a) the no-disposition message not appended; b) `out[one] = row` → `pass` | a) `test_an_id_with_no_disposition_is_reported_and_fails` `Ran 1 test in 0.489s` `FAILED (failures=1)`; b) `test_dispositions_cover_the_id_index_exactly_once` `Ran 1 test in 0.289s` `FAILED (failures=1)` | **AGREE** — both red. The covering half is the loader (the committed file itself is the data); dropping its row assignment is the root, and the "exactly once" node falls. |
| 6 | per-id table#2 | a committed gap is named and never counts as coverage (with the receipts) | `core/traceability_report.py:1161-1167` (a `gap` row is named) and `:399-400` (`receipt_standing`) | a) the gap row's message not appended; b) `receipt_standing` always `False, ""` | a) `test_a_committed_gap_is_named_and_never_counts_as_coverage` `Ran 1 test in 0.388s` `FAILED (failures=1)`; b) `test_the_four_former_gaps_are_receipts_void_until_one_is_valid` `Ran 1 test in 0.304s` `FAILED (failures=1)` | **AGREE** — both halves red. The third node (`test_a_deferral_drop_or_supersession_needs_its_source`) is a third rule of the same row and was not mutated. |
| 7 | PLN-2#2 | generated plan challenged and sent back once in S-E2Eb, on recorded council outputs | `packages/arguspilot/gov/planner.py:267-268` (the council's objections in the next brief) and `:369-374` (`_page`) | a) the objections block always says "first round"; b) `_page` returns None | a) `test_objections_make_a_second_draft_with_them_then_a_pass_is_dispatched` `Ran 1 test in 28.860s` `FAILED (failures=1)`; b) `test_not_converged_pages_once_with_the_findings_and_holds` `Ran 1 test in 15.002s` `OK` | **REFUSE** — the second half is green: with `planner._page` returning None the node still passes, because it asserts the `held` fact (code `planner_not_converged`, the finding text) and that nothing dispatches — it never reads a page. The clause's "pages once" has no assertion in the named node. The objections half is genuinely red. |
| 8 | PLN-4#2 | generated plan challenged and sent back once in S-E2Eb, on recorded council outputs | `packages/arguspilot/gov/mint.py:124-125` (the text binds the plan's digest) and `core/plan_publish.py:580` (`dispatchable`: the ledger's approval) | a) the mint binds `"0"*64`; b) `approved = True` | a) `test_the_governors_assignment_verifies_through_the_runner` `Ran 1 test in 12.371s` `FAILED (failures=1)`; b) `test_the_sent_back_plan_is_not_dispatched_and_the_revision_is` `Ran 1 test in 20.451s` `FAILED (failures=1)` | **AGREE** — both halves red; the mission node is the dispatch gate on a sent-back plan, and it refuses only on the ledger's approval. |

**Counts: 8 rows / 8 ids taken (STO-2#6, STO-3#2, STO-4#1, STO-4#4, per-id table#1,
per-id table#2, PLN-2#2, PLN-4#2). 7 AGREE, 1 REFUSE (PLN-2#2).**

Tree after the last half: `git status --porcelain` empty at `99b0dea5`. No repair,
no registry change, no commit, no push.

DONE
