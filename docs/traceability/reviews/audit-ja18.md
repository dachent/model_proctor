# audit-ja18 — S3-O71's two recovery nodes, read as an outsider

The parts in the registry's own numbering: this file's `PLN-3#1` is the registry's `PLN-3#2`.


Tree: my own clone, detached at `2d453148`, clean before and after every run. Own cuts (none taken from the writer's text), one named node or file per run, the file restored with `git checkout --`. The probes run the mission's own states and print their readings. No machine paths.

## Findings

1. **Plan edited by two at once — the conflict half holds; the byte-by-byte assertion is a guard, not the one that fires.** Own cut: the OWNER half of `core/plan_publish.publish`'s `side in (plan_home.OWNER, plan_home.STRANGER)` removed (`if side == plan_home.STRANGER:`). `PlanEditedByTwoAtOnce` Ran 1 in 7.980 s \| **FAILED** — `AssertionError: False is not true` with `owner_publish: "published"` (the harness published over the owner's home). In the same reading, `owner_same_digest: true` and `owner_comments: [1, 1]` still hold: the owner's plan text is **not moved**, in that run or under the cut, because this publish path writes its own artifact and never the owner's text. With the rule in place (probe): `owner_publish: "conflict"`, `owner_same_digest: true`, comments `[1, 1]` — the text is unmoved byte for byte (a sha256 before/after), but the digest assertion would only fire on an overwrite this path does not perform; the load-bearing assertion is `owner_publish == CONFLICT` (also inside the state's own `ok`).
2. **CI repair — the red and the repaired are shown; the own-tree binding is load-bearing; the status compare is not the node's red.** Probe of the state: GitHub red codes `["run_not_success", "job_not_success", "receipt_missing"]`, Bitbucket `["run_not_success", "job_not_success", "receipts_unread"]`, `approved: false` on both; the repaired head's codes `[]` with a `passed` receipt at its own tree. So the red is refused **for the red** (and, beside it, for a receipt reason) — the reading names it, though the node only asserts `approved: false`, so a red refused only for a receipt would satisfy it as well. - Own cut on the tree: the receipt lookup at the head's tree changed to any other tree (`tree_hash=?` → `tree_hash<>?`) — `ARepairedHead` Ran 1 in 23.654 s \| **FAILED** (the repaired head loses its receipt). The approval stands only on a receipt at its own tree. - Own cut on the status: `if status != "passed":` → `if False:` — `ARepairedHead` Ran 1 in 24.184 s \| **OK**. Treated as acceptable, a non-passed status does not reach the approval: the receipt's presence and `ReceiptStore.validate` behind it decide. The node's `receipt.terminal_status == "passed"` is read from the mission's own SQL at the repaired tree, not from the bar's decision, so it does not show the status gate either.
3. **"States the owner chose" is rightly live only.** The choosing is the owner's act on the first live sprint (R16); no product reader takes an owner-chosen state list (no hit in `packages/` or `core/` outside tests), and a fixture that picked the states would be the fixture choosing. The harness's handling of a state is what the mission's states exercise, and they do.

## The five scenes

| scene | shown? | how |
|---|---|---|
| states the owner chose | **live only** (rightly) | first live sprint; no fixture can make the choice, and no product surface carries a chosen-state list |
| a stale restore | **holds** | `test_ops_restore.py` Ran 21 in 17.495 s \| OK (its own drill node; re-run here) |
| a plan edited by two at once | **holds for the conflict** | the OWNER-branch cut reds `PlanEditedByTwoAtOnce`; the owner's digest and comment count are unmoved in the same run (a guard, not the red) |
| a CI repair | **holds for red and own tree** | the own-tree cut reds `ARepairedHead`; the red codes name the run and the job; the status compare is behind the receipt's presence and `validate` (its cut stays green) |
| a session resumed after compaction | **holds** | `test_gov_compaction.py` Ran 2 in 20.348 s \| OK (re-run here) |

## PLN-3#1 verdict

**Partly, with the five scenes accounted for.** Four scenes hold with a node (stale restore, plan race's conflict, CI repair's red and own tree, compaction resume); the owner-chosen states are live only by the plan's own words, which is right for the choosing and leaves the harness's handling to the mission's states. Open: the sentence's trailing "classified retry" is not one of these five and no node of this branch shows it; and two halves — the plan race's digest and the repair's status compare — are guards that no cut in this scene reds, so they are present in the node but unproven by it.

DONE


## r34 — the status lock: E2E-B is right, my r33 sentence was wrong

At `6b8284ec` (the two repairs: the red head's own codes per dialect, and the new `AReceiptAtTheHeadThatDidNotPass`). File run: `test_recovery_scenes.py` Ran 3 in 38.659 s \| OK.

**The contradiction settled on the shipped path.** `ReceiptStore.validate` (`core/receipt_store.py`) checks the row's own hash, its ledger event and the tree it is asked for — it does **not** look at `terminal_status`. So a failed row that validates passes it. A probe through `bar.decision.decide` with a real store holding one receipt at the head's own tree with `terminal_status = "failed"`, the bar's own reader handed in as `stores.receipts`:

- compare intact: reader `receipt_missing` ("the newest receipt of this item is 'failed'"), `decide` **approved=False codes=['receipt_missing']** on GitHub and on Bitbucket;
- compare cut (`if status != "passed":` → `if False:`): reader `[]`, `decide` **approved=True codes=[]** on both dialects.

So the bar's status compare is the **only lock** on an existing-but-failed receipt. My r33 sentence — that the receipt's presence and `validate` behind it decide — was wrong; my cut stayed green there only because the mission's repaired tree holds a *passed* receipt, so the status compare never fired in that scene. E2E-B's account is the correct one.

**Where the new node falls.** `AReceiptAtTheHeadThatDidNotPass` calls `bar_hook._receipts_reader` directly and asserts the reader's list (one refusal, code `receipt_missing`, detail naming `'failed'`); it never calls `decide`. It falls on the **inner reader's list**, not on an approval. Under the cut the reader returns `[]` and the node's `len(refusals) == 1` fails — and, per the probe, the approval follows the reader exactly, so the lock it asserts is the lock the bar uses; the missing piece is only that the node does not carry the approval to the surface.

## PLN-3#1 verdict (updated)

**Holds, with two guards named.** The five scenes: owner-chosen states live only (rightly); stale restore (`test_ops_restore` 21 / OK); the plan race's conflict (the OWNER-branch cut reds it); the CI repair — red refused for the run and the job per dialect (the r34 node), the repaired head approved on a passed receipt at its own tree (the own-tree cut reds it), and a failed receipt at its own tree refused by the status lock (the new node); compaction resume (`test_gov_compaction` 2 / OK). Still unproven by a node of this branch: the plan race's digest (a guard the publish path never overwrites) and the sentence's trailing "classified retry", which is not one of the five. The status node asserts the reader rather than the approval; the probe above ties the two together, so the lock is real even though the node stops one call short.

DONE
