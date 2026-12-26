# Reading of the named parts, second pass

One section per part the reader judged: the part's id, the verdict, the reader's own words, and the registry part each placed test stands at. Written by the lane's script from the reading; anything of the machine it was read on is removed.

## Reading of AUT-5 p0

- verdict: DISAGREE
- words: `test_gov_owner_asks.py::Step` is tick-driven (`self.tick`), but its two tests cover only the step the owner's config names (`test_the_owners_step_is_asked_and_written_on_the_ticket`) and the agent-can-do half (`:73`). The clause's second half — a signature on a step that is not the owner's, `ask_signature_not_authority` (`ask.py:523`, `_step_check`) — has no node in this class and no tick test anywhere: the only assertion is `test_ask.py:155`, a module-level filter call. Delete `_step_check`'s signature branch and every node cited here stays green; a governor tick would still show a signature question about a step the owner never had.

## Reading of AUT-5 p1

- verdict: AGREE
- words: `test_gov_owner_asks.py:73::Step::test_a_step_the_agent_can_do_is_refused_and_not_written` ticks a governor whose config names `agent_tools = ["publish_plan"]` and asserts `ask_agent_can_do` in `report.asks["owner"]["refused"]`, `asked == []`, and no message body on the ticket. The producer is `gov/owner_asks.py:108` (`_step_asks`), reached from `gov/dispatch.py:2125` (`owner_asks.ask_now`); the refusal is `ask.py:532` (`_step_check`). Delete the `ask_agent_can_do` branch and the question is delivered — `asked == []` red.
- part: AUT-5#2

## Reading of AUT-7 p1

- verdict: AGREE
- words: `test_gov_ruling_ask.py:88::NotDiscriminating::test_one_value_for_every_candidate_is_refused_and_not_shown` registers a ruling whose two candidates measure `1` and `"1"`, ticks, and asserts `ask_measurement_not_discriminating` in the refused rows, `asked == []` and no page. The rule is `ask.py:652-656` (`_measurement_check`: fewer than two distinct printed results), inside `filter_ask`, and the twin `Discriminating` (`:104`) shows a discriminating measurement is asked. Delete the branch and the ask is delivered — red.
- part: AUT-7#2

## Reading of AUT-8 p0

- verdict: DISAGREE
- words: `test_ask_command_shipped.py::Shipped` drives the shipped CLI (`ask.py filter`, a subprocess, a real `control.db`, a real git remote) and shows the renderer and the unsourced-identifier half (`:100` for a bare, quoted and option-value typed path). It never sends a cmd.exe-syntax command for the PowerShell owner the config states, so the clause's first half is not on this path: the only assertion of `command_cmd_syntax` (`ask.py:944-948`) is `test_ask.py:257`, a module call of `ask.owner_command` (a parser is injected, but the wrong-shell check runs before it). Deleting the `CMD_SYNTAX` loop leaves every cited node green.

## Reading of AUT-8 p1

- verdict: DISAGREE
- words: the cited node `test_a_typed_path_in_the_template_is_not_shown` (`:100`) asserts exactly the typed-slug half with `command_unsourced` for three shapes; the cmd.exe half of the same clause is absent from it and from the file, and lives only at `test_ask.py:257` (module call; a parser is injected, but the wrong-shell check precedes it). The clause is a conjunction, so the node cannot go red for it: remove `command_cmd_syntax` and `:100` is still green.

## Reading of CFG-1 p0

- verdict: AGREE
- words: `core/tests/test_project_config.py:462::Tracker::test_two_providers_are_refused` puts a list and then a tuple into `tracker.kind` and asserts the refusal's own words ("exactly one provider"), with the single-provider twin at `:475`. The rule is `core/project_config.py:434-435` in the shipped validator; delete the `isinstance(..., (list, tuple))` branch and the list falls through to `_text()` with a different message — the `assertIn` red.
- part: CFG-1#1

## Reading of COU-2 p0

- verdict: AGREE, correction
- words: `test_t8c_council_http.py:71 Exchange` completes real exchanges over a local socket: a 500 answer is `council_provider_failed` naming the status (`:81`), and a UTF-16 body is `council_reply_malformed` ("not JSON", `:88`) — the malformed half and the error shape, through the module's shipped `_reply`. The **timeout** half is not in this node: it is `test_council.py:211::Failure::test_a_timeout_or_malformed_reply_is_a_reviewer_failure`, which raises `socket.timeout` from a recorded opener and gets `council_provider_failed` and a `VOID` record through the shipped `run_case`. Cite both; delete `council.py:187-189` and only the second goes red.
- part: COU-2#1

