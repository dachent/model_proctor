Copied from the reader's own lane file so the registry can hold its words. One machine path, and only that, is replaced by <the reader's own tree> and marked in place; no other text is changed.

# reread-J-a — the second hand, first half

Tree: my clone, detached at `origin/step/S3-train11` = `99b0dea5`, clean before and
after every run. Runner: `review/m83.sh`, one test method per process, its own
"Ran N / OK|FAILED" line read back; the file `git checkout --`-ed after each
mutation. Table: `judge/reread-J-a.py` (`python reread-J-a.py run <part>`). I did
not write these tests; nothing repaired, no registry change, no commit, no push.

**Taken (9 of the 17 that remain after the exclusions).** The list has 39 parts;
I left out the ones that hang on step/S3-N1 and GOV-5 as told — `MRG-1#1`,
`MRG-4#5`, `MRG-4#6`, `LED-4#1`…`LED-4#10` (nine), `CTL-3#1`, `CTL-5#1`,
`CTL-5#2`, `CTL-5#4`, `CTL-5#5`, `CTL-5#6`, `COU-4#1`, `PLN-3#1`, `GOV-5#4`,
`GOV-5#5` — which leaves **17**: `AB-1#5`, `AUT-7#5`, `CLO-4#1`, `GOV-7#1`,
`LED-6#1`, `STO-1#2`, `STO-1#3`, `STO-1#7`, `STO-1#8`, `STO-2#6`, `STO-3#2`,
`STO-4#1`, `STO-4#4`, `per-id table#1`, `per-id table#2`, `PLN-2#2`, `PLN-4#2`.
Half rounded up is **9**, and they are the first nine of that list, in list order:

`AB-1#5`, `AUT-7#5`, `CLO-4#1`, `GOV-7#1`, `LED-6#1`, `STO-1#2`, `STO-1#3`,
`STO-1#7`, `STO-1#8`.

