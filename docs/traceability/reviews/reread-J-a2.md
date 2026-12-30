Copied from the reader's own lane file so the registry can hold its words. One machine path, and only that, is replaced by <the reader's own tree> and marked in place; no other text is changed.

# reread-J-a2 — the four named again at 66e9a267

Tree: my clone, detached at `origin/step/S3-train11` = `66e9a267`, clean before and
after every run. Runner `review/m83.sh`, one test method per process, its own
"Ran N / OK|FAILED" line read back; the file `git checkout --`-ed after each cut.
Table: `judge/reread-J-a2.py` (`python reread-J-a2.py run <part>`). My own cuts at
the rule's root; nothing repaired, no registry change, no commit, no push.

Result: **2 AGREE (STO-1#7, GOV-5#4), 2 REFUSE with one half each (PLN-2#2,
GOV-5#5).**

| part | plan's words | rule (mine) | my cut (one per half) | result, literally | verdict |
|---|---|---|---|---|---|
| STO-1#7 | a process tries to write a control file (works), a locked file (refused) and a locked file that also carries OWNER RIGHTS full control (refused); the report states what happened each time | `scripts/lock_release.py:398-402` (the owner-rights probe is taken; `set` only when a write was refused), nodes incl. the new `ThreeTries.test_an_applied_lock_that_does_not_refuse_is_not_set` | half 1 "each try attempted": `record["owner_probe"] = (probe_write(owner_file) if owner_file.is_file() else {not_attempted})` → the constant `not_attempted` record; half 2 "set only on a refusal": `record["set"] = bool(record["acl_applied"] and refused)` → `bool(record["acl_applied"])` | half 1 `test_the_three_tries_are_each_attempted_and_recorded` Ran 1 test in 6.332s \| **FAILED** rc=1; half 2 `test_an_applied_lock_that_does_not_refuse_is_not_set` Ran 1 test in 7.819s \| **FAILED** rc=1 | **AGREE**, both halves — the half I refused at 99b0dea5 now has its own two-sided node and it is red |
| PLN-2#2 | generated plan challenged and sent back once in S-E2Eb, on recorded council outputs (the node now reads the page: one page comment with the finding, the same page on the next tick) | `gov/planner.py:934-937` (the page text carries the open findings) for the first half; the second half's idempotence lives in `gov/planner.py:502-507` (the "done is done" guard), `gov/pages.py:297-299` (`posted(key)`) and `gov/pages.py:300-303` (the spill), with the condition's reuse at `:157-162` | half 1 "one page comment with the finding": `% ("; ".join(findings) or "none named")` → `% "none named"`; half 2 "the same page on the next tick": four cuts tried — the page key gains `("at", str(at))` (**green**, `at` is None both ticks), `open_condition`'s reuse check → `if False:` (**green**, the planner does not re-work the held request), the planner's done-guard → `if False:` (**green**, the page engine's `posted` still answers), `posted(conn, key)` → `None` (**green**, the spill and the open condition still answer) | half 1 `Others.test_not_converged_pages_once_with_the_findings_and_holds` Ran 1 test in 16.482s \| **FAILED** rc=1; half 2 the four cuts Ran 1 test each, 18.135s / 22.210s / 17.134s / 21.315s \| **OK** rc=0 each | **REFUSE** — the finding half is held; the "same page on the next tick" half is protected by at least four independent idempotence layers (the planner's done-guard, the open condition's key reuse, the page row's `posted` lookup, the spill file), and cutting them one at a time — four runs, two of them at the page engine — leaves the others holding. The named node cannot be made red by switching that half off at one root |
| GOV-5#4 | in-place seat change detected and recorded (refused only under a model-scoped profile, R20) | `packages/arguspilot/gov/seats.py:479-500` (`seats.change`: the record; `state = switch_refused if scoped else switch_detected`) | half 1 "detected and recorded": `if not expected or not observed or str(expected) == str(observed): return None` → `if True: return None` (no change ever recorded); half 2 "refused only when model-scoped": `state = "switch_refused" if scoped else "switch_detected"` → `state = "switch_detected"` (never refused) | half 1 `Shared.test_the_change_is_recorded_unproven_and_once` Ran 1 test in 12.399s \| **FAILED** rc=1; half 2 `ModelScoped.test_the_change_is_refused_and_recorded_once` Ran 1 test in 11.821s \| **FAILED** rc=1 | **AGREE**, both halves |
| GOV-5#5 | unreplayed seat change recorded UNPROVEN | `packages/arguspilot/gov/seats.py:493-494` (the record's `verdict` is `UNPROVEN`, `replay` `none`) and `:527-528` (`record_change`: the same change is not written twice) | half 1 "unreplayed → UNPROVEN": `"verdict": UNPROVEN, "replay": "none"` → `"verdict": "REPLAYED"`; half 2 "recorded once": `if _same_change(newest, record): return record` → `if False:` | half 1 `Shared.test_the_change_is_recorded_unproven_and_once` Ran 1 test in 11.636s \| **FAILED** rc=1; half 2 Ran 1 test in 14.902s \| **OK** rc=0 | **REFUSE** — the UNPROVEN half is held; the "once" half is not exercised as a dedupe: on the test's second tick the seat is not started again, so `record_change` is never reached a second time and the same-count stays 1 whatever the dedupe does. The node proves "one row", not "the dedupe refuses a second" |

## What is not settled here

- `PLN-2#2`'s second-tick half and `GOV-5#5`'s "once" half are the two REFUSEs; in
  both the reason is a layer the named node does not reach (idempotence spread over
  four carriers; a second start that never happens), stated here rather than read
  as a pass.
- The extra cuts in those two rows (`PLN-2#2`'s four, `GOV-5#5`'s dedupe) are in
  the table as `PLN-2#2/b`, `/b2`, `/b3` and `GOV-5#5/b`; each re-runs on its own.

Tree after the last run: clean (`git status --porcelain` empty), at `66e9a267`.

DONE
