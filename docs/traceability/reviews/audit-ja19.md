The parts in the registry's own numbering: the audit's labels are 0-based, so its `#0` is the registry's `STO-1#1`, `#1` -> `STO-1#2`, `#2` -> `STO-1#3`, `#3` -> `STO-1#4`, `#5` -> `STO-1#6`, `#7` -> `STO-1#8`.

# audit-ja19 — STO-1's unchecked parts, fresh readings for the final report

Base: detached at `0ab1077e6f0a0704aaa25f30735410c052ade0db` (`step/S4-train1`, fetched first), clean before and after every run. Merge-base with `f4f8945f`: `f4f8945fa80542af011a63b1382fde38e8100efc` (an ancestor of the base). Reader only: no commit, no push, no network but the fetch, nothing changed in any frozen branch. The tests are not mine (I wrote none of them).

Method: the rule cut at its ROOT in the shipped module (`core/paths.py` and `packages/arguspilot/gov/probes.py`, the modules the launcher and the tick import), one cut at a time, the named test **file** run whole through the same runner (both `PYTHON*` names unset), the file restored with `git checkout --`, `git status` clean, then green again (`test_paths.py` Ran 63 / OK, `test_gov_probes.py` Ran 7 / OK after the last restore).

## The six parts

| part (registry text) | node | cut (file:line) | red line, literally | verdict |
|---|---|---|---|---|
| part STO-1#1 (**#0**) "`paths.resolve()` refuses out-of-root writes for all workers" | `core/tests/test_paths.py::PathResolveTest`, `::RoutingTest` | `core/paths.py:298` — `if found is None: raise … "out_of_root"` made "the scratch root" (`found = ("scratch", table["scratch"])`) | `FAIL: test_out_of_root_write_is_refused (test_paths.PathResolveTest); AssertionError: PathRefused not raised` (also `test_absolute_escape_refused`, `test_parent_traversal_refused`). Governor half, same cut: a probe through `paths.resolve` answers `agent allowed` and `governor allowed`; without the cut both answer `refused -> out_of_root` | **PROVEN**, both halves — agent and governor, the same line |
| part STO-1#2 (**#1**) "the direct write is probed and recorded as refused or possible" | `test_paths.py::DirectWriteProbeTest.test_every_root_recorded` | refused half: `core/paths.py:433` — the refusal's `outcome=_outcome_for(exc)` made `"possible"` | `FAIL: test_a_refused_write_is_recorded_as_refused; AssertionError: 'possible' != 'refused'` | **PROVEN**, both halves |
| | | possible half: `core/paths.py:443` — a successful write's `"possible"` made `"refused"` | `FAIL: test_a_root_recorded_possible_really_wrote; AssertionError: 'refused' != 'possible'`; `FAIL: test_every_root_recorded; AssertionError: 'possible' not found in […]` | |
| part STO-1#3 (**#2**) "agent write into the governor runtime probed and recorded" | `test_paths.py::DirectWriteProbeTest.test_every_root_recorded` (and its two neighbours) | **recorded half**: `core/paths.py:503` — the probe loop skips `gov` | `FAIL: test_every_root_recorded; AssertionError: 'gov' not found in {…}` | **PARTLY** — the "probed and recorded" half is proven by its named node; the "write into the governor runtime" half (the refusal) is carried by `test_gov_runtime_writes_refused`, which is named on **#3**, not on this part. Under the refusal cut (#3 below) this part's node stays green — the probe records a write that the resolver would have let through; the two parts divide the clause |
| part STO-1#4 (**#3**) "agent write into the governor runtime probed and recorded" (second entry) | `test_paths.py::PathResolveTest.test_gov_runtime_writes_refused`, `::DirectWriteProbeTest.test_every_root_recorded`, `packages/arguspilot/tests/test_gov_probes.py::Channel.test_each_channel_has_its_three_statements` | **refusal half**: `core/paths.py:70` — `"gov"` dropped from `_GOV_ONLY` | `FAIL: test_gov_runtime_writes_refused (test_paths.PathResolveTest); AssertionError: PathRefused not raised` (four targets) | **PROVEN**, both halves |
| | | **recorded half**: `packages/arguspilot/gov/probes.py:159` — the gov channel dropped from the probe's channels | `FAIL: test_each_channel_has_its_three_statements; AssertionError: Lists differ: ['state', 'custody', 'governor_stop'] != ['state', 'custody', 'gov', 'governor_stop']` | |
| part STO-1#6 (**#5**) "agent global install denied (OM1-08)" | `test_paths.py::PathResolveTest` (class) | global location: `core/paths.py:305` — the agent's `if key in _GLOBAL` refusal made false | `FAIL: test_global_install_locations_refused; AssertionError: PathRefused not raised`; `FAIL: test_agent_install_refused_tools_and_user_site; AssertionError: 'agent_install' != 'global_install'` | **PROVEN**, both halves |
| | | install operation: `core/paths.py:307` — the agent's `if op == "install"` refusal made false | `FAIL: test_agent_install_refused_tools_and_user_site; AssertionError: PathRefused not raised` | |
| part STO-1#8 (**#7**) "the report states what happened each time" | `test_paths.py::DirectWriteProbeTest.test_every_root_recorded`, `…test_a_refused_write_is_recorded_as_refused` | statement: `core/paths.py:434` — the refusal's `detail` emptied | `FAIL: test_a_refused_write_is_recorded_as_refused; AssertionError: 'PermissionError' not found in ''` | **PROVEN** — the statement half is the cut above; the "each time" half is the same probe loop, red under the `gov`-skip cut (`'gov' not found in {…}`, #2 above), whose node is one of this part's two |

No cut stayed green, so there is no FINDING under the rule that a green cut is one; the one PARTLY is the split of #2 and #3, not a hiding guard.

## The skills folders (before / after)

Names listed in `~/.kimi-code/skills`, `~/.claude/skills`, `~/.codex/skills` before the first run and after the last. The before capture was cut short by my own pipe (a SIGPIPE), so its 63 recorded lines were compared as a prefix — they match the after listing exactly, and the truncated tail was never recorded. No entry was added or removed: the three folders' own modification times (`2026-12-29 11:48`, `2026-12-19 16:44`, `2026-12-22 10:02`) all predate today's runs (10:26), and a folder's times move when an entry is added or removed. No file inside them was written by the tests: the global cases only resolve and refuse, the global probe is `os.access` with `write_attempted: False`, and every install the file made went under the runner's own temp folder.


0ab1077e6f0a0704aaa25f30735410c052ade0db

DONE
