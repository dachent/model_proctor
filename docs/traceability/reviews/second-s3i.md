# Reading of the three parts at f003f935, and S3-O12's nodes

## Reading of AB-1#16 — "a stale A, a changed test file with no declaration"

- words: The plan's words (S11-inc cell): "a B run that drops or renames a test A had, or
whose tree changes a test file of A (R14: this is how 'weakened' is observed:
same name, same pass, changed file), with no declared change, gives FAIL, and
with a declaration is listed by name in the brief".

**AGREE.** The missing shape from my last reading is now there, end to end:

- `core/tests/test_ab_acceptance2.py::G3Declarations::test_a_changed_body_with_no_declaration_is_an_undeclared_change`
  builds `"changed body"` as `sprint({BUOY: lib.base_files()[BUOY] + b"# weaker\n"})`
  — the same path, the same test names, the same passes, the body changed — and
  asserts `FAIL` / `undeclared_change` naming `lib/harbor/tests/test_buoy.py`.
  It also guards its own scene: the two arms' names are equal and the set of
  results is exactly `["pass", "skipped"]`, so a scene that changed a name or a
  pass is a failure of the node, not a pass of the rule. The verdict comes from
  the shipped `compare` (the `Scene` runs the command and reads exit, JSON and
  rows), so this is the pipeline, not hand-made facts.
- `::test_a_changed_body_with_its_declaration_passes_and_the_brief_lists_it` —
  the same change declared is a `PASS`, and the compare's own stdout carries
  `## Declarations` and `- preregistered `lib/harbor/tests/test_buoy.py` changed`
  (`Answer.stdout` now keeps what the command printed).
- The stale-A half is unchanged and still shown by
  `core/tests/test_ab_acceptance.py::Admission::test_a_stale_reference_gives_no_verdict`
  (`NOT_MEASURED` / `stale_a`).

*My mutation.* `core/ab_git.py::change_map`: the digest comparison removed
(`elif False and right[path] != oid:`), so a file that keeps its path is never a
change. Baseline `Ran 2 tests OK` (23.0 s, the two nodes and nothing else);
mutated, both red:

```
FAIL: test_a_changed_body_with_no_declaration_is_an_undeclared_change
  ('FAIL', 1, 'pinned_disagreement') != ('FAIL', 1, 'undeclared_change')
  ... ['the pinned check printed another list of changed tests']
FAIL: test_a_changed_body_with_its_declaration_passes_and_the_brief_lists_it
  'FAIL' not found in ('PASS',) : FAIL / declared_change_missing, missing
  ['lib/harbor/tests/test_buoy.py']
FAILED (failures=2)
```

*The limit.* The clause's words "a B run that drops or renames a test A had"
are other nodes (`G1CountsPerArm::test_a_suite_dropped_in_silence_is_a_fail`,
`G3Declarations::test_a_move_does_not_cover_an_edit`); this part names only the
changed-file half, and the part's text should stay as it is.

*The registry should carry:*
`core/tests/test_ab_acceptance.py::Admission.test_a_stale_reference_gives_no_verdict`,
`core/tests/test_ab_acceptance2.py::G3Declarations.test_a_changed_body_with_no_declaration_is_an_undeclared_change`,
`core/tests/test_ab_acceptance2.py::G3Declarations.test_a_changed_body_with_its_declaration_passes_and_the_brief_lists_it`.
- part: AB-1#16

## Reading of AB-1#17 — "R17: for sprint 1 the pinned-check summary and the host's run list"

- words: The plan's words: "for sprint 1 the brief shows the pinned check's own summary
on the admission PR and the host's run list for the frozen head beside the
script's verdict, and a disagreement between them is a FAIL".

**AGREE**, with one limit. The new node reads all three witnesses at the shipped
gate, as a command:

`packages/arguspilot/tests/test_ab_verdict.py::Brief::test_the_three_witnesses_are_read_together_and_a_disagreement_fails`

- the scene `"pinned printed another list"` is an honest sprint whose pinned
  summary was replaced by another sprint's (`EVIDENCE["quiet"].summary()`) and
  then judged by the shipped `ab_verdict` CLI;
- it asserts `FAIL` with `pinned_disagreement`;
- it asserts the brief's attempts section holds real rows —
  `run `7001` CI attempt 1` and `run `8001` Pinned check attempt 1` — not
  "- none";
- it asserts `## Pinned check (its own saved summary)`,
  `pinned_disagreement: pear/tests/test_basket.py`, and the pinned section above
  `## Verdict`;
- and the printed brief starts `# Sprint s1 A/B brief`, which is the clause's
  "for sprint 1".

The same renderer is both the compare's brief and the gate's (`core/ab_cli.py:72`
is the only `## Attempts on the frozen head`), so my earlier note that the
attempts section was rendered and asserted nowhere no longer holds.

*My mutations, both red.*

1. `core/sprint_ab.py`: the pinned disagreement made a pass
   (`if sorted(ours) != sorted(theirs): return None`). Baseline `Ran 1 test OK`
   (12.1 s); mutated:
   `AssertionError: 'PASS' != 'FAIL'` at the node's `self.verdict(answer, FAIL, "pinned_disagreement")`,
   `PASS exit 0`.