## Reading of COU-4 p1

- verdict: DISAGREE
- words: the cited node is the whole of `test_no_council_import.py`, and everything in it is the **scan** half: no ported module imports a cut module (`:134`), no listed entry point reaches one (`:142`), the walker self-check (`:147`), and the relative forms (`:160`). The part also carries **"bar cases in S5 row"**, and no test in this file looks at the bar: the bar's own three cases are `test_bar_suite.py:179-200::Council` (no bar module imports council, the scan sees a planted one, no bar module imports a row reader), which the registry leaves `remaining` on the entry's own p0. As placed, the part is half shown and the missing half has a node that is not cited.

## Reading of COU-4 p2

- verdict: AGREE
- words: `test_no_council_import.py::NoCouncilImport` and `test_cou4_import_scan.py::SelfCheck`: the self-check plants a council import (`:201`), the relative form is the same reach (`:214`), and `:232` drives the shipped scan command — `bar/cli.py council` through `bar_cli.council_imports` — which returns the same hit for a relative import. Delete the `node.level` branch in `imports()` and `:214` is red; delete `("bar/cli", "main")` from the entry list and the last assertion of `test_a_relative_import_reaches_the_cut_module_too` fails on the entry list. The part's scan claim is exactly what these nodes assert.
- part: COU-4#3

## Reading of CTL-6 p0

- verdict: AGREE, correction
- words: `core/tests/test_t8c_calibrated_gate.py:84::GateRefused` refuses an empty record (`gate_uncalibrated`, `:91`) and a stale digest (`gate_changed_since_calibration`, `:100`), and `:110` asserts the registry's own `ctl-6-uncalibrated-gate` seed (exit 1, `gate_uncalibrated`); `::GuardIntact` (`:56`) shows the runtime scanner still refuses a planted secret whatever the record says, and that `require_allowed` takes no calibration argument (`:77`). Correction: the first two assertions call `gate_calibration.require_blocking`, which no product code calls; the refusal that ships is `evaluate`/`evaluate_all` — the module CLI (`core/gate_calibration.py:235-252`, the control's own entry point) and the registry's barrier (`core/control_registry.py:526-532`). The seed test is the shipped red; deleting the calibration branch in `evaluate` reddens the CLI and the control, while deleting `require_blocking` alone changes nothing in the product.
- part: CTL-6#1

## Reading of CTL-6 p1

- verdict: AGREE
- words: `test_s11f_b.py:268::Calibration::test_a_gate_that_passes_what_the_platform_rejected_is_not_calibrated` takes the shipped record, flips the one `platform: rejected` sample to `local: accepted`, and asserts the blocking gate is not calibrated with `calibration_missed_rejection` — the rule in `core/gate_calibration.py::evaluate` (the counts and the verdict), which is the function the shipped CLI and the registry run. Delete the missed-rejection counting and the gate stays calibrated — red.
- part: CTL-6#2

## Reading of CTL-7 p3

- verdict: AGREE, correction
- words: the halt is on the tick: `test_wire_turn.py:96::TurnEnd::test_a_foreign_turn_halts` runs a German turn through `self.tick` and finds `language.halt` true in the `turn_check` row, and `test_gov_standing.py:259::Languages::test_the_project_languages_are_the_turn_policy` pins the other side (the base register's `en, de` means no halt). `gov/turns.py:167-170` renders the turn through `standing_rules.render_turn`, whose halt notice itself reads "counted as a model fault" (`standing_rules.py:317-326`). Correction: the **counter** half — a fault is counted in a passed dict — is `test_standing_rules.py:28::Language::test_a_foreign_turn_halts_and_counts_a_model_fault` (`counter["model_fault"] == 2`), which must be cited with these; the tick passes no counter, so the tick shows the notice, not the count.
- part: CTL-7#4

## Reading of GOV-1 p0

- verdict: AGREE, correction
- words: the cited `test_deadman_command.py::Command` runs the shipped `gov/deadman.py` as its own process over a file tracker: a beat 2000 s old pages `governor_stale` once, a second run is skipped by the rule's own state **and** by the tracker's key when that state is deleted (`:95-118`), a fresh beat pages nothing, no beat pages `governor_unknown`, and a config with no page ticket exits 2 `argument_missing`. That is the "dead-man pages" half only. The other two halves are `test_gov_probes.py:97::AgentStop::test_the_stop_is_recorded_and_the_task_restarts_it`: the stop is probed (`probes.agent_stop`, `stopped_own_child`), the definition is built and compared but never registered, and `RestartOnFailure` holds on both a refused and a possible stop. Cite both; the dead-man node cannot go red for the probe or the restart, and the probe node cannot for the page.
- part: GOV-1#1

## Reading of GOV-1 p1

- verdict: AGREE
- words: `test_gov_smoke_legs.py:39::Legs` runs the CI-sized twin of the long smoke: each case starts real governor processes through the kit's machine environment and asserts no faults, `integrity ok`, `chain ok`, no inconsistent and no duplicate revision (`_case`, `:53-62`), plus the `remote` kill, the `db` kill's store, a suspended tick that still holds its lease while a second governor refuses (`:75-80`), the pages case and the dead-man case. Delete the lease-taking or the chain verification and a case's own assertion falls. (The long soak stays a command, which the registry's note accepts.)
- part: GOV-1#2

