# J-b r25 — O66's custody overwrite rule, O69's TRK-2#0, and the paths parts

The parts in the registry's own numbering: this file's `TRK-2#0` is the registry's `TRK-2#1`, its `STO-3#0` is `STO-3#1`, its `LED-2#2` is `LED-2#3`, its `STO-1#0` is `STO-1#1`, its `STO-1#5` is `STO-1#6`, and its `STO-3#2` is `STO-3#3`.


Base: the clone at `5c94c922`; the O66 branch at `4fb758b4` for (a) and (c); read-only apart from the cuts, each restored in a `finally`, `git status` empty after every batch. One test process at a time. Drivers: `judge/o66_probe.py`, `judge/jb16_cuts.py`, `judge/jb16_cuts2.py`, `judge/jb16_cuts3.py`; raw runs in the judge's scratch output folder. No machine path is quoted below.

## (a) STO-3#0 — the new rule has no carrier in the product

**Plainly: the rule is wired to nothing shipped.** In the whole product the only caller of `paths.resolve` is `harnesses/kimi-code/loop/loopctl.py:203`, and it passes `role=paths.ROLE_OWNER`. The custody rule lives in the **governor** branch (`core/paths.py:311-329`); no product file passes `ROLE_GOVERNOR` anywhere, so the branch is reached only by tests. The writers that actually put bytes in custody do not ask:

- `core/owner_count.py` `_place` (913) replaces the staged file onto `<custody>/<session>/<digest>` with `os.replace` — no `resolve`;
- `core/owner_count.py` `_write_copy` (971), `_hold` (797) and `sweep_staging` (889) write and delete under `<custody>/.staging` — no `resolve`;
- `packages/arguspilot/gov/tick.py` `_sweep_staging` (336) deletes — no `resolve`; `packages/arguspilot/gov/probes.py` `channel_probe` calls `paths.probe_write`, not `resolve`.

The state service, which the plan names as the carrier, protects custody by the **absence of a verb**: `core/tests/test_state_commands.py::CustodyVerb` drives `delete`/`overwrite`/`unlink`/`rename`/`move` into `_validate` and gets `REQUEST_INVALID`; its second half calls `paths.resolve` **directly**, as an agent — a test making the call, not a shipped writer. So the O66 rule is a check with no shipped caller: correct in itself, and today it refuses nothing that the file system would otherwise be asked to do.

**Bypass attempts on the rule's own terms** (a temp custody root, an existing file, `role=governor`, empty manifest diff):

