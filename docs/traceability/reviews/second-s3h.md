# Reading of the four parts (r18/r19): the withdrawal repaired, CTL-4, and the push under real pushes

## Reading of AB-1#16 — "a stale A, a changed test file with no declaration"

- words: The plan's words (S11-inc cell): "a B run that drops or renames a test A had, or
whose tree changes a test file of A (R14: this is how 'weakened' is observed:
same name, same pass, changed file), with no declared change, gives FAIL, and
with a declaration is listed by name in the brief". Line 263 says the same in
one sentence: "'weakened' is observed as a changed test file".

**DISAGREE (too narrow).** Two halves, two answers.

*The stale A half is shown.* `test_ab_acceptance.py::Admission::test_a_stale_reference_gives_no_verdict`
builds its scene by pointing the spec's `admission.main_ref` at a base of a
different tree (`out["stale"].spec["admission"] = {"main_ref": shop.line(files={SOURCE: "x\n"}).base}`),
runs the shipped compare, and asserts `NOT_MEASURED` with reason `stale_a`. That
is the plan's "an A whose tree is not `main`'s tree at admission gives no
verdict", end to end.

*The changed-test-file half is shown only for a mode change.*
`test_ab_acceptance2.py::G2ModeAndId::test_a_chmod_in_silence_is_an_undeclared_change`
changes the file's mode and keeps its bytes (`{BUOY: ("100755", lib.base_files()[BUOY])}`)
and asserts `FAIL` / `undeclared_change` naming `lib/harbor/tests/test_buoy.py`.
A chmod cannot weaken a test; the plan's parenthetical — "same name, same pass,
changed file" — is the *content* case, and the end-to-end content case (same
path, same test names, same passes, edited bytes, no declaration) has no node.
The nearest are `test_ab_steps.py::StepFactsPure::test_a_changed_file_and_no_row_is_uncovered`,
which judges hand-made facts (files `{BUOY: "M"}`, digests `"1 a"` → `"1 b"`) and
never runs the collect/compare pipeline, and
`test_ab_acceptance2.py::G3Declarations::test_a_move_does_not_cover_an_edit`,
which needs a rename as well (`moved(text=buoy + b"# weaker\n")`). A sprint that
edits the body of an existing test file in place and passes every test name is
therefore not covered by either cited node.

*The mutation I ran.* `core/ab_git.py`, `Repo.flat`: the mode dropped from the
tree listing (`out[prefix + label] = "%s %s" % ("100644", child)` in place of
`% (mode, child)`), i.e. a chmod made invisible. Baseline `Ran 2 tests OK`
(12.6 s); mutated:

```
FAIL: test_a_chmod_in_silence_is_an_undeclared_change
  Tuples differ: ('FAIL', 1, 'pinned_disagreement') != ('FAIL', 1, 'undeclared_change')
FAIL: test_a_declared_chmod_is_good
  'declared_change_missing' — 'a declaration names a change that is not there'
FAILED (failures=2)
```

So the chmod node does stand on the mode being part of the tree listing. What it
does not stand on is content.

*What is missing:* one node in which a test file of A keeps its path and its
test names, its body changes, and the undeclared run is `FAIL`
`undeclared_change` naming that path — through the shipped compare, not at the
facts level.

## Reading of AB-1#17 — "R17: for sprint 1 the pinned-check summary and the host's run list"

- words: The plan's words: "for sprint 1 the brief shows the pinned check's own summary
on the admission PR and the host's run list for the frozen head beside the
script's verdict, and a disagreement between them is a FAIL".

**DISAGREE (too narrow).** The cited node shows the pinned summary and the
trusted lines, in one brief, beside the verdict — its record's `attempts` is
empty (`"attempts": []`), so the very section the clause's second half names is
rendered as "- none" and nothing is asserted of it. Printed on the mutation
below, the brief carries:

```
## Attempts on the frozen head
- none
## Pinned check (its own saved summary)
- run `run-1` attempt None on `None`: None
```

The assertions are the "what decides" line, the pinned heading, `run `run-9`
attempt 1`, the trusted heading with every `sprint_ab.TRUSTED` line, the verdict
and `payload["trusted"]`. The host's run list is asserted elsewhere:
`packages/arguspilot/tests/test_ab_verdict.py::Brief::test_the_pinned_summary_and_the_host_runs_are_printed_beside_it`
runs the shipped gate as a command and asserts both `## Pinned check (its own
saved summary)` / `attempt 1 on` and `## Attempts on the frozen head` /
`run `7001` CI attempt 1`, and the order of the pinned section above the
verdict. The disagreement half is
`test_ab_acceptance.py::PinnedCheck::test_a_pinned_list_that_differs_from_ours_is_a_fail`
(`pinned_disagreement`, naming the changed test).

