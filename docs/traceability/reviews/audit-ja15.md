# audit-ja15 — the six launch-gate parts at 40f2d087, and the two new Shipped nodes

Tree: my own clone, detached at `step/S3-train12` = `40f2d087` (PR 207), clean before and after every run. One cut per part at the rule's root in the shipped module (`packages/arguspilot/launch_gate.py`, `core/hooks_check.py`, `core/preflight.py`), the named node run alone through `review/m83.sh`, the file restored with `git checkout --`. Table: `judge/audit-ja15.py`. One test process at a time.

## Findings

1. **The two new Shipped nodes do turn red for the right reason, and they are separate.** With the readings comparison cut (`if mismatches:` → `if False and mismatches:`), `test_the_shipped_command_refuses_bad_readings_in_a_proven_tree` Ran 1 \| **FAILED** — `AssertionError: 0 != 4` (the launch passed with the bad readings), while `test_the_shipped_command_refuses_a_tree_without_a_hook_by_name` Ran 1 \| OK. With the hook's code refusal cut (`_hooks`: `if hook.code is not None and hook.code not in hooks_check.NO_REPOSITORY:` → `if False and …`), the hook node Ran 1 \| **FAILED** — `AssertionError: False is not true : the refusal does not name the hook's own code (hooks_path_unset): ["hook_not_shipped: …"]`, while the readings node Ran 1 \| OK. Each node carries its own rule.
2. **The caller's belt has no carrier.** `require_launch`'s `if report["hooks"].get("ok") is not True: raise LaunchRefused("hooks_refused", …)` is dead code: cut to `if False`, both Shipped nodes stay green (Ran 1 each, OK) — every hook refusal is raised inside `_hooks`. The belt only states a second time what `_hooks` already enforced.
3. **The hook rule is two-layered.** With `_hooks`'s code refusal off, the unset-hooksPath launch is still refused — as `hook_not_shipped` — by `hooks_check.hook_is_shipped`. `MRG-4#1`'s node reds on the code word (`'hooks_path_unset' not found in "hook_not_shipped: …"`), not on the refusal.
4. `part RUN-5#1`'s cut shows the order: with `preflight.check` answering no mismatches, the shipped command still refuses, but as `hooks_refused` (`'hooks_refused' != 'preflight_refused'`) — the node asserts the readings code, so it reds on the right word.

## The table

| part | cut (file:line) | red node and its own line | verdict |
|---|---|---|---|
| part CTL-4#1 | `core/hooks_check.py:354,357` — `read_config`'s two `hooks_path_unset` answers made "configured" | `Hooks.test_an_unset_hooks_path_refuses_the_launch` Ran 1 in 4.597s \| **FAILED** — `'hooks_path_unset' not found in 'hook_missing: pre-push is not installed'`; `Config.test_an_unset_hooks_path_is_refused` Ran 1 in 4.991s \| **FAILED** — `'hook_missing' != 'hooks_path_unset'` | **HOLDS** (both the check and the launch node) |
| part MRG-4#1 | `launch_gate.py:243` — `_hooks`'s hook-code refusal made false | `Hooks.test_an_unset_hooks_path_refuses_the_launch` Ran 1 in 6.766s \| **FAILED** — `'hooks_path_unset' not found in "hook_not_shipped: the hook in force is not the harness's own. …"` | **HOLDS at the code** — the launch stays refused; the second layer (`hook_is_shipped`) answers |
| part RUN-1#1 | `launch_gate.py:342` — `if missing_credentials:` made false | `Credential.test_a_missing_credential_fails_before_launch` Ran 1 in 40.407s \| **FAILED** — `LaunchRefused not raised` | **HOLDS** |
| part RUN-1#2 | `launch_gate.py:337` — `if missing_producers:` made false | `Surfaces.test_an_enabled_surface_without_a_producer_refuses` Ran 1 in 39.735s \| **FAILED** — `LaunchRefused not raised` | **HOLDS** |
| part RUN-1#3 | `launch_gate.py:329` — `if mismatches:` made false | `Shipped.test_the_shipped_command_refuses_bad_readings_in_a_proven_tree` Ran 1 in 39.072s \| **FAILED** — `AssertionError: 0 != 4` (exit 0, not EXIT_REFUSED); the hook-without-a-hook node Ran 1 \| OK | **HOLDS** — the readings rule is this node's own, and the tree-without-a-hook case is untouched |
| part RUN-5#1 | `core/preflight.py:119` — `check` returns `[]` | `Refusal` Ran 1 in 0.736s \| **FAILED** — `'hooks_refused' != 'preflight_refused'`; `CheckTest` Ran 9 in 0.043s \| **FAILED** — `LockRefused not raised` | **HOLDS** — both the class and the preflight node |

Cross-check rows (the two new Shipped nodes, each under both cuts): in finding 1 above; the runs are `RUN-1#3` (readings cut: A red, B green) and `X-hook-cut` (hook-code cut: B red, A green).

Tree after the last run: clean, at `40f2d087`.

DONE
