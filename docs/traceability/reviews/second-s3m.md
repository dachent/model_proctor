Copied from the reader's own lane file so the registry can hold its words. One machine path, and only that, is replaced by <the reader's own tree> and marked in place; no other text is changed.

Read-only, `origin/step/S3-N1` at `b35a09f3` against `2aca1c29` (r22, r23). Every
line below is a run; the scripts are in `judge/attack-n1b/` (copied out of the
throwaway worktree, removed; the tree clean after every mutation).

**My second-s3k findings: 8 closed, 1 closed-with-a-limit (4), 2 unchanged
limits (7, 8, 10, 11 are NITs re-read).** Neighbours ran per finding.
**13 parts: 10 shown by their cited node, 1 shown elsewhere (#1), 1 half-weak
(#6's attribution), 1 half-vacuous (COU-4#1's "holds nothing"), 1 node red by the
same root as its sibling (#5).**

# My findings of second-s3k, tried again

| my finding | own input, re-run | verdict |
|---|---|---|
| 1 BLOCKING: a rename's old path | `compare, one rename, no number → 2 paths: ['.github/workflows/ci.yml', 'pipelines/old.yml']`; `the old path counts for T3: True` | **CLOSED** |
| 2: `pr_files` another head | `changed_paths(BASE, HEAD, number=1) → REFUSED head_moved`; `the base moved → REFUSED base_moved` | **CLOSED** |
| 3: a lease lost mid-act | `approve answer: unknown`; row `('…', 'OUTCOME_UNKNOWN', 'OUTCOME_UNKNOWN')`; `a write with no live lease was accepted: False` | **CLOSED** |
| 4: the queue cleared before drift | `test_a_drift_that_raises_keeps_the_queue` **FAILED** (`[] is not true : a raise in drift wiped the queue`); emptying the queued retry loop: `Ran 3 tests OK` | **CLOSED for the raise; the queue's own retry has no witness** |
| 5: the list that becomes empty | `post([]) → approved`, text `- no open findings`; with no list before `→ already`; twice `→ already` | **CLOSED** |
| 6: a reordered list | `post(two, reversed) → already`, one object | **CLOSED** |
| 7 NIT: `_full_hash` cost/memory | unchanged code: 2 `/commit/` GETs per `pr_state`, memory per host | unchanged limit |
| 8 NIT: a count moving while paging | `total 101 then 102 → REFUSED … states 102 and 101 were read`; a never-ending listing `→ REFUSED … did not end in 50 pages` | unchanged, honest |
| 9 NIT/ SHOULD: any failure called a lease failure | `the act failed (RuntimeError: the transport died): nothing is claimed`; a lease failure still `the act's remote-write lease was not taken (lease_held)` | **CLOSED** |
| 10 NIT: a crash inside the act | `crash answer: unknown`; `next act after the crash: unknown` (until the settle) | unchanged, by design |
| 11 NIT: a flapping head | rows `3, 5, 5, 6, 6, 6` over six flips — the same head's key is reused, no growth | unchanged, sound |

Neighbours of the closed ones, each run: the request's own list at the cap
(`602 paths: ['old/f000.py', 'src/f000.py', …]`, both paths); the base moved
(`REFUSED base_moved`); a non-lease failure with no code and an empty message
(`the act failed (RuntimeError: ): nothing is claimed`); an empty list with no
list before it (`already`, 0 lists); a list with a duplicated line (digest
differs, so a new object); a count short of what was read (150 read, not
refused).

# The parts, one row each

The rule is the part's own words in `docs/traceability/at-registry.json`; where a
half of the words is not in the cited node, the row says so.

| part | the plan's words | my mutation at the root | the named test, literally | verdict |
|---|---|---|---|---|
| LED-4#1 | M07 stub detected | `drift`: the `comment:no-key` finding removed | `test_an_unattributed_write_is_flagged` **Ran 1 OK** | **NOT SHOWN by the citation**: the node exercises `comment:no-intent` (a raw key not ours = #2). The stub shape is `Drift::test_a_keyless_persons_comment_is_ordinary_and_the_bots_is_drift`, not cited |
| LED-4#2 | raw-tool drift flagged | `if False and self.intent_by_key(key) is None:` | `FAILED` — `AssertionError: 'bvh:rw-d7ad36f4e055' not found in []` | **SHOWN** |
| LED-4#3 | killed after each kind … one remote object and one completed row | `settle`: a found object is `_doubt`, not `_land` | `FAILED` — `'OUTCOME_UNKNOWN' != 'CONFIRMED'` (`Crash`) | **SHOWN** |
| LED-4#4 | killed after each kind of remote write | the same `_land` mutation | `FAILED` (kind='anchor_post') — `'OUTCOME_UNKNOWN' != 'CONFIRMED'` | **SHOWN** |
| LED-4#5 | after the restart one remote object and one completed row | the same `_land` mutation | the same `Crash` node red | **SHOWN** (same node as #3) |
| LED-4#6 | and a landed batch is attributed | the same `_land` mutation reds the cited node | `KillAfterTheWrite` red | the **"one row" half shown; "attributed" is not in the node** — that half is `test_wire_d::test_a_landed_merge_is_never_paged_outside_across_batches_and_restarts`, not cited |
| LED-4#7 | the governor is killed after each kind of remote write | `NOT_REACHED_HERE`: `field_write` dropped | `FAILED` — `Items in the second set but not the first: 'field_write'` | **SHOWN** (the table is the rule) |
| LED-4#9 | and before its result row | Bitbucket `answer_required` → `False` | `FAILED` — `test_bitbucket_never_confirms_a_withdrawal_it_did_not_hear_back_from` (`'CONFIRMED' == 'CONFIRMED'`, `read_back` "no object of this key was read") | **SHOWN** — by the `never_confirms` node; the cited `completes … from the state` is its positive twin and stays green |
| LED-4#10 | after the restart one object, one completed row | GitHub `_approval_found`: `body_hash=None` | `FAILED` — `None != '318497ae…' : the host's own read states another content` | **SHOWN** |
| MRG-1#1 | refusal-test suite incl. pipeline edit, `[skip ci]`, forged status | `decision._pipeline_edit`: the membership test off | `FAILED` — `'pipeline_edit' not found in []` with `'approved': True` | **SHOWN** |
| MRG-4#5 | an approval that relied on an expired grant is revoked | `_expire_grants`: the register is not asked (`ended = []`) | `Expiry` **FAILED (failures=2)** — `test_an_expired_merge_grant_revokes_the_approval` (`[] != ['G-1']`) and its negative twin (`[] != ['G-other']`) | **SHOWN** |
| MRG-4#6 | the same sentence, the kill and unread neighbours | the same `ended = []` | `Killed` **Ran 2 / FAILED (failures=1)**; `Unread` **Ran 1 OK** | **SHOWN for the kill half; `Unread` is about the register's own code, not this rule** |
| COU-4#1 | three bar cases in S5 row — a finding is listed and holds nothing | (a) `_list`'s success return → `already`; (b) `approve_one` refuses everything | (a) `FAILED` — `'already' != 'approved'`; (b) **Ran 1 OK** | **listed: SHOWN; "holds nothing": NOT SHOWN** — the assertion is `self.assertTrue(one.state, "approved")`, true for `refused` |
| PLN-3#1 | governor kill during a write, hang, kills at fixed fixture states | `_land` → doubt (the settle-by-lookup rule) | `FAILED` — `open_intents: 1` (`1 != 0`) | **SHOWN**; a mutation of the smoke leg's own two restarts stayed **OK** — the row is settled inside the case's first refused run, so the node does not isolate "the restart settles it" |

## The two halves that are not in the plan's words, and are not refused for it

- **LED-4#6's "and a landed batch is attributed"**: the cited node is the kill
  row; the attribution (a landed batch named in the train's own record) is a
  different node and is not what the citation shows. The part is not refused for
  it — only its "one row" half is tested by the citation.
- **COU-4#1's "holds nothing"**: the node's own assertion is vacuous
  (`assertTrue` on a non-empty string), so a refusal also passes. The half is in
  the plan's words but not in the test; the repair is `assertEqual(one.state,
  "approved")`.

# What I attacked and found sound

- The rename repair at the cap (both paths, 602 of 301 entries) and the
  `head_moved`/`base_moved` refusals.
- The act's lease: checked before the host is asked and before the row lands; a
  second governor refused in 0.02 s; a dead owner reclaimed in 0.05 s.
- The findings digest over sorted lines (reorder = one object; a duplicate line is
  not free) and the empty list posted once, only after a list stood.
- The failure named for what it was, and the lease failure still named as a lease.
- The tier table's redundancy (removing `.github/` alone leaves the pipeline T3
  through `workflows?/`), and `_expire_grants`' two nodes (the expired grant and
  its negative twin).

DONE
