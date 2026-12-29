# Reading of LED-4#9, the withdrawal, and the attack on it

The reader's own words, section by section (the part, the nine cases, the mutations, the repairs it would make). Written by the lane's script from the reading.

## Reading of LED-4#9 — "and before its result row" (the withdrawal's own row)

- words: The plan's sentence (5.1, row Neon 2026-12, LED-4): "the governor is killed after each kind of remote write and before its result row: after the restart one remote object and one completed row exist, and a landed batch is attributed." The part is its fragment for the **withdrawal**: killed after the withdrawal's write and before its result row, the restart's own read completes that row.

**DISAGREE.** No node leaves a withdrawal's intent open by a kill and settles *that* row. The nearest nodes and what they do show:

- `packages/arguspilot/tests/test_bar_approval_hosts.py::Confirmed::test_a_withdrawal_ends_confirmed_on_every_host` — approve, then withdraw, both rows `CONFIRMED`; the withdrawal's row is confirmed by its own send returning, never by a settle after a lost answer (and on Bitbucket it is confirmed by our approval's *absence*, see finding 1).
- `::ThreeActs::test_approve_withdraw_approve_are_three_writes_on_every_host` — the three acts, three sends, three `CONFIRMED` rows, no kill anywhere in it.
- `::Killed::test_the_next_run_settles_the_approval_confirmed_with_one_send` — the kill is inside the **approval** only, and only on GitHub; the row that settles is the approval's.
- `packages/arguspilot/tests/test_e2eb_writer_kills.py` — the same three cases, the approval only; its `rows()` query even filters `kind='approval'`, so a withdrawal's row is not in what it reads.

So the part's own event — the withdrawal killed before its result row — is not shown, and on Bitbucket it could not be shown the way the plan means it: the withdrawal's fact is "our approval is absent", so a killed withdrawal settles from the state, not from the object it never wrote (finding 1).

**One mutation that would make the nearest node red** (measured): in `packages/arguspilot/bar/hosts.py:997` and `:1833`, the two `_approval_found`s' `body_hash=remote_writes.body_hash(...)` → `body_hash=None`. Result: `test_bar_approval_hosts` **12 OK** (nothing there needs the hash), and `test_e2eb_writer_kills` **red** at `test_the_restart_confirms_the_approval_the_host_states`'s `found.body_hash == rows[0]["body_hash"]`. That split is the finding under this part: the withdrawal's `CONFIRMED` rows rest on the *attempt mark*, not on a hash read; a host that answered no content at all still confirmed them.

## Reading of the attack — `bar/approval.py`, `bar/hosts.py`, `core/remote_writes.py`, `gov/wiring.py`

- words: All cases drove the real host classes over `platform_double` through the test module's own `World` (the real `approve_one`/`revoke`, one `RemoteWriter`, one store); the script printed each line quoted here.

1. **A withdrawal that was never sent — Bitbucket confirms it.** A revoke-key intent (`bvh:bar-approve-revoke:1:<head>`, body `pull request 1 at head <head>: withdrawn`) is begun and claimed, and the host is **never called**; one reconcile later the row is `CONFIRMED`/`LANDED` with `platform_objects: 0`:

   ```
   {"dialect": "bitbucket", "rows": [{"state": "CONFIRMED", "outcome": "LANDED",
     "key": "bvh:bar-approve-revoke:1:bbbb…"}],
    "reconcile": [{"state": "CONFIRMED", "why": "landed and confirmed"}],
    "platform_objects": 0}
   ```

   The same on GitHub stays `OUTCOME_UNKNOWN` ("the attempt never returned … in doubt") because the withdrawal's key must be on a run's summary. **Finding:** on Bitbucket the fact is the state (no approval of ours at this head), and the state is true whoever produced it — a withdrawal never sent, an approval never given, or one an owner removed are one and the same answer. The ledger then **claims a completed write with a remote object** (`remote_id pr:1@head`) that was never posted, and the plan's "one remote object and one completed row" holds only in half. Whether the state is what counts is the open question, and the two hosts answer it differently: GitHub needs the act's object, Bitbucket needs only its absence (`hosts.py:1826-1834`, `seen = APPROVED if ours else WITHDRAWN`). A withdrawn-after-a-withdrawal (two revoke occasions) is the same row twice.