## Reading of GOV-1 p2

- verdict: DISAGREE
- words: the cited node is `Legs.test_the_pages_case_has_its_page_kinds` (`:82`), which runs `smoke_s7b2.CASES["pages"]` and asserts the session is named and the case passed. It never runs the **floor** case: `smoke_s7b2.floor` (`:405-520`) computes `floor_ticks_held` / `ready_ticks` / `longest_idle_run` for 12 items over 12 lanes at cap 3, and no node in `Legs` calls it (its five tests are remote, db, hang, pages, deadman). A floor that never holds leaves this node green; the rule is measured only by the long `smoke_s7b2.py --cases floor`, which no suite runs.

## Reading of GOV-4 p0

- verdict: AGREE, correction
- words: the cited `test_gov_host_tree.py:31` ticks a start and asserts the one process a start can name is written on the lane's lease with role `host` and a creation time, and that `upkeep.started` hands **none** of it to the killer — the host is never killed. That is the row the read-back reads, not the zero. The zero itself is `test_gov_upkeep.py:148::test_the_stop_ends_the_tree_the_launcher_recorded`: a real process recorded with role `tree` is dead after the shipped cancel (`stop.alive` false), a stranger survives, a process recorded as the governor survives, and the stop's own row is `closed` with `proven.quiet` naming the tree. Cite both; a stop that left the tree alive reddens the second, never the first.
- part: GOV-4#1

## Reading of GOV-4 p1

- verdict: AGREE, correction
- words: the cited `test_gov_host_tree.py:58` adds a real sleeper recorded with role `run` and asserts `upkeep.started` hands exactly that pid **with its creation time** — the launcher-row rule, so a reused pid cannot be mistaken for the tree. The clause's own words (the host's cancel plus the read-back) are the flow of `test_gov_upkeep.py:148` (the spool's cancel through the tick, the tree ended, `proven.quiet` named, the stranger and the governor-role process alive). Cite both; the host-tree node alone pins the hand-off, not the cancel or the read-back.
- part: GOV-4#2

## Reading of LED-4 p3

- verdict: DISAGREE
- words: the cited `Legs.test_the_remote_kill_leaves_one_comment_and_the_lookup_settles_it` (`:64`) runs `smoke_s7b1.run_case(1, "remote", …)`: a release file changes, the tick pages, the governor is killed after the comment lands, and the test asserts one page comment, one key and one tracker line. So one **kind** of remote write (a page comment) is shown, and one object per key. The clause's own quantifier — "each kind of remote write" — has no node: no test kills after an approval, a transition or a merge (the smoke has only the `rest`, `tick`, `remote` and `db` kinds). "One completed row" is measured (`check`'s `open_intents`, `smoke_s7b1.py:509-513`) but asserted by nobody, and "a landed batch is attributed" has no node at all.

## Reading of MRG-3 p4

- verdict: AGREE
- words: `test_wire_d.py:277::LandThroughTheTick::test_a_conflicting_pr_is_ejected_and_the_rest_lands` drives `Hook.tick` over a real bare remote with `land: True`: two PRs enter the queue, pr/2 edits the same line, the first tick starts the shipped train script, the next reads its report — the batch is `landed`, pr/2's decision names `conflict`, `merges == [1]`, exactly one push to a `train/…` ref, pr/1's change is on that ref in the remote, and the read-back is on base. Remove the eject-and-recompose rule and the batch either lands both or fails — `landed == [[1]]` red.
- part: MRG-3#5

## Reading of MRG-4 p4