*The mutation I ran.* `core/ab_cli.py`, `render`: the pinned block filled from
the candidate's own run (`pinned = (facts.get("runs") or {}).get("candidate") or {}`),
i.e. the script's own verdict standing where the pinned check's saved summary
belongs. Baseline `Ran 1 test OK`; mutated:

```
FAIL: test_the_brief_carries_the_trusted_verdict_beside_the_scripts
  AssertionError: 'run `run-9` attempt 1' not found in ...
FAILED (failures=1)
```

*What is missing:* the part's `test` list should also carry the gate's brief
node (`test_ab_verdict.py::Brief`) and the disagreement node
(`PinnedCheck::test_a_pinned_list_that_differs_from_ours_is_a_fail`); the cited
node alone does not show the run list.

## Reading of CTL-1#8 — "test-only module"

- words: The plan's words (row 4 of the trace table): "P7-41 test-only module refused as
unwired", from §40's lesson: "#4 Code and controls built and tested but never
wired … Lost ~42.3 h (P7-41 40: comparator imported only by tests) … close
requires a call-graph or runtime trace showing the code is reached on the
production path (CLO-1, CTL-1)".

**DISAGREE (too narrow, and the nodes do not pin their own sentence).** The two
cited nodes are about the *form* of a control's seed entry point, not about
reach:

- `test_control_registry.py::EntryPoint::test_a_module_argument_is_not_a_shipped_entry_point`
  — `["python", "-m", "core.tool"]` must be `entry_point_not_shipped`;
- `::test_an_entry_point_under_the_seed_tree_is_refused` — `["python", "{tree}/tool.py"]`
  must be `entry_point_not_shipped`.

Both read the code `core/control_registry.py::entry_point_problem`, whose
sentences are "a seed enters through the shipped CLI", "`-c`, `-m`, a path under
`{tree}` … are not it", "no `__main__` guard, so it is not a shipped CLI". A
module reached only by tests passes them all if it is a `python core/x.py` file
inside the repo with a `__main__` guard. The rule the lesson names — a module
with no shipped caller — is the walker:
`test_shipped_callers.py::TheTree::test_every_shipped_module_is_reached_named_or_owed`
and `::test_a_new_module_with_no_caller_is_red`, whose docstring says it in the
lead's own words: "A registry row is not a caller: `core/seed_runner.py` runs a
module's own refusal on an invented input, which is its test."

*The two mutations I ran.*
1. Delete the `-m` clause only (`if target in ("-c",) or (target.startswith("-") and target != "-m")`):
   the test stays **GREEN** — `-m` then resolves to `<root>/-m`, is not a file,
   and the isfile guard answers the same code `entry_point_not_shipped`. So the
   node does not pin the sentence it is named for; any other guard answering the
   same code satisfies it.
2. `-m` accepted early (`if target == "-m": return None`): **RED** —
   `AssertionError: None != 'entry_point_not_shipped'` (`Ran 5 tests, FAILED (failures=1)`),
   which fixes what the node does stand on: the code, not the reason.

*What is missing:* the part needs the walker's own nodes (a module with a live
registry row and no caller is refused as unwired), and the two entry-point nodes
should assert the reason text, not only the shared code.

## Reading of LED-4#10 — "after the restart one remote object and one completed row exist"

- words: The plan's words (line 664): "the governor is killed after each kind of remote
write and before its result row: after the restart one remote object and one
completed row exist, and a landed batch is attributed". The registry part's text
is the first half of that sentence; the approval is one kind.

**AGREE.** `packages/arguspilot/tests/test_e2eb_writer_kills.py::BarKill` kills a
real tick process inside the bar's approval write (`world.spawn_tick()`, the
platform's 3 s delay on the answer, the kill once the check has landed), then
restarts through `world.tick()` three times and reads the store:

- `test_the_approval_kill_is_one_object_and_the_host_states_it` — the kill left
  the answer (`landed`), the tick died non-zero, exactly one `governor-bar`
  check on the head, exactly one `remote_write_results` row for the approval
  intent and it is `OUTCOME_UNKNOWN`, the restart wrote no second approval, every
  settle entry has `sent` false, and `GitHubHost.lookup_by_key` finds the key as
  an `approval`;
- `test_the_restart_confirms_the_approval_the_host_states` — the row ends
  `CONFIRMED`, one object only, nothing sent, and the host's own read states
  `body_hash == rows[0]["body_hash"]`;
