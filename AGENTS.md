# model_proctor

Deterministic control plane for coding agents on Kimi Code CLI: task-owning workers
dispatched through a lean Windows-native `delegate` wrapper, leader-executed verification
with tree-bound acceptance receipts, wire-metered cost accounting, and a pre-registered
evaluation harness. (Formerly kimi_router.)

## Layout

Harness-specific code lives under `harnesses/<harness>/`; everything cross-harness
(`evals/`, `scripts/`, `policy/`, `docs/`, `backlog/`) stays at the repo root. A file
under `harnesses/` reaches repo-level assets only through an explicit `REPO_ROOT`,
never through the harness root.

- `harnesses/kimi-code/delegate/` — the wrapper (`delegate.py`), the single kill authority
  (`killauthority.py`, TOOL-036: sole terminator of delegate-owned worker trees, plus the
  repo-wide `KILL_SITES` registry), live config (`agents.json`), annotated example
  (`agents.example.json`), the skill's seat override (`seat_override.py`: derives a scratch
  roster copy plus an agent map so one dispatch runs a chosen model without touching the
  ACL-hardened roster — the runner inherits `DELEGATE_CONFIG`), tests (`tests/test_delegate.py`,
  `tests/test_seat_override.py`), docs (`README.md`).


- `scripts/` — `extract_log.py` (deterministic wire.jsonl fact extractor + coverage
  manifest; verifier-class, hash-frozen per goal), tests in `scripts/tests/`,
  `install.py` (flat install to `C:\Tools\model-proctor`; writes
  `install-manifest.json` there and refuses — exit 3, `--force` to override — to
  overwrite any installed file that differs from both the repo source and its
  recorded hash, so uncommitted local work is never destroyed silently), and
  `lock_release.py` (the release lock: a deny ACE for the login on the
  governor's release files and their directory, set only when a write attempt
  has been refused; the governor's installer runs it in S7a).
- `harnesses/kimi-code/runner/` — the MVP-001 thin control plane (`runner.py`): frozen task-start lane
  selection, delegate-wrapper dispatch, leader-side verification with tree-bound
  receipts and a config-surface manifest, stagnation switching, append-only task
  records. State, receipts, and sealed verifier payloads live OUTSIDE the workspace
  (`<ws_parent>/.runner-state/<ws>-<hash>/`, override with `--state-dir`, which now
  refuses a path inside the workspace; TOOL-014/017). Dispatch scratch — run dirs,
  isolated homes, the prompt task file — lives under one structured root
  (`C:\Dev\scratch\model-proctor`, override `MODEL_PROCTOR_SCRATCH`) as
  `<root>/{runs,homes}/<dispatch-id>`, and every dispatch start sweeps what no live
  dispatch can still be using (#115). Designs out the frozen
  cascade's trust-boundary defects (#17–#20) rather than patching them.
  Acceptance gate (TOOL-015/016/018): a receipt flagged `tamper_detected` is refused
  rather than annotated; receipts carry `dispatch_seq` and `verifier_argv`, so one
  written before a later dispatch no longer authorises acceptance and a green receipt
  states *what* was verified; the verification contract is pinned at init and verify
  refuses on divergence; `-m` module shadowing is rejected (cmd_verify runs with
  `cwd=ws`, so the workspace is `sys.path[0]`); the git tree signature hashes content,
  not just `git status` letters. `init` refuses to re-baseline an initialized workspace
  without `--reinit`. Budgets have phase semantics (TOOL-033): dispatch `timeout_s`,
  a separate `verify_timeout_s`, and a clock-free monitor phase for detached
  payloads (envelope status `payload_running_detached`); acceptance refuses while a
  detached payload may be in flight, with `accept --allow-detached-payload` as the
  counted override. Payloads may emit progress heartbeats (#105/TOOL-034): the runner forwards
  `--heartbeat-file <state>/heartbeats/<dispatch_id>.jsonl` and `--dispatch-id`
  to the delegate, which injects `DELEGATE_HEARTBEAT_PATH`/`DELEGATE_DISPATCH_ID`
  into the child environment; the drain lands `dispatch_progress` journal
  records, and `status` reports per-dispatch `payload_progress`. Observer
  isolation (#109/TOOL-038): monitor paths read only runner-state and
  payload-emitted files and abstain + report `measurement_degraded` on any
  measurement failure (never kill, never refuse); acceptance paths
  (init/verify/accept) bound every workspace-tree measurement to
  `MEASUREMENT_BUDGET_S` (120s) and fail closed on expiry. Production-runner tasks (TOOL-019) are barred from `flash` absent
  an explicit `lane`, and require fresh `preflight_receipts`. `harnesses/kimi-code/runner/pilot.py` drives
  the loop against real workers and appends an evidence row.
  Tests in `harnesses/kimi-code/runner/tests/`: S1–S8 + git-root cases, `test_production_guard.py`,
  `test_acceptance_gate.py`, `test_tree_signature.py`, `test_verifier_integrity.py`,
  `test_state_boundary.py`, `test_scratch_root.py`.
  The boundary is **tamper-evident against a non-adversarial worker**, not sealed
  against a hostile one — residuals tracked in #40.
- `harnesses/kimi-code/wirewatch/` — Layer 1 of the escalation redesign (2026-10-29):
  `evaluator.py` parses session wires through `scripts/extract_log.py` (never a second
  parser), joins an optional runner journal, and writes `escalations.jsonl` +
  `summary.json`; exit 1 on any stop-severity finding. `--out` must lie outside the
  workspace and outside every input wire's session dir (TOOL-014). Triggers and thresholds
  live in `core/wire_triggers.py`; the regression is `tests/test_smoke_sessions.py` over
  frozen reduced wires in `tests/fixtures/wire/` (regenerate with
  `tests/fixtures/gen_fixtures.py`; durability doctrine — the live `C:\` wires are not a
  dependency). Unmeasurable triggers are reported by name, never silently passed.
- `harnesses/kimi-code/loop/` — the unified session controller loop's seed
  (2026-10-30): `loop_spec.py` (`LoopSpec` + byte-stable `render_prompt`),
  `template.md` (v1 prompt body), `loopctl.py` (`bind` / `verify` / `job0` /
  `advancement` / `clear` / `notify` / `status`), tests, and
  `harnesses/kimi-code/hooks/proctor_advancement_gate.ps1` (host `PreToolUse`
  gate, matcher `Agent`: refuses a subagent spawn while a stop is unresolved or
  Job-0 output is stale). One cron, five jobs in fixed order, escalation as
  Job 0 — never a second cron. Thresholds bind `core/wire_triggers.DEFAULTS`.
  The drift guard is accident detection only; the toast is best-effort and the
  durable channel is on-disk plus re-delivery. Design and limits:
  `docs/unified-loop.md`.
- `harnesses/kimi-code/replay/` — regression replay corpus for the monitoring redesign
  (TOOL-039, #110): recorded incident signatures (`corpus/`, regenerate with `gen_corpus.py`)
  replayed on a simulated clock against the kill predicate — the reference oracle
  (`reference_predicate.py`) today, the #106 production predicate via `production_bridge.py`
  once it exists. Tests in `harnesses/kimi-code/replay/tests/`. Second corpus (S-FX):
  archived harness-session behaviour under `behaviour/` — one case per file, rows of
  provenance (file id, offset, sha256) plus an enumerated shape and no text; generated by
  `extract_behaviour_corpus.py` from an archive kept in custody, recomputed by
  `verify_behaviour_provenance.py`, and replayed against `behaviour_reference.py`.
- `policy/delegation-policy.md` — superseded Phase-2 dynamic-routing research policy.
  It is retained for provenance only; it is not production authority and no installed
  skill is derived from it.
- `evals/` — benchmark harness: `cases.yaml` (42 cases: 20 v1 tune/holdout + 2 showcase +
  10 v2 + 10 v3 quality sets),
  `fixtures/` (deterministic project generators), `run_eval.py` (A/B/C runner), `report.py`
  (scorecard), `skills/{A,B,C}/` (config isolation skill dirs for `--skills-dir`), and the tracked
  evidence set (`results.jsonl`, `results-metered.jsonl`, `blinding-key.json`, `scorecard.md`).
- `.orchestrator/tmp/` — session scratch. Ephemeral by doctrine: deleted 2026-08-25 (DOC-002,
  issue #25); anything worth keeping must be committed or filed as an issue first.

## Commands

- Wrapper tests: `python -m unittest discover -s harnesses/kimi-code/delegate/tests -v`
- Extractor tests: `python -m unittest discover -s scripts/tests -v`
- Escalation evaluator (wirewatch): `python -m unittest discover -s harnesses/kimi-code/wirewatch/tests -v`;
  run it with `python harnesses/kimi-code/wirewatch/evaluator.py <wire.jsonl...> [--journal <journal>] --out <dir>`
  (exit 1 on any stop-severity finding; the extractor's freeze manifest is
  `scripts/extract_log.freeze.json` and its test fails until a change is re-reviewed)
- Runner smoke suite (MVP-001): `python -m unittest discover -s harnesses/kimi-code/runner/tests -v`
- Unified loop: `python -m unittest discover -s harnesses/kimi-code/loop/tests -v`;
  bind a session with `python harnesses/kimi-code/loop/loopctl.py bind --spec <spec.json>
  --workspace <proctored workspace>` (prints the exact CronCreate arguments), run Job 0 with
  `... loopctl.py job0 --state-dir <state>`, and read `docs/unified-loop.md` before registering
  the `PreToolUse` advancement gate (that edit is a decision-seat step) — the hook blocks
  subagent spawns while a stop is unresolved or Job-0 output is stale
- Replay corpus (TOOL-039): `python -m unittest discover -s harnesses/kimi-code/replay/tests -v`
- Contract parity (core vs Kimi, exhaustive lane table): `python -m unittest discover -s core/tests -v`
- Delegate a task: `python harnesses/kimi-code/delegate/delegate.py --agent <name> --workspace <path> --task "<text>"`
- Timeout stack report/preflight (#108): `python harnesses/kimi-code/runner/runner.py timeouts --task <task.json>`
  (every knob in one JSON report — delegate self-abort, delegate ceiling, stall-guard
  ladder, runner breaker, termination-request window, pilot breaker; exit 1 with named
  violations on an inverted stack)
- Extract a session log: `python scripts/extract_log.py <wire.jsonl...> --out <dir>`
- Rebuild watch: `python evals/meter.py --rebuild-watch <hours>`
- Eval self-test: `python evals/run_eval.py --self-test`
- Eval scorecard: `python evals/report.py`
- Pricing contract (Flash/Fast tier relations, dated catalog pins): `python -m unittest discover -s evals/tests -v`
- Verifier error over committed rows: `python evals/verifier_error.py [--json]`
  (free — no model runs; read `evals/PREREG-verifier-error.md` for the decision
  rule before interpreting the output, and never quote a rate without its
  denominator)
- Real-dispatch pilot: `python harnesses/kimi-code/runner/pilot.py --cases <id> --lane <lane> --max-dispatches 1`
  (spends real tokens)
- First-pass reliability (q) from ledger/eval rows: `python evals/q_report.py <rows.jsonl>...`
  (free — the ledger is the q instrument; see README "The routing break-even")
- CI: GitHub Actions runs every suite on `windows-latest` on push/PR to main
  (`.github/workflows/ci.yml`, HARNESS-004 #70) — the control plane is
  Windows-native; green on ubuntu would lie

- `core/paths.py` — the one write-path source (STO-1) and the agent-file
  allowlist (CTL-8). `resolve(op, target, role)` refuses every write outside a
  declared root, an agent write into `state\`/`custody\`/`gov\`, a global install,
  and any agent rule file other than this repo's root `AGENTS.md`;
  `probe_roots()`/`probe_channels()` record what a direct write actually does
  (refused or possible) rather than assuming it. `core/outbound_scan.py` is the
  scanner call interface, fail-closed until S1b wires the engine.
- `core/decisions.py` — the shared decision core: lane table, failure fingerprints,
  stagnation thresholds, scope matching, verification-affecting set. Every harness
  calls it rather than reimplementing. Contract v1, spec in
  `policy/HARNESS_CONTRACT.md`; `core/tests/test_kimi_parity.py` enumerates the full
  lane truth table against `runner.lane_for`.
- `core/task_schema.py` — the shared task-file schema (#83 M0): strict types,
  known feature keys only, no string booleans (A12). Every harness validates
  task files through it at the command boundary; the kimi runner resolves it
  in both repo and flat-install layouts (`runner._task_schema`).
- `core/timeout_stack.py` — the one timeout sizing authority (#108 TOOL-037):
  margin constants and derived ceilings (delegate ceiling, runner breaker,
  pilot breaker) plus `validate_stack`. Harnesses import it; nothing
  re-derives a timeout margin.
- `core/wire_triggers.py` — the escalation triggers (T2/T5/T6/T8/T9/T10/T14),
  pure and stdlib-only over `extract_log` facts plus an optional runner journal.
  A frozen `Thresholds` dataclass holds every constant (stagnation counts bind
  `core/decisions.py`, never re-derive it). `evaluate(facts, journal, cfg)` is
  per wire; `evaluate_session(facts_list, ...)` carries the cross-wire triggers
  (T8's branch generations are a repository fact, not an agent fact).


## Conventions

- **Agent rules live only in this root `AGENTS.md` (CTL-8).** A harness write to
  any other agent rule file — a global `~/.claude` or `~/.kimi-code` file, a
  target repository's `AGENTS.md`/`CLAUDE.md`, or a nested one in this tree — is
  refused by `core/paths.py::resolve`, for every role. Owner and governor may
  write this file; a worker may not. CI enforces the same rule:
  `core/tests/test_agent_files.py` scans the tree and fails when a step adds an
  `AGENTS.md`/`CLAUDE.md` anywhere else, so the rule arrives as a red suite, not
  a review note. Onboarding leaves every target agent file unchanged.
- **Durability doctrine (owner directive 2026-08-25):** everything on `C:\` is ephemeral. Only
  content stored on GitHub is durable or referenceable; anything else must be
  cloneable/reproducible/derivable from the repo. Session scratch, run envelopes, and local configs
  either get committed, get filed into issues, or are treated as disposable.
- Python 3.10, standard library only for control-plane logic. Harness *adapters*
  may use the harness's native runtime where measured startup cost requires it,
  and must contain no policy (see `policy/HARNESS_CONTRACT.md`).
- No git mutations without explicit user confirmation. Repository creation on this workstation must
  use `New-CentralGitRepo.ps1` (centralized Git policy); never raw `git init`.
- Durable installs follow workstation policy: tools to `C:\Tools\model-proctor\`, the Kimi skill to
  `%USERPROFILE%\.kimi-code\skills\`, each with explicit user confirmation.
- Eval fixture runs live outside cloud-synced folders (default: `C:\Dev\bootstrap-state\model-proctor\evals\runs\`;
  historical metered rows keep their original `kimi-router` paths — the evidence record is immutable).
- Live Kimi orchestration authority is `harnesses/kimi-code/runner/` plus
  `harnesses/kimi-code/skill/model-proctor/SKILL.md`. Do not use
  `policy/delegation-policy.md` as live routing policy; it is a superseded research artifact.
- All work on this tool is managed via the GitHub Issues backlog at
  `dachent/model_proctor` (owner directive 2026-08-14; repo renamed from
  `dachent/robot_lockstep_ballast` → `kimi_router` → `model_proctor` 2026-08-25, old URLs redirect): every unit of work is an
  issue with
  a `[AREA-NNN]` key, `priority:now|next|parked` labels, a `## Blocked by` section, and a non-empty
  `## Final evidence and handoff` before closing. Parked items carry an explicit activation trigger.

## Ported rules (argus-pilot, S-IMP)

The `packages/arguspilot/` modules are ported from `dachent/argus-pilot` at the SHA
recorded in each module's header. These rules come with them and bind this
repository:

- Python 3.10, standard library only. Every test directory is listed in
  `.github/workflows/ci.yml`, and `docs/baseline/baseline.json` carries the floor.
- No secret value in any file, log, commit, archive or prompt. Provider keys are
  named by an environment variable, never written as a literal.
- A ported module's scaffold selftest runs only inside this checkout, with
  `TEMP`/`TMP`/`TMPDIR` redirected to a scratch directory; never against live
  state directories.
- A merged step is `MERGED, pending acceptance`. Acceptance belongs to the owner
  and needs each acceptance item's receipt; a merge, a green build or a proxy is
  never evidence of it.
- Council and disproof modules are not part of this repository. The acceptance
  path imports none of them, and the bar evaluator reads no council row or finding.

## Status

Research artifact frozen at commit 6095695 (2026-08-13). Governance decision: dachent/model_proctor #16. Installed skill: `model-proctor` (live policy). `static-cascade` was removed from the repo and from the user skill namespace on 2026-09-25 per owner directive (supersedes the #16 retention); its history remains in the git history and in the README's research-lineage sections.
