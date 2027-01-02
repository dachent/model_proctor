bd4626e97ac4b045259b1e2a13699ab6926d63a6

| id | text | node(s) | cut | literal red line | verdict |
|---|---|---|---|---|---|
| part GOV-4#1 | 0 processes and tasks remain | packages/arguspilot/tests/test_gov_stop_env.py::Edges.test_one_being_cleared_away_is_gone_and_a_live_one_is_not<br>packages/arguspilot/tests/test_gov_stop_env.py::Edges.test_one_that_exited_after_the_scan_is_not_quiet<br>packages/arguspilot/tests/test_gov_stop_env.py::SessionWork.test_the_session_s_own_work_is_named_then_ended_by_its_id<br>packages/arguspilot/tests/test_gov_stop_env.py::Hold.test_a_hold_on_the_stop_action_ends_it_too<br>packages/arguspilot/tests/test_gov_stop_env.py::Edges.test_a_child_born_after_the_scan_is_still_seen | Governor SID — remove the requirement that it be known.<br>Helper SID — separately remove that requirement.<br>Survivor — discard a match that exited during read-back.<br>Find — discard matched identities.<br>Name — record PID zero.<br>End — skip termination.<br>Abort — enable termination on abort.<br>Second scan — reuse the first table.<br>Exit code (round 10) — count any successful exit-code query as exit. | Governor SID — AssertionError: 'skipped' != 'unreadable'<br>Helper SID — AssertionError: 'skipped' != 'unreadable'<br>Survivor — AssertionError: Lists differ: [] != [{'kind': 'env_session', 'pid': 14972}]<br>Find — AssertionError: 55776 not found in [] : no pass names the process carrying the lane's own id (55776): the stop read a helper it could not see<br>Name — AssertionError: 42996 not found in [0] : no pass names the process carrying the lane's own id (42996): the stop read a helper it could not see<br>End — AssertionError: 'given_up' != 'closed'<br>Abort — AssertionError: Lists differ: [] != ['s7a/lane-a']<br>Second scan — AssertionError: Lists differ: [] != [59128]<br>Exit code (round 10) — AssertionError: 'skipped' != 'unreadable' | PROVEN |
| part GOV-4#2 | for a lane in a host session by the host's cancel and the read-back S3 established, GOV-4 | packages/arguspilot/tests/test_survivors_background.py::Background.test_the_cancel_takes_the_session_s_background_work<br>packages/arguspilot/tests/test_f49_cancel_agent.py::TwoAgents.test_a_cancel_for_one_agent_leaves_another_agent_running<br>packages/arguspilot/tests/test_gov_host_tree.py::HostTree.test_the_killer_still_takes_a_launcher_s_row<br>packages/arguspilot/tests/test_gov_upkeep.py::Cancel.test_the_stop_ends_the_tree_the_launcher_recorded | Turn off include_background. Separately omit the agent ID. | Background — AssertionError: 'given_up' != 'closed'<br>Agent — 'main' : the cancel named no agent, so it names every agent of the session: [None] | PROVEN |

The part GOV-4#2 row repeats the round-6 reading at 83d15056cf2bfa3c194dccc68c84cc837fa59abf.

## ROUND

No false quiet reproduced. The same-login helper, PID 38272, was alive and carried the exact session ID. I verified both SIDs with native Windows queries before injecting the round-10 failure: the helper’s environment could not be read, and exactly one governor SID lookup failed on the abort pass’s second scan.

| Observation | Round 11 result |
|---|---|
| First scan and second scan | Each counted one unreadable process. The missing governor SID did not drop the helper from the count. |
| Abort and cancel | Both left the stop open with the helper alive and proven.quiet=False. |
| Tree pass and following tick | given_up, proven.quiet=False, one owner page. After removing the injected failures, a fresh scan returned {'pids': [38272], 'read': 1, 'unreadable': 0}. |

The persistent governor-SID failure also reached given_up with its helper alive and one page. The host and tracker were repository doubles. Each run used its own session ID and throwaway helper.

## LIST

Matching SIDs, an unknown helper SID, and both SIDs unknown each reached given_up with the helper alive and one page. The simulated different-login case was skipped as specified. With healthy native reads, abort named same-login PID 59228 and cancel ended it before reporting quiet.

All prior cut results stand. The governor and helper SID guards were cut independently at line 382. Six other cut sites moved in the stop module: find 485 → 483, name and survivor 707 → 705, end 915 → 913, abort 839 → 837, and second table 918 → 916. Each of the eight cuts exercised on this head exited 1. After each restoration the identical node exited 0. The exit-code guard stayed at line 371 with identical code, so its round-10 result carries forward. Final checkout status was clean.

accept

DONE
