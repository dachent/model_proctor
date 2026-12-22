# S1a step plan: paths, scan stub and release lock

Step `S1a` of the harness v3 build (plan 4.3 row S1a; scope
`docs/g0/scopes/S1a.md`). Branch `step/S1a` from `integration/s1`.

## Lane split (2 lanes, as the scope fixes)

| Lane | Work package | Owns |
|---|---|---|
| A | Path resolver `paths.resolve()`, the fail-closed `outbound_scan` stub, roots set up and probed, the release-lock script | STO-1 (row 64, R9 row), STO-3 (row 12), STO-6 (stub leg), 5.1 STO-1 row |
| B | Global and target agent files outside the allowlist, and the CI rule | CTL-8 (5.1 row), scope "Global and target agent files outside the allowlist" warranties |

Both packages are delivered in this branch; the split names which tests and
files belong to which.

## New file paths (the plan gives none)

| Path | What | Lane |
|---|---|---|
| `core/paths.py` | the one write-path source: roots, `resolve()`, the agent-file allowlist, the root/channel probes, the repo scan for foreign agent rule files | A and B |
| `core/outbound_scan.py` | the scanner call interface, fail-closed stub (refuses every outbound write until S1b wires the engine) | A |
| `scripts/lock_release.py` | the release-lock script (the one ACL of the plan), run by the governor's installer in S7a | A |
| `core/tests/test_paths.py` | resolver, roots probe, runner/install defaults | A |
| `core/tests/test_outbound_scan.py` | stub refuses; injected scanner is the wiring seam | A |
| `core/tests/test_agent_files.py` | allowlist and the CI rule (repo scan) | B |
| `core/tests/test_paths_gate.py` | the hook resolves its loop root through `paths` | A |
| `scripts/tests/test_lock_release.py` | controls/locked/locked-with-owner-full-control, refused or recorded | A |

Changed existing files (as the scope allows): `harnesses/kimi-code/runner/runner.py`,
`scripts/install.py`, `harnesses/kimi-code/hooks/proctor_advancement_gate.ps1`,
`AGENTS.md`; baseline counts in `docs/baseline/baseline.json` and
`docs/baseline/TEST_BASELINE.md` (tests were added).

## Acceptance item -> test

