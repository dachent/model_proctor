# J-b r21 — PLN-5 after the lead's r31 change, and the two shared-login nodes

The rows below number the two PLN-5 parts from 0; the registry numbers from 1, and this file's `PLN-5#0` is the registry's `PLN-5#1`, its `PLN-5#1` the registry's `PLN-5#2`.


Tree: own clone `(a path line is redacted for this public copy)`, detached at `origin/step/S3-train10` = `0c335409` (the lead's `f6c29493` "A login shared from the start opens no run…" is in it). Read only apart from the cuts; every cut restored in a `finally`; `git status --porcelain` empty before and after the run. `review/m83.sh`, one test process at a time, single classes/nodes, both `PYTHON*` unset. Driver: `judge/jb12_cuts.py`; raw `83-S2-P02-test_gov_plan_pause.txt` under `(a path line is redacted for this public copy)`.

## The parts this file hashes (2)

Both registry parts of PLN-5 hash `packages/arguspilot/tests/test_gov_plan_pause.py`:

- **part PLN-5#0** "R9 (PLN-5): a material edit to the published plan during coding pauses the lane and re-verifies the digest" — nodes `Pause`, `PageRetried`, `HarnessPlan`.
- **part PLN-5#1** "an unrelated ticket edit (label, comment) does not" — node `Pause.test_a_relabelled_plan_is_not_material`.

Plan words: `HARNESS_V3_PLAN.md` row PLN-5, line 192 — "**R6:** a material plan change during coding pauses the lane and re-verifies; unrelated ticket edits do not"; S-PLN acceptance (line 424) — "**R9 (PLN-5):** a material edit to the published plan during coding pauses the lane and re-verifies the digest; an unrelated ticket edit (label, comment) does not".

Shipped path, followed with `git grep`: the tick's own stage `gov/tick.py:574-575` → `plan_pause.stage` → `plan_watch.watch` → `plan_watch.material` (`core/plan_watch.py:237`, the comparison at `:242`); the dispatcher then asks `plan_pause.paused` (`gov/dispatch.py:1078-1082`) before it starts or wakes a lane, so the pause stops the lane and is not only a ledger row.

## Cuts on the two parts

| part | rule file:line | mutation | literal result | verdict |
|---|---|---|---|---|
| part PLN-5#0 | `core/plan_watch.py:242` `if plan.digest != run_digest_value:` → `if False:` (a moved digest is never material) | the plan edit no longer pauses | `Pause` `Ran 2 tests … FAILED (failures=1)` — `- ACTIVE / + PAUSED` (the run stayed ACTIVE); `PageRetried` `Ran 1 … FAILED (failures=1)` same; `HarnessPlan` `Ran 1 … FAILED (failures=1)` same | **HELD** (three classes, own assertions) |
| part PLN-5#1 | `core/plan_watch.py:242` → `if plan.digest != run_digest_value or plan.locator is not None:` (the plan comment's locator also counts as material) | a relabel/version edit becomes a move | `test_a_relabelled_plan_is_not_material` `Ran 1 … FAILED (failures=1)` — `- PAUSED / + ACTIVE` (the relabelled plan paused the run) | **HELD** for the label/version half; comment half not shown — note below |

Baselines, all `OK`: `Pause` `Ran 2`, `PageRetried` `Ran 1`, `HarnessPlan` `Ran 1`, relabel `Ran 1`.

## The two shared-login nodes (the lead's, disprove if possible)

Both drive the real tick (`self.tick(governor)`) over the kit's fake adapter family; no helper is handed anything the shipped caller does not pass.

| node | rule file:line | mutation | literal result | verdict |
|---|---|---|---|---|
| `Resume.test_a_login_shared_from_the_start_opens_no_run` (new, line 196) | `gov/wiring.py:512` `if not ours or ours != tracker_owner:` → `if True:` (shared_login never refuses) | an owner account that is the harness's own starts a run | `Ran 1 … FAILED (failures=1)`; own assertion at `test_gov_plan_pause.py:201-202` — `AssertionError: 1 != 0` with the dispatch report showing `started: [{'target': 't-1', 'state': 'started', …}]` | **HELD** |
| `Resume.test_a_shared_account_takes_nothing` (old, line 185) — cut at the reading's guard | `gov/owner_channel.py:320` `if channel_state(governor, "tracker") != "ok":` → `if False:` (owner_comments takes a shared channel's words) | the governor's own page, authored as the owner, counts as the owner's line | `Ran 1 … FAILED (failures=1)`; own assertion at `:192` — `- ACTIVE / + PAUSED` (run resumed: the shared account's line ended the pause) | **HELD** |
| same node — cut at the state itself | `gov/owner_channel.py:301` `if mine.lower() == owner.lower():` → `if False:` (channel_state never says shared) | the state is never `owner_account_shared` | `Ran 1 … FAILED (failures=1)`; the helper's own assertion at `:154` — `- ok / + owner_account_shared` | **HELD** |

Baselines: new node `Ran 1 … OK`; old node `Ran 1 … OK`. Shipped path for the new node: tick → dispatch stage → `dispatch.py:1027 wiring.settings_verdict` → `shared_login` → `settings_gate` stops dispatch before any start. For the old node: tick → plan-pause stage → `owner_comments` → `channel_state`, and the dispatcher's `plan_pause.paused` keeps the lane stopped.

## What I tried to break, and what stands

1. **The new node is tracker-only.** `shared_login` compares the *tracker* owner with the harness's tracker account (`owner_channel.accounts(governor)[0]`); nothing in the start path reads the *code-host* owner. `owner_channel.stage` reports `channels = {"tracker": …, "code_host": …}` (`owner_channel.py:1085`) but a shared code-host login only appears in that report — the start is not refused. So "one login for the owner and the harness is refused first" is shown for the tracker half only. The node's own assertions pass and are load-bearing; the sentence is wider than the node.
2. **Two equalities for one fact.** The start refusal is exact (`wiring.py:512 ours != tracker_owner`), the read path folds case (`owner_channel.py:301 mine.lower() == owner.lower()`). For Jira accountIds, opaque and stable, they agree; on a tracker whose owner is a login/e-mail (GitHub logins are case-insensitive) a start could open while every owner line is then refused as shared — the pair of nodes does not force one rule.
3. **`mine` unknown until a page exists.** `own_account` learns the governor's account from the author of a comment the governor posted; before its first page `channel_state` is `owner_account_unknown` and `owner_comments` takes nothing. In the pause path the page is retried every tick (`PageRetried` shows it), so the line becomes readable once a page goes out — but a project whose page can never be written (no page policy, no writer) can never end a pause with a line. Not contradicted by either node; it is the boundary of `channel_state`'s conservatism.
4. **part PLN-5#1's "comment" word.** The node changes locator and version of the plan view; it never adds a non-plan comment and asserts the run stays ACTIVE. By construction a comment cannot move the digest (`plan_home.digest_of` is `text_hash` of the plan body; `read_plan` returns one `PlanView`), so the comment half holds structurally, but this node shows the label/version half only — the sentence is wider than the node here too.
5. **Could the old node pass without the check?** No: with the guard cut the answer comment (`comment_id 3001`, author the owner) is not "ours" (`_is_ours` finds neither its id nor the marker), so the only thing that can refuse it is `channel_state`; the cut resumed the run and the node went red on its own state assertion.

## Counts

- Parts judged: **2 of 2** PLN-5 parts that hash this file.
- Nodes cut: **2** shared-login nodes (new and old), **3** runs for the old/new pair plus the state-level cut.
- Cuts: **6**, every one red with its own assertion or its own diff line; baselines green; tree restored and clean at `0c335409`.
- No repair, no registry change, no commit.

DONE