- verdict: AGREE
- words: `test_gov_bar_grant_expiry.py:79::Expiry::test_an_expired_merge_grant_revokes_the_approval`: a merge grant with a 6-second expiry, the hook ticks and approves the head's ticket, recording `grants == ["G-1"]`; seven seconds later the same hook's tick reports `expiry.ended == ["G-1"]` and one `reliance_revoked` row with code `grant_expired` and `stale_revoked == ["revoked"]`, and the host's approval is gone; the third tick does not approve again, naming `grant_expired`. The twin (`:101`) leaves a grant in force and an approval under no grant alone. Delete the reliance record or the expiry revoke and `host.approved == {}` fails — red.
- part: MRG-4#5

## Reading of PUB-1a p0

- verdict: AGREE
- words: `test_s11f_b.py:168::PublishCount` builds a real shop (config at a commit, a count corpus) and drives the publish gate's own `decide`: a config that names a count and a run with no count is refused `publish_count_unchecked` (`:181`); a typed count on the named corpus publishes with `count.total == 3` and `rows == 8` (`:186`); a count measured on another corpus is refused with the corpus named; totals the script disagrees with are refused with `count_mis_total`; a count that is not a record is `publish_invalid` through `validate_run` (`:213`); a config that names no count publishes without one (`:218`). `decide`/`validate_run` are the CLI's own (`publish_gate.py:511`, `:269`, `:672`). Delete the count ask in `decide` and the first test publishes — red.
- part: PUB-1a#1

## Reading of PUB-1a p1

- verdict: AGREE
- words: `test_s11f_b.py:61::Corpus` drives the shipped counts CLI (`counts.main`, `run_counts`): the committed corpus and the shipped `scripts/count_rows.py` register with exactly `(rows 8, duplicate 2, contrary 1, unclassifiable 2, total 3)` and write a row (`:70`); a corpus whose expected file disagrees with its rows is `count_corpus_unfit` (`:81`); a script that returns totals other than the corpus's is `count_mis_total` and no row is written (`:92`). Delete the comparison and a mis-totalling script registers — red.
- part: PUB-1a#2

## Reading of PUB-1d p0

- verdict: DISAGREE
- words: the cited `test_run_lease.py:354::Perf::test_the_run_reads_its_measurement_with_perf_claim` runs the launcher's CLI with `--perf-claim M-fixture`, over a store row the test wrote, and asserts `perf_claim.ok` false **because the fixture's `script_commit` is not a commit in the tree** ("script commit" in the detail). Its measurement is already a pair (two arms, `attempt_no = 2`), so no assertion here goes red when the pairing rules are removed: the claim is refused earlier, by `perf_claim.py`'s script check. The clause's own rule — refused for want of a pair (`attempt_no < 2`, one candidate, equal results) — is `test_perf_claim.py:99::test_a_claim_without_a_paired_measurement_is_rejected`, a module call, not the launcher's path. The node proves the wiring (the reader reads the run's own store); it does not prove this clause.

## Reading of RUN-4 p0

