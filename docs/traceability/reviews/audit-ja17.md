# audit-ja17 — the governor-vote repair (effaf76c), read as an outsider

The parts in the registry's own numbering: this file's `MRG-1#2` is the registry's `MRG-1#3` (the red/green twin).


Tree: my own clone, detached at `effaf76c`, clean before and after every run. Cuts at the rule's root, the named node run alone, `git checkout --` after each; the probes use the node's own scene and `bar.decision.decide` over the platform double. No machine paths.

## The repair

`packages/arguspilot/bar/bar_evaluator.py`, the approval block of `evaluate`: `without` (the counted approvals that are not the governor's) is now computed **before** the `approval_missing` test, and the test reads `len(without) + 1` instead of `len(counted) + 1`. On GitHub the host already lists the governor's own `governor-bar` check among the approvals (`hosts.py`, `approvals_at` → `_our_check_at`), so the old line added it a second time.

## Findings

1. **Cut back, no node goes red.** With `if len(without) + 1 < count:` restored to `if len(counted) + 1 < count:`, MRG-1#2's node (`test_bar_red_green_twin.py::RedGreenTwin.test_the_red_twin_is_refused_naming_its_check_and_the_green_passes`) Ran 1 in 0.029 s \| **OK**. The node's branch rule asks for **one** approval, where both arithmetics agree. A probe over the same scene with the rule asking for two and only the governor's check listed shows the fault and the repair: old code **approved=True codes=[]**, repaired code **approved=False codes=['approval_missing']**. The repair has no node in the tree.
2. **No vote is lost.** Rule of one: unchanged (1 ≥ 1 either way), and a head with no vote still passes as `governor_required` (probe: approved with no approval at all — pre-existing, not this change). A governor check at another head: `_our_check_at` reads only this head, the `+1` stands for the governor's vote at this head (count 1 approved, count 2 refused) — nothing dropped that could count.
3. **`governor_accounts` empty is refused earlier, not double counted.** `decision._accounts` refuses an absent/empty list with `accounts_unread` ("the project's 'governor' list is absent"), so the probe with an empty governor list and the governor's check listed answers `approved=False codes=['accounts_unread']` — the double count cannot arise.
4. **A misspelled governor account is refused on a check, not on an approval.** The governor named as `svc-bvh-gov` instead of `gh-app:svc-bvh-gov` gives `forged_status` for `governor-bar` (the check's author is not in the list). The one residual path: a **participant approval** by the governor (Bitbucket's shape), where `forged_status` does not apply — a `governor_accounts` entry in a spelling the host does not state would miss the exclusion and count `+1` again. `_accounts` catches only an id listed twice (`account_ambiguous`), never a nickname matched against the host's id.
5. **One counter.** `bar_evaluator.evaluate` is the only place that counts approvals. `decision.py` builds the read and the lists; `bar/approval.py` reads whether the governor's own approval stands (`_seen`) without counting; `gov/bar_hook.py` posts and revokes; `closure_verdict`/`closure_store` do not count approvals; `evidence.required_count` only parses the rule's count string.
6. **The double's retry is harmless.** `platform_double._shared` retries only `PermissionError`, sleeps 10 ms, gives up after 2.0 s and re-raises; it wraps `open` in `save`/`load` and `os.replace`. No other exception is hidden and no test's semantics change (a persistent PermissionError still arrives, at most two seconds later).

## MRG-1#2 verdict

**HOLDS for its own sentence** — a red PR and a green twin, both carrying the owner's approval, on both host forms: the red is refused naming `suites` beside `run_not_success`, the green passes with no reason, and each of the bar's rules (job, run) reds its own reason when cut (`audit-ja16`). It does **not** cover the double count the repair fixes: the scene's rule asks for one approval, so the repair is carried by no node — the gap is the scene's count, not the node's assertions.

DONE

## The lead's correction to finding 1

The repair has a node: `RedGreenTwin.test_a_green_head_without_the_owners_approval_is_refused`
(the rule asks for two approvals, the third PR has no owner's approval). With
`len(counted) + 1` put back it is red on GitHub, `AssertionError: True is not
false : []`, and green with the repair. Finding 1 ran only the first node.