2. **An approval that was never given — the mirror.** A withdrawal intent on a head where no approval of ours ever stood is confirmed the same way (same printed shape as 1); an approval intent there is refused (`the platform states withdrawn … not approved`). So on Bitbucket the *withdrawal* is the state that needs no act, and the approval is the one that does.
3. **A late settle of act 1 after act 2 — the two hosts disagree.** Approve (act 1, its object posted, left open by a kill), withdraw (act 2, sent), then settle act 1: GitHub finds act 1's own run under act 1's own key and confirms it; Bitbucket refuses the very lookup with a code that means "there is no such thing":

   ```
   {"dialect": "bitbucket", "withdraw": "revoked",
    "act_1_lookup_after_act_2": {"refused": "key_lookup_missing",
      "detail": "'bvh:bar-approve:1:bbbb…': the platform states withdrawn at
                 this head, not approved"},
    "acts": [act 1 OUTCOME_UNKNOWN, act 2 CONFIRMED], "second_settle": in doubt}
   {"dialect": "github", "act_1_lookup_after_act_2": {"found": true},
    "acts": [act 1 CONFIRMED, act 2 CONFIRMED]}
   ```

   **Finding:** on Bitbucket act 1's row can never settle once the state has moved, and after the settle window it becomes `NOT_FOUND` — the ledger then states that a write which did land was never found, in the code the recovery reads as "the key may be written again"; a retry of that key re-posts the approval the bar has just withdrawn.
4. **An open intent written before this change (hash over text + key line).** Both hosts: the object stands (`platform_objects: 1`/`["success"]`), and the row can never confirm —

   ```
   {"row": {"state": "OUTCOME_UNKNOWN", "outcome": "OUTCOME_UNKNOWN"},
    "reconcile": [{"state": "OUTCOME_UNKNOWN",
      "why": "the content differs: in doubt, never confirmed"}],
    "platform_objects": 1}
   ```

   **Finding:** the r16 change moved the approval's content hash from `body + key line` to the fact alone (`core/remote_writes.py:585`), and an open intent from before it carries the old hash, so every such row is permanently in doubt; after the window it is `NOT_FOUND` with the object still there, and a retry posts again. There is no migration or version field on the intent that could tell the two hashes apart.
