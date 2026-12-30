Copied from the reader's own lane file so the registry can hold its words. One machine path, and only that, is replaced by <the reader's own tree> and marked in place; no other text is changed.

# reread-J-b2 — second reader (r8), CTL-3/CTL-5/CTL-6/RUN-1 (S3-train11)

Tree: `<the reader's own tree>`, detached at
`origin/step/S3-train11` **as it stands on origin now = `66e9a267`** (r7 read
`99b0dea5`; the branch moved). I did not write these tests. Read-only: each
mutation is applied at the rule's root, one named test method per process
through `review/m83.sh`, the "Ran N / OK or FAILED" line is read, the file is
restored, and `git status --porcelain` was empty after every half. No repair, no
registry change, no commit, no push. Table and commands: `reread-J-b2.py`.

Parts asked: `CTL-3#1`, `CTL-5#1`, `CTL-5#2`, `CTL-5#4`, `CTL-5#6`, `CTL-6#1`,
`RUN-1#3`. **Waiting: `RUN-1#3` — its carrier is `packages/arguspilot/launch_gate.py`
(lock mismatch in `require_launch`), one of the three files WIRE-C repairs.**
The other six are read below.

Id/text note: the ids follow the r7 table's numbering. In the registry at this
sha the same texts sit at `CTL-3#0` (T3 path), `CTL-5#0` (same-tree flip),
`CTL-5#1` (green B run), `CTL-5#3` (earlier red run), `CTL-5#5` (any other flip),
`CTL-6#1` (R9 — the one id where table and registry agree). I read the text the
r7 table names for each id.

| # | part (plan's words) | rule, file:line | mutation (one per half) | result literally | verdict |
|---|---|---|---|---|---|
| 1 | CTL-3#1 — T3-path diff without ruling: no approval | `packages/arguspilot/bar/bar_evaluator.py:419` (`unruled = _ruled(paths, given_rulings)`) and `:421` (`log.add("paths_unruled", …)`) | a) `unruled = ()`; b) the `log.add("paths_unruled", …)` → `pass` | a) `Tier.test_a_t3_path_without_a_ruling_refuses` `Ran 1 test in 0.005s` `FAILED (failures=1)`; `Rulings` `Ran 7 tests in 3.289s` `FAILED (failures=5)`; b) `Tier…` `Ran 1 test in 0.038s` `FAILED (failures=1)`; `Rulings` `Ran 7 tests in 4.735s` `FAILED (failures=5)` | **AGREE** — finding a T3 path no ruling names and recording it are both load-bearing, in the module test and through the tick. *Limit: the n23 refutation (`GitHubHost.changed_paths` truncates at 300 files, `bar/hosts.py`) is a different carrier — the diff's completeness — that these nodes never read.* |
| 2 | CTL-5#1 — same-tree flip quarantined | `core/quarantine.py:186` (the `same_tree_flip` decision's `action`) | `"action": "quarantine"` → `"action": "allow"` on that line | `test_a_same_tree_flip_is_quarantined` `Ran 1 test in 0.042s` `FAILED (failures=1)` | **AGREE** — the one clause of the sentence (a same-tree flip is quarantined) is the branch, and removing the action reddens it. *The n23 refutation (a failed run on page 2 never read) is the host's page read; this node is the module's decision.* |
| 3 | CTL-5#2 — R14: a green sprint B run after a failed one on the same head is not a PASS | `core/sprint_ab.py:660-663` (`early_verdict`: `flips` and the `(FAIL, "same_tree_flip")`) | a) `and "success" in group` → `and "success" not in group`; b) `if flips:` → `if False:` | a) `test_green_beside_red_on_one_head_is_a_flip` `Ran 1 test in 25.867s` `FAILED (failures=4)`; b) same `Ran 1 test in 23.032s` `FAILED (failures=4)` | **AGREE**, with the carrier found the hard way: my first two mutations hit `_same_tree_flips`/`open_flips` (the A-vs-repeat comparison, `:903`/`:948`) and **both stayed green** (`Ran 1 test in 22.564s OK`, `Ran 1 test in 22.985s OK`); this test's flip is the host-run verdict in `early_verdict`, and only that line reddens it. |
| 4 | CTL-5#4 — the earlier red run is never approved | `core/quarantine.py:175` (`if red["tree"] != green["tree"]:` — the repair branch) | `!=` → `==` (a same-tree green becomes a repair) | `test_a_same_tree_flip_is_quarantined` `Ran 1 test in 0.038s` `FAILED (failures=1)` | **AGREE** — with the tree comparison inverted a same-tree red-then-green is allowed, i.e. the earlier red run is approved; the node reddens. |
| 5 | CTL-5#6 — any other same-tree flip quarantines the gate | `core/quarantine.py:186` (the same decision's `action`, the fall-through for a flip with no serial entry) | `"action": "quarantine"` → `"action": "undecided"` | `test_a_same_tree_flip_is_quarantined` `Ran 1 test in 0.046s` `FAILED (failures=1)` | **AGREE** — the flip is decided but not quarantined, and the node asserts the action. *A first attempt removed the `if entry is None:` guard instead: it crashed the module (`TypeError: 'NoneType' object is not subscriptable` at `quarantine.py:190`, `entry["ticket"]`), so the assertion never ran; the row rests on the action mutation.* |
| 6 | CTL-6#1 — R9 (CTL-6, OM1-11): a local validator that passes a platform-rejected fixture is not counted calibrated | `core/gate_calibration.py:132` (`counts["missed"] += 1`) | `pass` (the missed sample is not counted) | `test_a_gate_that_passes_what_the_platform_rejected_is_not_calibrated` `Ran 1 test in 0.018s` `FAILED (failures=1)` | **AGREE** — with `missed` never incremented the gate stays calibrated and the node falls; the counting line is the rule the plan's words name. |

**Counts: 6 parts read, 6 AGREE; 1 waiting (`RUN-1#3`, carrier
`launch_gate.py`).** Tree after the last half: `git status --porcelain` empty at
`66e9a267`.

DONE
