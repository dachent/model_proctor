# S-E2Ea, package 1 (lane E2E-A): the three-ticket fixture mission

**What this is.** The fixture mission of plan line 431, as data plus one runner,
on the test-only world: `gov/tick.py` as a process of its own, the durable
tracker, the durable code host, the host server, the plan publisher, the council
replay on recorded outputs, the readiness reader, the settings preflight, the
Done ask, the transition wrapper and the operators' renderers. Nothing is called
in place of a shipped entry point; where no shipped caller exists the state is
red with the step that owes it.

**Files.**
- `packages/arguspilot/tests/fixtures/mission/` — the mission: the CFG-1 target,
  `mission.json`, the plan texts, the two council cases, the settings reads, the
  transition scenes, the three seeded-fault variants.
- `packages/arguspilot/tests/mission_runner.py` — the runner (twelve states, two
  kill states, three faults).
- `packages/arguspilot/tests/durable_code_host.py` — the file-backed code host
  with the merge bar's reads; the `fake` family needs it under `fake_code_host`
  (a path, as `fake_tracker` is one).
- `packages/arguspilot/tests/mission_schema.py`,
  `test_mission_schema.py`, `test_mission_e2e.py` — the schema and its mutants,
  and the one end-to-end CI unit.
- `packages/arguspilot/tests/test_bar_approval_settle.py` — the approval settle's
  product fault over a recorded transport (for S5/WIRE-D).

**Run.**
`python -m unittest discover -s packages/arguspilot/tests -p "test_mission_*.py" -v` and `-p "test_bar_approval_settle.py"`

**Open, by step.**
- WIRE-A: the governor does not yet read settings, bind a run to the published
  plan, ask readiness before a start, or settle a page intent left open by a kill.
  States `preflight-dispatch`, `plan-gate-dispatch`, `blocked-dispatch` and
  `page-settle` are red with those codes.
- S5/WIRE-D: an approval's look-up must answer `Found.kind` `"approval"`; both
  real hosts answer `"pull"`/`"issue"`, so every approval ends `OUTCOME_UNKNOWN`
  (`test_bar_approval_settle.py`).
- The `fake` family's `fake_code_host` key (a path, as `fake_tracker` is one).