5. **A run without a conclusion.** A `governor-bar` run of ours, at the head, carrying the key, `conclusion: ""`:

   ```
   {"lookup": {"refused": "key_lookup_missing",
     "detail": "'bvh:bar-approve:1:bbbb…': the verdict at this head is '',
                neither an approval nor its withdrawal"}}
   ```

   **Finding (small):** a *pending* run is reported as "no verdict of ours under that key" — a code that means absence for a run that is there and ours. The settle then doubts, and after the window `NOT_FOUND` (the recovery's "may be written again") — a retry posts a second check for one key. `ADAPTER_UNKNOWN` (or a named "not yet") would be the honest word.
6. **`status_write` is settled at the wrong host.** The bar's findings check is a `status_write` on the **code host** (`bar/approval.py:473`, `post_check`), and `remote_writes.CODE_HOST_KINDS` (`core/remote_writes.py:111`) is `{pr_open, pr_merge, push, approval}` — so `gov/wiring.settle_writes` sends a findings intent to the **tracker**. Killed before its answer, the row doubts both ways:

   ```
   {"kind": "status_write", "settled_at_the_code_host": [{"state": "OUTCOME_UNKNOWN",
     "why": "the attempt never returned, so the mark is set now: in doubt"}],
    "settled_at_the_tracker": [{"state": "OUTCOME_UNKNOWN",
     "why": "not found, but the call returned 0s ago, under 30s: in doubt"}],
    "checks_on_the_head": 1}
   ```

   **Finding:** one kind is settled at the wrong host, and the set's own note ("every other kind's object is the tracker's") is false for `status_write` when its adapter is the code host. Worse, the code host's own answer cannot find it either: the findings key's lookup reads **comments** (`hosts.py:1000-1007`, `_findings_found`) while `post_findings` writes a **check** — so a killed findings write can never settle on either adapter. The set cannot be repaired by kind alone; the intent's adapter (or a kind split) is what decides.
7. **A shortened head sha.** The key grammar demands 40 hex (`approval.KEY_SHAPE`), so a key's head is always full; the *stated* sha may be short and `_same_head` (`hosts.py:336-346`) takes a prefix of 12 or more, in either direction, and the hash is rebuilt with the key's full head — consistent. Sound.
8. **Another App with the same check name.** Filtered by the App slug (`hosts.py:969-971`) and a run with no slug is not ours; shown by `NotOurs::test_another_apps_run_at_the_head_does_not_confirm`. Sound.
9. **A paged list with our run on page 2.** `pages` follows the `Link` header to the end and raises `NotAllShown` (ADAPTER_UNKNOWN) if a page is left unread (`hosts.py`, `MAX_PAGES`), so a truncated list is unreadable, never an absence; the double serves one page, so no node exercises page 2, but the guard is the listing's and it refuses rather than misses. Sound by reading.

The other pieces: `approval.parse_key` is one grammar for the mint and both hosts' reads; `_carries` keeps `…:1` from answering for `…:10` (mutation 2 below); the settle demands the content hash only when no attempt is marked, so the *attempt* — not the hash — is what confirms a row whose hash was not read (the premise correction in the report is right, and it is also why mutation 7 below is green in the confirmed-row tests); and `settle_writes` now asks each intent's own adapter — for every kind but `status_write`.

## Reading of the mutations — which stay green over the tests named in the report

- words: Each mutation was applied to the worktree, run through `review/m83.sh` with `WT` this worktree, and restored (`git status` clean afterwards).

| # | the new line mutated | mutation | result |
|---|---|---|---|
| 1 | `hosts._same_head` | `return True` (any stated sha answers) | **green** — `test_bar_approval_hosts` 12 OK. The per-head listing (`/commits/<sha>/check-runs`, and the double's own filter) is what keeps another commit's run out; the filter is redundant on both the double and the real host, so the node's claim is shown by the listing, not by the function |
| 2 | `hosts._carries` | a plain substring (`key in text`) | **red** — `NotOurs::test_a_run_that_carries_only_the_earlier_occasion_is_not_this_act` |
| 3 | `remote_writes.CODE_HOST_KINDS` | `approval` removed (the pre-r16 routing) | **red** — `test_e2eb_writer_kills::test_the_restart_confirms_the_approval_the_host_states` |
| 4 | `approval.fact` | the head dropped from the text (`"pull request 1: approved"`) | **red** — `TheOneText::test_the_key_grammar_parses_every_act_the_bar_mints` (the text is pinned) |
| 5 | `approval.revoke` | back to `kind="status_write"` | **red** — four failures in `test_bar_approval_hosts` (`Confirmed` both dialects, `ThreeActs` …): the withdrawal's row is no longer an `approval` kind and the rows query misses it |
| 6 | `remote_writes.CODE_HOST_KINDS` | `status_write` **added** (the repair direction for finding 6) | **green** over `test_e2eb_writer_kills` 3 OK — no named test carries a findings intent through `settle_writes`, so the routing is untested in both directions |
| 7 | both `_approval_found`s | `body_hash=None` | **red** in `test_e2eb_writer_kills` (the explicit `found.body_hash == rows[0]["body_hash"]`), **green** in `test_bar_approval_hosts` 12 OK — the `CONFIRMED` rows rest on the attempt mark, not on the hash |

The two that stay green are the report's own weak points: mutation 1 shows a guard whose test passes for another reason (the listing), and mutation 6 shows that the routing decision the report calls a fix is not shown by any named test. Mutation 7 shows the same for the hash: only one assertion in one node needs it.

## Repairs this reading would make

- words: 1. Bitbucket's withdrawal: demand the act, not the state — e.g. the withdrawal's own object (a status/comment carrying the revoke key) as GitHub does, or record in the fact which occasion it is and refuse a withdrawal whose send never happened; or, if the state is what counts, say so where the row is read and stop claiming an object that was never posted.
2. A version on the intent's hash (or a migration of open intents) so a pre-r16 row is refused by name rather than left in doubt for ever.
3. `status_write`'s host from the intent's own adapter, not a kind set; and the findings key's lookup read the check it posts.
4. A pending run read as a named "not yet", not `key_lookup_missing`.
5. A node for the withdrawal's own row after a kill (the part above), and one for the findings settle, so mutations 6 and 7 have a file to red.
DONE