Result: **8 AGREE, 1 REFUSE (STO-1#7, one half)**.

| part | plan's words | rule (mine) | mutation (mine, not the note's) | result, literally | verdict |
|---|---|---|---|---|---|
| AB-1#5 | a compare that finds the planted difference in one path and misses a second gives NOT_MEASURED | `core/sprint_ab.py:973-974` (the planted check's `planted_checked`) and `:979-982` (its verdict) | half 1 `planted_checked = bool(planted) and not any(path not in tried …)` → `bool(planted)`; half 2 the verdict `_stop(result, NOT_MEASURED, "planted_not_tried", …)` → `NO_OUTPUT_CHANGE` | half 1 `test_one_of_two_planted_paths_missed_is_not_measured` Ran 1 test in 5.693s \| **OK**; `test_a_comparison_blind_to_every_planted_path_is_not_measured` Ran 1 test in 5.848s \| **OK**. half 2 both Ran 1 test in 5.5s \| **FAILED** rc=1 | **AGREE** — the verdict half is held. Half 1 is a different sentence (a manifest path neither tried nor handled, `bool(planted)` already false for a partially blind arm); it stayed green and is not claimed |
| AUT-7#5 | proxy close against the verbatim rule refused | `packages/arguspilot/closure_record.py:766-800` (`_bind`: a receipt binds an item only by its own text; `ITEM_UNBOUND` names the owner's rule) | half 1 `candidates = by_item.get(canonical_text(text_one)) or []` → `or rows` (any receipt binds any item); half 2 the naming `% ("the owner's rule" if rule and rule in unbound` → `"an item"` | half 1 `Verbatim.test_a_proxy_receipt_for_the_owner_rule_item_is_refused` Ran 1 test in 0.390s \| **FAILED** rc=1; half 2 Ran 1 test in 1.330s \| **FAILED** rc=1 | **AGREE**, both halves |
| CLO-4#1 | reconcile flags drift in one tick | `packages/arguspilot/closure_drift.py:323-343` (`_judge`: the done-category comparisons) and `gov/tick.py` (the stage runs every tick) | half 1 `if state == HARNESS_WORD and word == HARNESS_WORD: return None` → `if True: return None`; half 2 `report.closure_drift = self._closure_drift(report)` → a constant empty body | half 1 `test_a_tracker_closed_word_beside_a_ledger_done_is_done_outside` Ran 1 test in 6.391s \| **FAILED** rc=1 (its sibling `…reopened_is_reported` Ran 1 test in 9.258s \| **OK** — that one is the `state == HARNESS_WORD` branch, a third carrier); half 2 `test_a_ticket_done_on_the_tracker_and_not_in_the_ledger_is_reported` Ran 1 test in 6.272s \| **FAILED** rc=1 | **AGREE** (flag and one tick, each red on its own carrier) |
| GOV-7#1 | red main opens lane in one tick | `packages/arguspilot/gov/dispatch.py:468-469` (the newest finished run per required check → `failed`) and `:476-490` (one ticket per head, `opened`) | half 1 `failed = sorted(…)` → `failed = []`; half 2 `body["opened"] = True` → `False` | half 1 `RedMain` Ran 4 tests in 5.142s \| **FAILED** rc=1; half 2 `RedMain` Ran 4 tests in 4.647s \| **FAILED** rc=1 | **AGREE**, both halves |
| LED-6#1 | mid-turn owner input captured and session count equals host log | `core/owner_coverage.py:246-252` (one entry per (id, digest) — a prompt and its appended message count once) and `:421` (`report.total = len(owner)`) | half 1 `owner.append(message)` → `pass` (no owner message captured); half 2 `key = (str(msg_id), digest)` → `(str(msg_id), digest, len(owner))` (the dedupe off) | half 1 `Count.test_the_count_is_the_logs_own_role_count` Ran 1 test in 0.050s \| **FAILED** rc=1; half 2 `Count.test_a_prompt_and_its_appended_message_count_once` Ran 1 test in 0.022s \| **FAILED** rc=1 | **AGREE**, both halves |
| STO-1#2 | the direct write is probed and recorded as refused or possible | `core/paths.py:411-439` (`probe_write`: the write is attempted, its result recorded) and `:403-408` (`_outcome_for`) | half 1 the write replaced by a fabricated `outcome="refused"` record (nothing attempted); half 2 `_outcome_for`'s `PermissionError → "refused"` → `"unknown"` | half 1 `test_every_root_recorded` Ran 1 test in 0.391s \| **FAILED** rc=1; half 2 `test_a_refused_write_is_recorded_as_refused` Ran 1 test in 0.667s \| **FAILED** rc=1 | **AGREE**, both halves |
| STO-1#3 | agent write into the governor runtime probed and recorded (R20, 3.1) | `core/paths.py:74-76` (`_ENSURED`/`_PROBED` — the `gov` root among them) and `:493-496` (`record["root"] = key`) | half 1 `"gov"` dropped from `_ENSURED`; half 2 `record["root"] = key` → `"x"` | half 1 `test_every_root_recorded` Ran 1 test in 0.377s \| **FAILED** rc=1; half 2 Ran 1 test in 0.570s \| **FAILED** rc=1 | **AGREE**, both halves |
| STO-1#7 | a control file (works), a locked file (refused) and a locked file with OWNER RIGHTS (refused); the report states what happened | `scripts/lock_release.py:398-405` (the owner-rights probe is taken) and `:402` (`set` only when a write was refused) | half 1 `record["owner_probe"] = (probe_write(owner_file) if …)` → the constant `not_attempted` record; half 2 `record["set"] = bool(record["acl_applied"] and refused)` → `bool(record["acl_applied"])` | half 1 `ThreeTries.test_the_three_tries_are_each_attempted_and_recorded` Ran 1 test in 10.013s \| **FAILED** rc=1; half 2 Ran 1 test in 6.840s \| **OK** rc=0 | **REFUSE** — the "each try attempted" half is held; the "`set` only when refused" half is not exercised on this runner: the deny ACE is not applied here (`acl_applied` False), so the test's own assertion `set == (probe.outcome == "refused")` is False on both sides and my mutation cannot move it. The test's elevated branch (`reason` says "elevated") is what ran, by the test's own design. A second hand on a non-elevated runner is what this half needs |
| STO-1#8 | the report states what happened each time | `core/paths.py:489-502` (one record per root) and `:429-434` (a successful write records `possible`) | half 1 `probe_roots` → `return records` (no entries); half 2 `record.update(outcome="possible", method="write+delete", …)` → `"refused"` | half 1 `test_every_root_recorded` Ran 1 test in 0.439s \| **FAILED** rc=1; half 2 `test_every_root_recorded` Ran 1 test in 0.421s \| **FAILED** rc=1 (`test_a_refused_write_is_recorded_as_refused` beside it Ran 1 test in 1.242s \| OK, which is right: that twin tests the refused branch) | **AGREE**, both halves |

## What is not settled here

- The second half of the list (`STO-2#6`, `STO-3#2`, `STO-4#1`, `STO-4#4`,
  `per-id table#1`, `per-id table#2`, `PLN-2#2`, `PLN-4#2`) is J-c's, by the
  half-the-rest rule; I did not touch it.
- `STO-1#7`'s `set` half is the one REFUSE: the reason is the runner, and it is
  stated in the row rather than papered over.
- Two mutations needed a second cut before the test moved (`AB-1#5`'s half 1 was
  a different sentence; `LED-6#1`'s half 2 first targeted `report.total`, which is
  downstream of the dedupe). Both are written in their rows.

Tree after the last run: clean (`git status --porcelain` empty), at `99b0dea5`.
The table is `judge/reread-J-a.py`; `python reread-J-a.py run <part>` re-runs any
line of it.

DONE