2. `core/ab_cli.py`, the attempts loop emptied (`for one in []:`). Mutated:
   `AssertionError: 'run `7001` CI attempt 1' not found in … "## Attempts on the
   frozen head\n\n## Workflows on that head that do not count…"`, i.e. the
   section printed with no rows, which the node refuses.

*The limit.* The clause's "on the admission PR" is the pinned summary's run
(`8001`), and the scene's `main_source` is `none` (the brief says so in its own
words); the node shows the summary standing beside the verdict and the run list,
and does not assert the admission PR's identity beyond that. If the part is meant
to demand a `main_source` as well, that is another node's job.

*The registry should carry:*
`packages/arguspilot/tests/test_ab_verdict.py::Brief.test_the_three_witnesses_are_read_together_and_a_disagreement_fails`,
`packages/arguspilot/tests/test_ab_verdict.py::Brief.test_the_pinned_summary_and_the_host_runs_are_printed_beside_it` (the honest twin: both sections, in order),
`core/tests/test_ab_acceptance.py::PinnedCheck.test_a_pinned_list_that_differs_from_ours_is_a_fail` (the same rule at the compare's acceptance level),
`core/tests/test_sprint_ab.py::Brief.test_the_brief_carries_the_trusted_verdict_beside_the_scripts` (the trusted lines beside the pinned summary).
- part: AB-1#17

## Reading of CTL-1#8 — "test-only module"

- words: The plan's words (row 4): "P7-41 test-only module refused as unwired", from
§40's lesson: "Code and controls built and tested but never wired … (P7-41 40:
comparator imported only by tests) … a call-graph or runtime trace showing the
code is reached on the production path (CLO-1, CTL-1)". The lead's own ruling in
`WIRE-B` states the rule and its home: "A registry row is not a caller … that is
its test, not a use", guarded by `core/tests/test_shipped_callers.py`.

**AGREE**, with one limit. The clause's mechanism is the walker, and it is shown
with its own red case:

- `core/tests/test_shipped_callers.py::Walker::test_a_live_registry_row_is_not_a_caller`
  builds a scratch tree whose `core/only_row.py` carries a live registry row and
  whose only entry point imports a different module, and the walker returns
  `["core/only_row.py"]` — "a registry row, a test or an unused file is not a
  use";
- `TheTree::test_a_new_module_with_no_caller_is_red` runs the same over the real
  tree (an invented `core/just_added.py`, then a scratch tree with no entry
  points, is named);
- `TheTree::test_every_shipped_module_is_reached_named_or_owed` is the rule over
  this repository, with the named and owed routes printed.

The two entry-point nodes I sent back now pin their own sentences:

- `core/tests/test_control_registry.py::EntryPoint::test_a_module_argument_is_not_a_shipped_entry_point`
  asserts `"a seed enters through the shipped CLI"` in the problem's detail;
- `::test_an_entry_point_under_the_seed_tree_is_refused` asserts
  `"a path under the seed's own tree is not it"`.

*My mutations, both red.*

1. `core/control_registry.py`, the `-m` reason's sentence replaced by
   "not a shipped entry point": baseline `Ran 5 tests OK` (0.4 s); mutated,
   `AssertionError: 'a seed enters through the shipped CLI' not found in "not a
   shipped entry point, '-m' (the gate function is not the entry point)"`.
   So the node no longer passes on any other guard's answer with the same code.
2. `core/tests/test_shipped_callers.py::walk`: a module that holds a `CONTROLS`
   tuple (the registry-row shape) counted as reached
   (`… and b"CONTROLS" not in (root / one).read_bytes()`). Baseline
   `Ran 1 test OK`; mutated,
   `AssertionError: Lists differ: [] != ['core/only_row.py'] : a registry row, a
   test or an unused file is not a use`.

*The limit.* The guard is a test the CI runs, not a product verb: `walk` lives in
`core/tests/test_shipped_callers.py`, by the lead's ruling quoted above, so the
clause is reached by the CI step rather than by the tick or an operator command.
The two entry-point nodes are a facet of the clause (the seed must enter through
the shipped CLI), not the reach measurement itself.

*The registry should carry:*
`core/tests/test_shipped_callers.py::Walker.test_a_live_registry_row_is_not_a_caller`,
`core/tests/test_shipped_callers.py::TheTree.test_a_new_module_with_no_caller_is_red`,
`core/tests/test_shipped_callers.py::TheTree.test_every_shipped_module_is_reached_named_or_owed`,
`core/tests/test_control_registry.py::EntryPoint.test_a_module_argument_is_not_a_shipped_entry_point`,
`core/tests/test_control_registry.py::EntryPoint.test_an_entry_point_under_the_seed_tree_is_refused`.
- part: CTL-1#8

## What is left for the registry

- words: All three parts still read `test: None` at `f003f935` (AB-1#16 and AB-1#17
`remaining: S11-inc`, CTL-1#8 `remaining: S2`); the commit added the nodes and no
registry row. The exact node ids are in each reading above; once they are
entered, no rule of the three is left without a test.

DONE

