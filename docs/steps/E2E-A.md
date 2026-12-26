# S-E2Ea, package 1 (lane E2E-A): the three-ticket fixture mission

**What this is.** The fixture mission of plan line 431, as data plus one runner,
on the test-only world: `gov/tick.py` as a process of its own, the durable
tracker, the recorded platform (`platform_double.py`) behind the bar's real
hosts, the host server, the plan publisher, the council replay on recorded
outputs, the readiness reader, the settings preflight, the Done ask, the
transition wrapper and the operators' renderers. The guards are wired
(WIRE-A/WIRE-E), so every state is green; a seeded fault falsifies the guard it
shows and the state goes red for its own code.

**Files.**
- `packages/arguspilot/tests/fixtures/mission/` — the mission: the CFG-1 target,
  `mission.json`, the plan texts, the two council cases, the settings reads, the
  transition scenes, the three seeded-fault variants.
- `packages/arguspilot/tests/mission_runner.py` — the runner (thirteen states,
  two kill states, three faults, one host variant per run).
- `packages/arguspilot/tests/platform_double.py` (S5's, unchanged) — the one
  double of both code hosts; the bar is driven through `bar/hosts.py`'s real
  adapters over it, in both dialects.
- `packages/arguspilot/tests/mission_schema.py`,
  `test_mission_schema.py`, `test_mission_e2e.py` — the schema and its mutants,
  and the one end-to-end CI unit (both host variants, each from an empty folder).
- `packages/arguspilot/tests/test_bar_approval_settle.py` (S5's, inverted) — an
  approval on a real host confirms.

**Run.**
`python -m unittest discover -s packages/arguspilot/tests -p "test_mission_*.py" -v`
and `-p "test_bar_approval_settle.py"`.

**The faults falsify their guard.**
- `blocked-dispatched`: the tracker's link `DEMO-13 -> DEMO-14` is dropped, so
  the board offers a ticket the mission's data says is blocked.
- `unpublished-plan`: a plan row, a current event and a council PASS are inserted
  directly, so the gate passes a plan with no publish attempt behind it.
- `duplicate-write`: the occurrence number a page's key is minted from is raised,
  so one condition gets two comments.

**Open.**
- S5/WIRE-D: the GitHub host's `approvals_at` reads reviews while `approve` posts
  a check, so `approve_one`'s re-read answers `approval_unread` although
  `lookup_by_key` finds the approval. Recorded in the bar reading, not hidden.