- `test_the_lookup_off_cannot_confirm_either` — the red control: with the key
  taken off the object, the row is not `CONFIRMED`.

This is the real tick, the platform double in a file, and the durable tracker
(`control.db`), which is the test the rule needs.

*The mutation I ran.* `packages/arguspilot/bar/hosts.py`, the GitHub
`_approval_found`: `body_hash=None` in place of
`body_hash=remote_writes.body_hash(approval.fact(...))`. Baseline `Ran 3 tests OK`
(98.5 s); mutated:

```
FAIL: test_the_restart_confirms_the_approval_the_host_states
  AssertionError: None != '9568c31a...b2e3' : the host's own read states another content
FAILED (failures=1)
```

One of the three went red, at the hash line. Worth recording as a limit of the
node rather than a fault: the `state == CONFIRMED` assertion above it still
passed with no hash read, because `core/remote_writes.py:1068` demands a hash
only when no attempt is marked, and the kill happens after the send. No shipped
host returns a `Found` without a hash (every `ifc.Found` in `bar/hosts.py`
passes `remote_writes.body_hash(...)`), so nothing real reaches that state; the
"one completed row" half rests on the row's state, not on the hash.
- part: LED-4#10

## B. The two repaired pushes, real pushes to local bare remotes

- words: The project is a throwaway repository whose `.githooks/pre-push` is the shipped
hook of `c5cb2a85` (`core.hooksPath .githooks`, `bvh.harness` naming that tree,
Python 3.10 first on `PATH`), pushing to a bare remote on disk. The secret is
assembled at run time (`secrets.token_urlsafe(24)` inside `api_key = …`, which
the engine's `provider-key-assignment` rule catches and no allow rule covers);
the trees holding it were deleted after the results below.

**Case: a stale remote-tracking ref (the remote was reset under us).** The secret
was seeded into the remote with hooks off, so our `refs/remotes/origin/main`
names the secret commit; the remote's `refs/heads/main` was then deleted; a
further clean commit was pushed on top.

- at the r17 head `18703f05`: **LANDED**. The hook answered
  `"ok": true, "code": null, "excluded": "refs/remotes/origin/*", "commits": 1, "blobs": 1, "rules": [], "hits": 0, "problems": []`
  — our memory excluded the commit that carried the secret, and the remote now
  holds `api_key = <the token the reader generated at run time; redacted here>`. A fault.
- at `c5cb2a85`: **REFUSED**. `"ok": false, "code": "scan_refused", "asked": 0,
  "excluded": 0, "objects": 11, "blobs": 4, "commits": 4, "rules":
  ["provider-key-assignment"], "hits": 1, "problems": []`; `remote.git` has no
  `refs/heads/main`. The remote's own answer (nothing) is what the walk uses.

**Case: UTF-16 without a byte order mark.** `api_key = <token>` written as
`utf-16-le` and, separately, `utf-16-be`, committed and pushed.

- at `18703f05`: **LANDED**, both endians. `"ok": true, "rules": [], "hits": 0,
  "problems": []` with 2 commits and 3 blobs walked; the remote holds the
  UTF-16 bytes (`od` shows `a \0 p \0 i \0 _ \0 …` for LE and `\0 a \0 p …` for
  BE). A fault.
- at `c5cb2a85`: **REFUSED**, both endians. `"ok": false, "code": "scan_refused",
  "rules": ["provider-key-assignment"], "hits": 1` on the same 8-object walk;
  `remote.git` has no `refs/heads/main`.

**Control, so the repair does not refuse ordinary work:** a fresh project, one
push with the hook, then a clean second commit pushed — both allowed. The second
answer is `"ok": true, "asked": 1, "excluded": 1, "objects": 3, "blobs": 1,
"commits": 1` — the remote was asked, its one sha excluded, and only the new
commit walked.

Both repairs hold in the direction that matters: red before, green after, on the
same cases and the same harness, with the hook's own JSON as the evidence.

## Repairs this reading would make

- words: 1. AB-1#16 — add the content case (same path, same names, same passes, edited
   body, no declaration) end to end; the chmod node does not cover it.
2. AB-1#17 — put `test_ab_verdict.py::Brief` and
   `PinnedCheck::test_a_pinned_list_that_differs_from_ours_is_a_fail` in the
   part's `test` list; the cited node renders the run list and asserts nothing.
3. CTL-1#8 — link the walker's nodes (`TheTree::test_a_new_module_with_no_caller_is_red`)
   and make the two entry-point nodes assert the reason, not only the shared code.

DONE