- verdict: AGREE
- words: the pair of nodes carries it: `core/tests/test_skill_pins.py:90::SeedTest` seeds a worker home and a verifier home and asserts each gets exactly its role's pins, the record names the source hashes, and what landed is the same bytes (`:91-115`); `test_run_lease.py:293::Pins::test_the_launcher_seeds_the_child_home_and_the_report_says_so` runs the launcher's CLI and asserts the child's home is `seeded`, the report names `skills_pinned`, `skills.pins.json` in the home names role `worker` with the same list, and the child ran with its own home in the environment. Delete the seed call on the launcher's path and `home.state == "seeded"` fails — red. (The per-role quantifier is the module node's; the shipped path shows one role end to end.)
- part: RUN-4#1

## Reading of RUN-5 p0

- verdict: AGREE, correction
- words: the cited `core/tests/test_preflight.py:52::CheckTest` asserts the preflight's `check` problem list: a version mismatch naming both versions, a hash mismatch naming `sha256`, a missing component, an unreadable one, and the major.minor comparison. `check` is the function `launch_gate.py:271` calls, but the clause's word is **launch**: the launch is refused in `test_launch_gate.py:130-160::Refusal`, which runs the shipped `launch_gate.py` as a subprocess and gets exit 1 with `preflight_refused` (a missing "superpowers", a second mismatch, an unreadable lock) and exit 0 on the clean twin. Cite both; a `check` that returned no problems would redden CheckTest, and a `require_launch` that ignored it would redden only the gate's node.
- part: RUN-5#1

## Reading of STO-1 p6

- verdict: AGREE
- words: `scripts/tests/test_lock_release.py:54::ThreeTries::test_the_three_tries_are_each_attempted_and_recorded` writes its control file and asserts it works, calls the shipped `set_lock` on the release, and asserts both probes were attempted with an outcome each, that `set` is exactly "the probe answered refused", and that a set lock makes a new file raise `PermissionError`; on an elevated runner (where the lock cannot be set) it demands the reason naming "elevated" and never a pass. The earlier class skipped under elevation; this one records either result, as the plan's own sentence allows. Remove the probes from `set_lock` and `write_attempted` fails — red.
- part: STO-1#7

## Reading of STO-7 p0

- verdict: AGREE, correction
- words: `core/tests/test_data_policy.py:104::ValidationTest::test_an_invalid_policy_never_allows_a_write` refuses every bad policy (`None`, `{}`, a list, a string, a non-string scan name) through the scanner's own entry (`outbound_scan.scan`), which is what every outbound write asks. Correction: the clause's **"or an unwired scan"** half is the same class's `:80::test_an_unwired_scan_is_refused` (a policy naming an engine nobody wired is `scanner_unwired`, not allowed); cite it too. Delete the "no policy, no allow" branch and the first test allows a write — red.
- part: STO-7#1

## Reading of STO-7 p1

- verdict: AGREE
- words: `test_gov_data_policy.py:31::Refused::test_an_unwired_scan_refuses_the_dispatch` ticks a governor whose target names `no-such-engine/v1`: nothing starts, the dispatch state is `no_targets`, and the target's one refusal is `policy_refused` with the engine named; `::Twin` (`:45`) shows the wired engine starts the lane. Delete the policy ask before a start and the lane starts under an unwired scan — red at `started == []`.
- part: STO-7#2

## Reading of per-id table p0

- verdict: AGREE
- words: `core/tests/test_traceability_report.py:1202::CommittedData::test_dispositions_cover_the_id_index_exactly_once` reads the **committed** id index and the committed dispositions through the product's own loader (`tr.load_dispositions`) and asserts the two sets are equal (no id left, none invented), with 116 requirements and 28 acceptance rows. A dropped or duplicated disposition makes the set difference non-empty — red. It is data over the shipped reader, not a planted fixture.
- part: per-id table#1

## Reading of per-id table p1

- verdict: AGREE
- words: `:1213::test_a_committed_gap_is_named_and_never_counts_as_coverage` reads the committed table, asserts it holds no `gap` kind now, then plants one and asserts the report is not ok, the gap is named with its own words and its row's state is `gap` (never `covered`); `:1237::test_the_four_former_gaps_are_receipts_void_until_one_is_valid` asserts the four former gaps are `receipt` rows, that each is void against the tree's own `changed_since`, and that a report over one of them is `receipt_void`, counted as a receipt and never as coverage. Both go through `report()`/`check`, the CLI's own (`core/traceability_report.py:1197`).
- part: per-id table#2

## Reading of per-id table p2

- verdict: AGREE
- words: `:693::Issue121::test_an_id_with_no_disposition_is_reported_and_fails` plants dispositions covering R001-R002 and AC01-AC02 only and asserts the report is not ok and names "R003 has no disposition"; the same class refuses an unknown id (`disposition_unknown_id`) and a duplicate one. The report builder is the shipped `check`; delete the missing-id gap and the report comes back ok — red.
- part: per-id table#3

## Reading of PLN-5 p0

- verdict: AGREE
- words: `test_gov_plan_pause.py:101::Pause::test_a_material_edit_pauses_the_run_and_pages_the_line` ticks a started run (`ACTIVE`), edits the plan, and the next tick reads `PAUSED` with the run named in `report.plan_pause`, `plan_paused` in the dispatch codes, nothing started or woken, and one page carrying the exact `PLAN <key> <digest>` line the resume takes; the same edit on the next tick pages no second time. `PageRetried` (`:198`) shows a page refused for want of a policy is owed and written on a later tick, still `PAUSED`; `HarnessPlan` (`:230`) shows the harness's own publication moves the digest and pauses with `digest_moved`. The stage is the tick's own (`gov/tick.py:516` → `gov/plan_pause.py:159` → `plan_watch.watch`). Remove the watch and the run stays `ACTIVE` — red.
- part: PLN-5#1

## Reading of PLN-5 p1

- verdict: AGREE
- words: `test_gov_plan_pause.py:128::Pause::test_a_relabelled_plan_is_not_material` rewrites the plan's label and version but not its text, ticks, and asserts the run is still `ACTIVE`, `plan_pause.paused` is empty and no `plan_paused` code appears. The reference is the digest (`plan_watch`), so a locator or version move is not material; make the watch compare the locator instead and this node is red while the material one stays green — the pair pins the "digest, not the label" rule.
- part: PLN-5#2

