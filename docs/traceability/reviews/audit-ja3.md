Registry numbering (a mapping line added when the registry read this file; no review word is changed): this file labels its rows one lower, so `CTL-2#0` is the registry's `CTL-2#1`; `PLN-1#1` is the registry's `PLN-1#2`.

# audit-ja3 — the last reading: the `named` parts S7b-1 wrote or re-pointed

Tree: my clone, detached at `origin/step/S3-train11` = `f379dc52`, clean before and
after every run; the cut applied, the named node run alone through `review/m83.sh`
(both PYTHON names unset), the file `git checkout --`-ed, tree checked. Table:
`judge/audit-ja3.py` (`python audit-ja3.py run <part>`). Rules of J-a-r17: the
plan's words, the SHIPPED carrier, my own cut there, red = holds.

**The list.** `docs/traceability/at-registry.json` at this head has 32 `named`
parts whose note carries an n59…n63 mark. **Left out (the second half, 15):** the
Done/closing parts after N8 — `AB-1#0`, `#1`, `#3`, `#4`, `#9`, `#10`, `#11`,
`#12`, `#13`, `#14`, `#16`, `CLO-1#1`, `CLO-1#2`, `CLO-1#3`, `CLO-3#1`.
**Passed to the lead (my own earlier approval, or the lead's own ruling):**
part `STO-1#2` (reread-J-a, r13), part `LED-4#0` (reread-J-a3, r15, as LED-4#1), part `AUT-4#1`
(audit-1, r12), `COU-4#1` (r15/r16 — the third bar case still has no node, as the
train's own n59 note says), `CTL-1#4` and `STO-4#0` (the lead ruled them partly:
the reviewer-written violations, S5 r16).

**Judged, 11:**

| part | plan's words | shipped carrier (mine) | my cut | result, literally | verdict |
|---|---|---|---|---|---|
| CFG-2#1 | "the governor's verdict is shown necessary against the approval rule as the repo has it, no count assumed (S5)" | `packages/arguspilot/bar/evidence.py:69-76` (`RuleRead.required_count`: the count is read from the platform's words, `None` when no setting states one) → the bar's `evaluate` | `if not one.value:\n    continue` → `return 1` (an unstated count becomes one) | `Rule.test_the_rule_is_read_not_assumed` Ran 1 test in 0.009s \| **FAILED** rc=1 | **HOLDS** |
| PUB-1a#1 | "R11: a script that mis-totals the control corpus (duplicates, contrary and unclassifiable rows) is not registered" | `packages/arguspilot/counts.py:204-208` (`read_corpus`: a corpus's own per-shape mark counts must equal `expected.json`) — the registration command a user runs | `if counted != expected[shape]:` → `if False:` | `Corpus.test_a_corpus_whose_rows_are_marked_wrongly_is_refused` Ran 1 test in 1.063s \| **FAILED** rc=1 | **HOLDS** — the node S7b-1 wrote for exactly this cut |
| PLN-1#1 | "generated plan challenged and sent back once in S-E2Eb, on recorded council outputs (R17" | `packages/arguspilot/gov/planner.py:963-966` (the redraft records the objections the next draft is made against) | `objections=findings or [verdict or action]))` → `objections=[]))` | `Redrafts.test_objections_make_a_second_draft_with_them_then_a_pass_is_dispatched` Ran 1 test in 27.770s \| **FAILED** rc=1 | **HOLDS** — the node reads the objections the second draft carries, which my r18 cut of the publish branch could not reach |
| LED-2#1 | "a failed schema change brings the old release back" | `core/state_schema.py:2548-2549` (`upgrade_with_copy` migrates a **copy**) | `copy = path.with_name(...)` → `copy = path` (migrate the original in place) | `SchemaChange.test_a_migration_that_writes_before_it_fails_leaves_the_old_file_untouched` Ran 1 test in 0.736s \| **OK** rc=0 | **TEST MISSING** — even the new write-then-fail scene is green with the migration running on the original: SQLite rolls the failed DDL back, so the copy is not observable through behaviour (the branch's own n61 answer 4 says the same). **Words left without a test:** "brings the old release back" as a copy/restore rule — nothing shows the old file would survive a migration that writes before it fails |
| CTL-2#0 | "empty and long-path input fail with count" | `core/gate_base.py:173-177` (`_read`: `check_path` before any I/O) — the gate's reader used by the shipped checks | `problem = check_path(source.path, is_windows=is_windows)` → `problem = None` (the wiring off) | `LongPath.test_a_long_path_through_the_reader_fails_with_its_counts` Ran 1 test in 0.045s \| **FAILED** rc=1 | **HOLDS** — the node n63 wrote at the reader, not only at `check_path` |
| AUT-7#1 | "self-comparing measurement refused" | `core/definitional.py:588-605` (the same parameters under another candidate's name must answer the same, `CROSS_NAME`) and the third-name run | `if canonical(under) != runs[second]["canonical"]:` → `if False:` | `test_a_measurement_that_answers_by_the_candidate_name_is_refused` Ran 1 test in 9.714s \| **OK**; `test_an_answer_that_follows_the_third_name_is_refused` Ran 1 test in 11.447s \| **FAILED** rc=1 | **PARTIAL** — the third-name half holds; the candidate-name node stays green under the `CROSS_NAME` cut, so it rides on the ask's own check (the note's `ask._measurement_check`), not on the definitional name-keyed rule. **Word left without a shipped-definitional test:** "self-comparing" as the name-keyed comparison |
| STO-3#0 | "agent delete and overwrite in custody denied through the state service" | `core/paths.py:303-304` (`_GOV_ONLY`: an agent write into custody is `gov_only`) — `resolve` the write path all roles use; the verb half is `state_commands.VERBS` (no delete/overwrite verb) | `if key in _GOV_ONLY:` → `if False:` | `CustodyVerb.test_no_state_verb_deletes_or_overwrites_custody` Ran 1 test in 2.530s \| **FAILED** rc=1 | **HOLDS** — the node's second half (the default custody path refused by `resolve`) reds; its first half (the verb's absence) is the node's own fixture |
| MRG-4#0 | "unset hooksPath refused" | `packages/arguspilot/launch_gate.py:241-244` (the launch refuses every hook code but `no_repository`) | `if hook.code is not None and hook.code not in hooks_check.NO_REPOSITORY:` → `if False:` | `Hooks.test_an_unset_hooks_path_refuses_the_launch` Ran 1 test in 7.633s \| **FAILED** rc=1 | **HOLDS** |
| MRG-4#4 | "an approval that relied on an expired grant is revoked" | `packages/arguspilot/gov/bar_hook.py:722-723` (`_ended_grants`: the register's own state, every tick) | `if self._grant_ended(one, register):` → `if False:` | `Expiry` Ran 3 tests in 15.671s \| **FAILED** rc=1 | **HOLDS** |
| MRG-4#5 | "an approval that relied on an expired grant is revoked" (the kill cases) | the same line, `_ended_grants` | the same | `Killed.test_a_kill_between_the_expiry_and_the_revoke_loses_nothing` Ran 1 test in 7.820s \| **FAILED** rc=1 | **HOLDS** |
| CFG-2#3 | "a mandatory setting that is absent, stated as not wanted, unreadable or drifted refuses dispatch with the setting named" | `packages/arguspilot/gov/wiring.py:250-253` — the tick's call to `settings_preflight.refuse_or_run(... tries=tries, wait=wait, now=SETTINGS_NOW)`: **no `not_wanted` argument at all**, and the adapter's vocabulary is `present/absent/unknown` (a "not wanted" view reads as unreadable) | no test can be cut: the shipped tick passes no list, so "stated as not wanted" exists only on the preflight CLI's path | `git grep not_wanted packages/arguspilot/gov/wiring.py` → the word appears only in comments at `:84`, `:299`, `:438`; the call names none | **PRODUCT WRONG** — the words' "stated as not wanted" half has no shipped path at the tick: a project that states a mandatory setting as not wanted can be dispatched to. The rest of the words (absent, unreadable, drifted) hold on `Reading`'s nodes. This is the train's own n63 finding, confirmed by reading the call |

## Counts

Eleven judged: **HOLDS 8** (`CFG-2#1`, `PUB-1a#1`, `PLN-1#1`, `CTL-2#0`,
`STO-3#0`, `MRG-4#0`, `MRG-4#4`, `MRG-4#5`), **PARTIAL 1** (`AUT-7#1`), **TEST
MISSING 1** (`LED-2#1`, the words named), **PRODUCT WRONG 1** (`CFG-2#3`, the
words named). Six passed to the lead (`STO-1#2`, `LED-4#0`, `AUT-4#1`, `COU-4#1`,
`CTL-1#4`, `STO-4#0`), fifteen left out as the closing/Done half.

The four parts the head's own notes called "the reader's part 2" or "seen red by
me" all red under a cut of mine that differs from the writer's: `CFG-2#1` (the
count invented), `PUB-1a#1` (the per-shape comparison off), `PLN-1#1` (the
objections dropped), `CTL-2#0` (`check_path` unwired at the reader). Two named
nodes could not be reddened by any cut of the production rule they name: LED-2#1's
copy (masked by SQLite's rollback) and AUT-7#1's candidate-name half.

Tree after the last run: clean (`git status --porcelain` empty), at `f379dc52`.

DONE