| Acceptance item (scope "Done when" / plan row) | Test |
|---|---|
| STO-1 row 64: `paths.resolve()` refuses out-of-root writes for all workers (**PARTIAL overall: routing**, see below) | `test_paths.PathResolveTest.test_out_of_root_write_is_refused`, `test_absolute_escape_refused`, `test_parent_traversal_refused`, `test_agent_ignores_environment_overrides`, `test_ads_stream_path_refused_for_agent`, `test_loop_state_is_governor_only` |
| STO-1 row 64: the direct write is probed and recorded as refused or possible | `test_paths.DirectWriteProbeTest.test_every_root_recorded`, `test_channel_probe_records_each_transport`; the lane run records the real paths in the report |
| STO-3 row 12: agent delete and overwrite in custody denied (through the state service later; the resolver now) | `test_custody_delete_and_overwrite_refused` |
| R9 STO-1: agent write into `gov\` (code, venv, pycache) denied | `test_gov_runtime_writes_refused` (`code`, `venv`, `__pycache__/*.pyc`) |
| R9 STO-1: agent write into `state\*-shm`/`-wal` denied | `test_state_wal_and_shm_refused` |
| R9 STO-1: agent install into `C:\Tools` or a user-global pip/npm location denied | `test_agent_install_refused_tools_and_user_site`; probe records the direct outcome |
| 5.1 STO-1 row: control file (works), locked file (refused), locked file with OWNER RIGHTS full control (refused), report states each | `scripts/tests/test_lock_release.py` (three tries; on an elevated runner the refusal is recorded as possible and not failed, per the row) |
| STO-6 stub leg: an outbound write is refused by the stub | `test_outbound_scan.test_stub_refuses_every_write`, `..._permissive_policy_also_refused`, `..._scanner_error_refuses`, `..._injected_scanner_is_the_seam` |
| CTL-8: a write to a global agent file is denied | `test_agent_files.test_allowlist_refuses_global_agent_files`, `..._target_agent_files` |
| CTL-8: an added `CLAUDE.md` turns CI red (with S4) | `test_agent_files.test_repo_has_no_foreign_agent_rule_files`, `test_cli_scan_fails_on_nested_claude_md` |
| scope: roots set up and probed | `test_paths.RootsTest.test_ensure_creates_each_root`, `DirectWriteProbeTest.test_every_root_recorded`; the lane run records the real probe |
| scope: hard-coded roots replaced | `test_paths.test_runner_defaults_come_from_paths`, `test_install_defaults_come_from_paths`, `test_paths_gate.test_gate_resolves_loop_root_through_paths` |

## STO-1 status: PARTIAL at S1a, updated by S1b (routing)

`paths.resolve()` is the write-path decision function, and it is on the shipped
paths of `install.py` (every destination), the advancement gate (its loop root
and loopctl) and the release-lock guard. **S1b added `paths.resolve_scratch()`**
— the dispatch scratch class guard — and put it on the two callers that create
per-dispatch state (`delegate.scratch_dir`, `runner.scratch_root`), so S1a's two
"no" rows for the scratch class became "yes":

| Write | Where it goes | Routed? |
|---|---|---|
| Installer destinations (tools, skills, manifest) | paths roots, owner role | yes |
| Advancement-gate loop root and loopctl | paths roots (read) | yes |
| Release-lock targets | `gov` root, validated | yes |
| Runner dispatch scratch (`<scratch>/runs`, `<scratch>/homes`, taskfiles) | `paths.resolve_scratch()` on the root (S1b); children inherit the checked root | **yes (root)** |
| Delegate run dirs and child homes (`<scratch>/runs`, `<scratch>/homes`, and a caller's `--child-home`) | `paths.resolve_scratch()` on the base, on the dispatch path, and on `--child-home` (S1b: an outside home is refused as `out_of_scratch`, tested by `test_delegate.TestChildHomeRouting`) | **yes** |
| Delegate atomically written files inside them (`detach_spec.json`, `home-seed.json`, `skills.pins.json`) | inherit the checked run dir / home | **yes (inherited)** |
| Runner state, receipts, sealed payloads (`--state-dir`, else `<ws_parent>/.runner-state`) | outside the plan 3.4 declared roots; `--state-dir` is an arbitrary operator path | **no — S2** |
| `loopctl` state files | S2 moves them onto `control.db` | no — S2 |
| `seat_override.py` scratch root, `pilot.py` out/sessions/tool paths | their own files; no owner assigned at S1a | no — S2 planning |

STO-1 remains **PARTIAL**, not PASS. What is routed: every class root a worker
writes through the resolver or the scratch guard, and every file under them.
What is not, and why: the runner's **state dir, receipts and sealed payloads**
have no declared storage class yet — plan 3.5 moves runner-written receipts to
the governor (LED-3) and their state onto `control.db` in S2, so routing them
now would declare a class the storage contract does not have; `loopctl` state
goes to `control.db` in S2; `seat_override.py` and `pilot.py` have no owner
assigned (S1a report, item 4). None of them is claimed as routed.

S1b also closed the two findings S1a carried: a caller-supplied `roots_table`
can no longer move a governor-only or global root for the agent role
(`paths.table_for`; the ephemeral classes stay movable), and a colon in a middle
path component raises `PathRefused("ads_path")` instead of `IndexError`.

## Not in this step (stated, not worked around)

- The scan engine, sweeper and dry-run sandbox: S1b.
- The state service: S2. The resolver refuses first; the state-service refusal
  and its tests are S2's.
- The governor, its installer and the real release files: S7a. The lock script
  is written and tested here on a temporary directory; it is not applied to any
  real governor release.
- `a planted .pyc is never imported by the governor`: no governor exists before
  S7a. The S1a side (a write into `gov\`, including a `.pyc`, is refused and
  probed) is delivered; the import half is carried to S7a and recorded.
- Home seeding, the detach spec and the verifier environment: S1b (STO-4).

## Method

Tests are written first and run against the unmodified tree (red), then the
modules are added. Baseline counts rise; no test, gate or CI check is
weakened, skipped or deleted.