| attempt | result |
|---|---|
| exact path, `write` | refused `custody_manifest_no_diff` |
| upper-case spelling | refused `custody_manifest_no_diff` |
| `..` detour | refused `custody_manifest_no_diff` |
| relative path (cwd inside the tree) | refused `custody_manifest_no_diff` |
| 8.3 short name of the same file | refused `custody_manifest_no_diff` |
| junction pointing at the custody folder | refused `custody_manifest_no_diff` |
| trailing dot / trailing space | refused `custody_manifest_no_diff` |
| `\\?\` verbatim prefix | refused `out_of_root` (a different rule; not a pass) |
| `delete` without the diff | refused (the pre-existing rule) |
| new file in custody | **allowed** (the rule's stated free path) |
| the same path named by the manifest diff | **allowed** |
| any of the above as `role=owner` | **allowed** — the custody rule is the governor's branch only |
| op `replace` / `copy` / `truncate` | `ValueError`: `OPS` is the closed set `read, write, append, overwrite, delete, rename, install`; no such op can be passed |
| race: resolve a new path, create it, write | the resolve answer is stale; the write clobbers — the report names it (`core/paths.py:319-328`), no lock covers the window |

So no spelling reaches the same file past the rule, and no op word escapes it; the ways around it are the role (`owner`/`agent` branches), the unbound file system APIs (`os.replace`, `open`), and the race — all of which are the no-carrier gap, not a hole in the check.

## (b) TRK-2#0 — yes, every TrackerAdapter scenario runs over the shipped adapter

`test_contract_jira.py::OverTheSeam` (the `S3-O69.md` claim) verifies:

- it builds the product's `jira_adapter.JiraTrackerAdapter` with the HTTP double as its seam and the selftest token set (`setUp`), not a stand-in;
- it loops `core/contract_suite.SCENARIOS`, keeps every `TrackerAdapter` one (**seven**), and `UNREACHABLE = ()` — `SkipCall` (a missing seed) is a `self.fail`, not a skip;
- each scenario gets a **fresh** adapter (`contract_suite._fresh`) and its own seeds, so one scenario cannot leave state for the next;
- `ContractError` fails the subTest; any other exception errors it.

Four cuts in `packages/arguspilot/jira_adapter.py`, one per scenario, all red in the node's own words (`Ran 4 tests … FAILED`):

| cut | scenario that fell | the suite's sentence |
|---|---|---|
| `read_ticket` returns `dependencies=()` | dependencies (and the cycle, which reads them) | `PROJ-9 waits for PROJ-3 and its dependencies read []`; cycle: `PROJ-7 depends on [], not on PROJ-8` |
| board paging `start = 0` for every page | every page of the board (and the cycle) | `page 2 repeats page 1 (['PROJ-1', 'PROJ-2'])` |
| the replayed-write guard off | a replayed field write is refused | `one intent key wrote a second value` |
| the done-category filter matches nothing | the tracker conditions (and the companion conditions node) | `the tracker states 'done_statuses' as 'unknown' where the fixture has it 'present'`; `'unknown' != 'present'` |

So the node is not a green by construction: each scenario is load-bearing.

## (c) The parts resting on `core/paths.py`

**Which hashes actually move.** Under the repo's own `test_source_hash` (`core/traceability_report.py:548-577`), a part hashes `core/paths.py` only when its **test file's text** has a top-level `import paths`/`from paths import`. Two parts qualify: **LED-2#2** and **STO-3#0** (both via `core/tests/test_state_commands.py`). The STO-1 parts and STO-3#2/#1 rest on `core/tests/test_paths.py`, which loads the module by `spec_from_file_location("_paths_under_test", …)` and has **no import statement** — so their hash does not move when `paths.py` moves. That is worth saying before any row: the module that carries the whole custody rule sits outside the hash for the parts that test it most directly. I cut those parts anyway, at the same root.

| part | rule file:line | mutation | literal result | verdict |
|---|---|---|---|---|
| part STO-3#0 | `core/paths.py:303-304` agent `if key in _GOV_ONLY: …` → `if False:` | an agent may write custody | `test_custody_delete_and_overwrite_refused` `Ran 1 … FAILED (failures=4)`; `CustodyVerb` `Ran 1 … FAILED (failures=1)` | **red** (the state-verb half is the verb's absence; the resolve half is this rule) |
| part STO-3#2 | `core/paths.py:316-318` the delete/rename custody condition → `if False:` | a governor deletes cited evidence without the diff | `CustodyManifestTest` `Ran 7 … FAILED (failures=3)` | **red** |
| part STO-1#0 | `core/paths.py:297-299` `if found is None: raise out_of_root` → the root is invented | an out-of-root write is allowed | `PathResolveTest` `Ran 20 … FAILED (failures=5)`; `RoutingTest` `Ran 7 … OK` | **red** on its first node; RoutingTest is another clause |
| part STO-1#5 | `core/paths.py:305-306` agent `if key in _GLOBAL:` → `if False:` | an agent installs globally | `PathResolveTest` `Ran 20 … FAILED (failures=2)` | **red** |
| part STO-1#1/#2/#7, STO-3#1 (the probe clause) | `core/paths.py:415-418` `if not path.is_dir():` → `if True:` | every probe records `unknown` without a write | `DirectWriteProbeTest` `Ran 8 … FAILED (failures=3)` | **red** (one cut, four parts' shared node) |
| part LED-2#2 | `core/grant_register.py:696` `_highest_seq(conn, "ticket", ticket_key, …)` → `None` | the revision is no longer per ticket | `Revisions.test_a_change_on_ticket_a_leaves_b_valid` `Ran 1 … FAILED (failures=1)` | **red** |

Every node was `OK` before its cut; the tree was restored and clean after each batch. The two cuts that first matched twice (`paths.py`'s two `_GLOBAL` blocks; two `is_dir()` probes) were re-cut with their distinguishing next line and ran red.

## Counts

- (a) one finding (no carrier), 17 bypass attempts, all accounted for; the race named by the author, not closed.
- (b) 7 scenarios, 7 run, 0 skipped; 4 cuts, 4 scenarios red.
- (c) 6 cuts over 7 parts; every part red on its named node. The hash fact: 2 parts' hashes include `core/paths.py`, 5 rest on a path-loaded test file whose hash does not.
- No repair, no registry change, no commit.

DONE
