45e4724bde896e9d14108c99b24656df45994f72

| id | text | node(s) | cut | literal red line | verdict |
|---|---|---|---|---|---|
| part GOV-4#1 | 0 processes and tasks remain | packages/arguspilot/tests/test_gov_stop_env.py::Edges.test_one_being_cleared_away_is_gone_and_a_live_one_is_not<br>packages/arguspilot/tests/test_gov_stop_env.py::Edges.test_one_that_exited_after_the_scan_is_not_quiet<br>packages/arguspilot/tests/test_gov_stop_env.py::SessionWork.test_the_session_s_own_work_is_named_then_ended_by_its_id<br>packages/arguspilot/tests/test_gov_stop_env.py::Hold.test_a_hold_on_the_stop_action_ends_it_too<br>packages/arguspilot/tests/test_gov_stop_env.py::Edges.test_a_child_born_after_the_scan_is_still_seen | Exit code — treat every successful query as proof of exit, including 259.<br>Survivor — discard a match that exited during read-back.<br>Find — discard matched identities.<br>Name — write PID zero.<br>End — skip termination.<br>Abort — enable termination on abort.<br>Second scan — reuse the first table. | Exit code — AssertionError: 'skipped' != 'unreadable'<br>Survivor — AssertionError: Lists differ: [] != [{'kind': 'env_session', 'pid': 33924}]<br>Find — AssertionError: 52908 not found in [] : no pass names the process carrying the lane's own id (52908): the stop read a helper it could not see<br>Name — AssertionError: 37988 not found in [0] : no pass names the process carrying the lane's own id (37988): the stop read a helper it could not see<br>End — AssertionError: 'given_up' != 'closed'<br>Abort — AssertionError: Lists differ: [] != ['s7a/lane-a']<br>Second scan — AssertionError: Lists differ: [] != [58564] | PROVEN |
| part GOV-4#2 | for a lane in a host session by the host's cancel and the read-back S3 established, GOV-4 | packages/arguspilot/tests/test_survivors_background.py::Background.test_the_cancel_takes_the_session_s_background_work<br>packages/arguspilot/tests/test_f49_cancel_agent.py::TwoAgents.test_a_cancel_for_one_agent_leaves_another_agent_running<br>packages/arguspilot/tests/test_gov_host_tree.py::HostTree.test_the_killer_still_takes_a_launcher_s_row<br>packages/arguspilot/tests/test_gov_upkeep.py::Cancel.test_the_stop_ends_the_tree_the_launcher_recorded | Turn off include_background. Separately omit the agent ID. | Background — AssertionError: 'given_up' != 'closed'<br>Agent — 'main' : the cancel named no agent, so it names every agent of the session: [None] | PROVEN |

The part GOV-4#2 row repeats the round-6 reading at 83d15056cf2bfa3c194dccc68c84cc837fa59abf.

## ROUND

No false quiet reproduced on this head. Four independent probes went through the governor with unique session IDs, repository host and tracker doubles, and a process table restricted to this reader’s throwaway processes.

| Condition | Observed result |
|---|---|
| Live carrier and exited peer, both with an injected environment-read failure | Windows returned exit code 259 for live PID 57432 and 37 for exited PID 41148. The scan counted exactly one unreadable process. Abort and cancel stayed open. The tree pass reached given_up with 57432 still alive, proven.quiet=False and one owner page. |
| Both the environment read and exit-code query failed for the live carrier | The exited peer still returned 37. Live PID 52256 remained unreadable through all three passes. Final row: given_up, proven.quiet=False, one owner page. Removing the injected faults made the fresh scan identify 52256 by its session ID. |
| Three tagged peers exited after enumeration, with codes 0, 37 and 259; a fourth kept running | With native reads, the scan returned {'pids': [34924], 'read': 1, 'unreadable': 1}. Abort named 34924 and stayed open. Cancel closed only after 34924 was dead. |
| Tagged process created suspended, with native reads | Abort named PID 59964 and left it alive with proven.quiet=False. Cancel ended it and then reported quiet. |

## LIST

All six round-8 cut sites moved nine lines in gov/stop.py. Find moved 441 → 450, name and survivor 663 → 672, end 871 → 880, abort 795 → 804, and the second table 874 → 883. All six prior cuts still stand. Each cut, including the new exit-code cut at line 344, returned exit 1. After each restoration the identical node returned exit 0. The recorded round-8 scan timing limit still applies. Final checkout status was clean.

accept

DONE
