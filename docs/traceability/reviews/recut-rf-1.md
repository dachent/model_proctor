Head 603bedad94f5b45f8668a83cae2116b8e9bd23c4

| id | text | node(s) | cut | literal red line | verdict |
| --- | --- | --- | --- | --- | --- |
| part AB-1#9 | "shared state changed by A is restored before B, and a failed restore stops B" | core/tests/test_proof1_ab_restore.py::Restore.test_the_changed_bytes_are_back_before_b_may_start<br>core/tests/test_proof1_ab_restore.py::Restore.test_a_restore_that_cannot_be_made_stops_b_and_withdraws_nothing | cut: packages/arguspilot/ab_spec.py:446 (`put_back = ab_files.restore_state(path, snapshot, repo, record)` -> `put_back = {"files": []}`), reached by `ab_spec.py --spec … --stage before_b` | `AssertionError: b'A wrote its own row here\n' != b'the shared ledger, as A found it\n' : A's row is still in the shared state when B starts`<br>`AssertionError: 0 == 0 : {`<br>The second assertion expected a nonzero exit for the corrupted snapshot. The command returned `"may_start_b": true`. | PROVEN |

DONE
