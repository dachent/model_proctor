# S-REP: the per-test report of a run, and the joined report of an arm

`scripts/run_report.py` writes the input the sprint A/B compare reads and nothing
writes today (the page `docs/steps/S11-inc-B.md` describes the format; CI printed
totals only). Two commands, one file each:

- `run` — one suite, run exactly as `python -m unittest discover -s <suite>` runs
  it, plus one row per test;
- `join` — one report for a whole arm: every suite of `docs/ab/manifest.json`,
  with the tree and the manifest hash computed from git and from the file.

## The run

```
python scripts/run_report.py run --suite core/tests --out test-reports/core__tests.json
python scripts/run_report.py run --root <another tree> --suite core/tests --out <file>
```

`run` builds and runs the suite through `unittest`'s own `TestProgram` with
`argv = [..., "discover", "-s", <suite>]`, so the discovery rule, the order, the
text, the streams (dots and errors on stderr) and the exit code are unittest's
own; a recorder subclass of `TextTestResult` writes the rows beside the text and
never replaces it. `scripts/tests/test_run_report.py` compares both runs of the
same throw-away suite character for character, apart from the elapsed time on
the `Ran N tests in ...` line.

A row is `<path>::<Class>.<method>` — the path relative to the tree that ran, the
concrete class (an inherited test names the class that ran, and its file), and
the method — with `result` one of `pass`, `fail`, `error`, `skipped` and its
`seconds`. A failing subTest makes its test fail, an error in a subTest makes it
an error and a skip in a subTest skips the test that ran it: every answer names
the test case, never unittest's `_SubTest` wrapper. An expected failure passes
and an unexpected success fails. A module that will not load keeps a row
`path::<module>`; a failing `setUpModule` or `setUpClass` keeps
`path::<module>.<hook>` or `path::<Class>.<hook>`; an error in a tearDown keeps
the test's own row. A test that fails and then passes in a subtest keeps the
worse answer. Every test `startTest` saw has a row at the end; one that none of
the answers named is written `error`, so a result class that loses an answer
still leaves the test in the file. A test whose file lies outside the tree has
no honest id: it is not a row, `run` names it and refuses (`test_outside_root`,
exit 2, the report `failed`).

The report is `incomplete` from the first row on, rewritten through `<file>.tmp`
and renamed, and `complete` with the exit code of the run only when the run
ended. A run that dies (a kill, a crash, `Ctrl-C`) leaves the last written
`incomplete` file behind, at most a fifth of a second behind the run; it is never
counted as finished by `join`.

## The joined report

```
python scripts/run_report.py join --manifest docs/ab/manifest.json --suites test-reports \
    --outputs evals/replay/out --run-id <host run id> --attempt <n> --sha <commit> --out report.json
```

One file per suite, named `<suite with / -> __>.json` — the name `run` writes and
the only name `join` looks for. The joined file holds exactly the eight fields of
the page (`run_id`, `attempt`, `sha`, `tree_sha`, `manifest_sha256`, `status`,
`tests`, `outputs`): `sha` is the 40-hex commit `git rev-parse` resolves from what
was given (a branch or `HEAD` is resolved, never written as typed), `tree_sha`
its `^{tree}`, `manifest_sha256` the sha256 of the manifest's bytes, and
`outputs` the folder with a trailing `/`. `status` is `complete` only when every
suite of the manifest has a file that says `complete`; a missing file, an
unfinished one or a suite in the manifest with no report leaves `incomplete`,
exit 1, and names each one on stdout. `join` exits 2 with a refusal instead when
it cannot answer at all: `argument_invalid`, `manifest_missing`,
`manifest_invalid`, `report_invalid`, `report_suite_differs`, `outputs_missing`,
`sha_invalid`, `git_failed` — printed as `{"refused": code, "code": code,
"detail": ...}`, one code under both names for the sprint's reader and for the
seed runner.

## The two arms

The candidate arm (B) runs the script from its own tree, in the repository root,
one call per suite; that is what CI does now. The reference arm (A) runs on
`main`, which has no copy of this file: it runs the script from the candidate's
tree against the other tree,

```
python <candidate>/scripts/run_report.py run --root <tree of main> --suite core/tests --out ...
```

`--root` is the tree whose tests run: the script clears its own directory off
`sys.path` first, enters the root, and puts the root in its place, so nothing of
its own tree is imported and a test module of the measured tree that shadows one
of its `scripts/` siblings resolves to the measured tree. `--suite` is resolved
against the root, `--out` against the caller's directory. `scripts/tests` proves
this by running a tree that has no copy of the script from a third directory,
with a test asserting its own cwd, the root's own helper module and the absence
of the script's directory from `sys.path`.

CI: the suite step of `ci.yml` calls `run` per suite instead of `python -m
unittest discover`, keeps the order, the one-after-the-other loop, the
`current-counts.json` parsed from the same text and the same exit code, and its
last step uploads `test-reports/` and `current-counts.json` with `if: always()`
after an action pinned by its full commit id. It stays serial (the parallel job
was tried and rejected in PR #158); the work added per suite is the recorder and
one JSON write per test, so the job's time is the same within the 20 s the step
may cost more.

## Checks it carries

`scripts/tests/test_run_report.py` (21 tests, about 19 s on a busy runner): every
kind of result against unittest's own totals, text and exit code; a module that
will not load; a `setUpModule` error; a skip inside a subTest keeping the test's
own row; a started test no answer named written `error`; a test whose file is
outside the tree refused by name; a run killed in the middle; an inherited test's
concrete class; a tree run from outside with nothing of the script's tree
imported; two suites with one class name keeping their own ids through `join`; a
non-ASCII test on a `cp1252` console; the eight fields and the computed hashes;
every refusal; one real suite whose ids equal the number `scripts/count_tests.py`
reads; and the CI step. The control `s-rep-join-refuses-an-absent-manifest`
(registry file `docs/controls/registry/scripts__run_report.json`) proves the
refusal through the shipped entry point, with a clean twin.

## Limits

- Whoever can change the tree can change the report: the recorder runs inside the
  process under test, so a test — or a module imported by one — can rewrite the
  file, replace `unittest`'s result class, or exit before the end. The report is
  evidence for Detect (two runs of the same tree that disagree), never proof of
  its own honesty; the artifact is only as good as the run that wrote it.
- One id is one row: two test modules that import the same base class both run
  it, and its row merges under the base class's own file. That is also how
  `count_tests` counts it for the class's module, so a suite's row count still
  matches the loader's number.
- The rows are at most a fifth of a second behind the run; a killed run keeps the
  tests it had finished, not the one it was in.
- `join` reads results, not reasons: two arms that both fail are `same` to the
  compare, and only the suite reports keep the text.
- The manifest of the sprint is `docs/ab/manifest.json`, which arrives with the
  sprint A/B compare; until then `join` refuses by name when it is not there.
