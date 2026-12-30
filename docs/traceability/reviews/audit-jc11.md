# audit-jc11 — the five parts re-read at 27fbf8c7

Tree: `origin/step/S3-train11` = **`27fbf8c7`** ("Merge commit '5da7b972' (S3-O53) into step/S3-train11"). My own worktree, both `PYTHON*` bytecode names unset, **one test process at a time**, single nodes by discovery with a name filter, a 420 s cap per run, every cut reverted and the node re-run green before the next part.

Registry numbering is 0-based; the table's is 1-based, so each row gives both (`PUB-1a#0` is the table's `#1`).

## part PUB-1a#1 (registry #0) — "count without script rejected"

| | |
|---|---|
| plan's words | part PUB-1a#1: "count without script rejected" |
| the test (the registry's own row, `PublishCount` now dropped at n85) | `packages/arguspilot/tests/test_counts.py::Registration.test_a_count_without_a_script_is_rejected` |
| cut | `packages/arguspilot/counts.py:850` `if not isinstance(path, str) or not path.strip():` → `if False:` |
| red | `FAIL: test_a_count_without_a_script_is_rejected (test_counts.Registration)`, `AssertionError: 'count_script_missing' != 'count_record_invalid'` |
| green again | `Ran 1 test / OK` after the revert |
| verdict | **HOLDS** — and the row now names the node that carries it, as r47 asked |

## part PUB-1a#2 (registry #1) — "R11: a script that mis-totals the control corpus is not registered"

| | |
|---|---|
| plan's words | part PUB-1a#2: "R11: a script that mis-totals the control corpus (duplicates, contrary and unclassifiable rows) is not registered" |
| the tests | `test_s11f_b.py::Corpus.test_a_script_that_mis_totals_is_not_registered`; `test_counts.py::Registration.test_a_script_that_mis_totals_the_corpus_is_not_registered` |
| cut | `packages/arguspilot/counts.py:767` `if found:` (the corpus/derived refusal in `_prove_script`) → `if False:`, and `:772` the generated file's `if found:` → `if False:` — every leg of the one check |
| red | `FAIL: test_a_script_that_mis_totals_is_not_registered (test_s11f_b.Corpus)`, `AssertionError: 0 != 1`; `FAIL: … (test_counts.Registration) (script='wrong_contrary.py')`, `AssertionError: 0 != 1` |
| green again | `Ran 1 test / OK` |
| verdict | **HOLDS** with all legs cut. A green cut stays on record: cutting only the corpus leg (`:767`) leaves both nodes **OK** — the derived corpus catches the same script, so one line is not the rule's root; the docstring now says exactly that ("it proves the script on these files, not the contract"), which is the r42 repair |

## part STO-6#3 (registry #2) — "config naming an unwired scan refused"

| | |
|---|---|
| plan's words | part STO-6#3: a config naming an unwired scan is refused |
| the test | `core/tests/test_project_config.py::Policy.test_an_unwired_scan_is_refused` |
| cut | `core/scan_engine.py:932` `if scan_name not in ENGINES:` → `if False:` |
| red | `FAIL: test_an_unwired_scan_is_refused (test_project_config.Policy)`, `AssertionError: InterfaceRefused not raised` |
| green again | `Ran 1 test / OK` |
| verdict | **HOLDS** — the refusal is the engine's `validate_policy`, reached from the config reader through `interfaces.validate_data_policy`, and the node's own `assertRaises` fails |

## part STO-6#4 (registry #3) — "R24: in-repo fixtures carry no tool output"

| | |
|---|---|
| plan's words | part STO-6#4: in-repo fixtures carry no tool output |
| the test | `core/tests/test_scan_engine.py::FixtureOutputTest` (its `test_a_planted_tool_output_block_is_named`) |
| carrier | now **shipped**: `core/fixture_scan.py`, called by `.github/workflows/ci.yml:150` (`python core/fixture_scan.py --repo . --json`) and listed in `.bvh/prepush.json:62`; the test imports it (`import fixture_scan as fixtures_module`) instead of carrying its own helper |
| cut | `core/fixture_scan.py:44` `HEADERS` emptied (`HEADERS = ()`) |
| red | `FAIL: test_a_planted_tool_output_block_is_named (test_scan_engine.FixtureOutputTest)`, `AssertionError: Lists differ: [] != [('pasted.md', 'function-results')]` |
| green again | `Ran 1 test / OK` |
| verdict | **HOLDS** — the r47 gap is closed: the rule has a product carrier that CI and the pre-push gate both run, and cutting its header list reds the node on its own assertion |

## part LED-4#5 (registry #4) — "after the restart one remote object and one completed row exist"

| | |
|---|---|
| plan's words | part LED-4#5: the landed batch is attributed — its merges are the train's, and the fact survives a restart |
| the tests | `packages/arguspilot/tests/test_wire_d.py::MergedSide.test_a_landed_batch_attributes_its_merges_and_the_fact_survives_a_restart` (the new node); `core/tests/test_remote_writes.py::Crash.test_one_remote_object_and_one_completed_row` (the row half, not cut here) |
| cut | `packages/arguspilot/bar/train.py:102` `_batch_numbers`'s `out = []` … `return out` → an empty answer (a batch's `merges` name no PR number) |
| red | `FAIL: test_a_landed_batch_attributes_its_merges_and_the_fact_survives_a_restart (test_wire_d.MergedSide)`, `AssertionError: Items in the second set but not the first:` |
| green again | `Ran 1 test / OK` |
| verdict | **HOLDS** — the new node is bound to the attribution at `_batch_numbers` (the reader `_train` uses and `_save` writes), and it reds on its own assertion where the "never paged outside" nodes could pass by reading nothing |

## Tally

| verdict | parts |
|---|---|
| **HOLDS** | part PUB-1a#1 (=table #1), PUB-1a#2 (=#2), STO-6#3 (=#3), STO-6#4 (=#4, the r47 gap closed by the shipped `core/fixture_scan.py`), LED-4#5 (=#5) — **5 of 5** |

Two notes, no repairs: PUB-1a#2's root is the **set** of legs in `_prove_script` (one leg alone leaves the nodes green — the docstring now says so); LED-4#5's second named node (`Crash…one_completed_row`) was not cut here, its carrier is `remote_writes._land` (shown under LED-4#6 in audit-jc10 by `remote = None`).

DONE
