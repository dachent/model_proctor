The words are the registry's own, and the node is one the audit adds.

# audit-lead22 - one cut by the lead, 2026-12-30

Own detached checkout at `a8841d52141fa17f58396fe27bc3d263f2a8436d`. The lead wrote neither the test nor the code. Whole file, both `PYTHON*` names unset, one process.

| part | text | node | cut | red line, literally | verdict |
|---|---|---|---|---|---|
| part CTL-6#1 | "uncalibrated blocking gate refused" | `core/tests/test_gate_calibration.py::Cli.test_the_cli_exits_one_on_a_missed_rejection` | `core/gate_calibration.py:223`, `evaluate_all`, the function behind the shipped command and behind `control_registry --check`: `bad = [verdict for verdict in blocking if not verdict["calibrated"]]` made `bad = []` | `FAIL: test_the_cli_exits_one_on_a_missed_rejection (test_gate_calibration.Cli)`, `AssertionError: 0 != 1`, Ran 20 tests, failures=1; before and after the cut Ran 20 tests, OK | **PROVEN WITH this node ADDED** |

Limit: `control_registry --check` calls the same function, but no node goes red through that door. `require_blocking` has no product caller.
