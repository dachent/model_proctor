# S-REP: the per-test report of a run, and the joined report of an arm

`scripts/run_report.py` writes the input the sprint A/B compare reads (the format
on the page `docs/steps/S11-inc-B.md`); CI printed totals only. Two commands, one
file each:

- `run` — one suite, run exactly as `python -m unittest discover -s <suite>` runs
  it, plus one row per test and a statement of what was measured;
- `join` — one report for a whole arm: every suite of `docs/ab/manifest.json`,
  with the tree and the manifest's blob read from git.

## The run

```
python scripts/run_report.py run --suite core/tests --out test-reports/core__tests.json
python scripts/run_report.py run --root <another tree> --suite core/tests --out <file>
```

`run` builds and runs the suite through `unittest`'s own `TestProgram` with
`argv = [..., "discover", "-s", <suite>]`, a `TestLoader` subclass that remembers
which module collected each test, and a `TextTestResult` subclass that writes the
rows beside the text. The suite, the order, `sys.argv`, the text, the streams and
the exit code are unittest's own; `scripts/tests/test_run_report.py` compares both
runs of the same throw-away suite character for character, apart from the elapsed
time on the `Ran N tests in ...` line.

A row is `<path>::<Class>.<method>` — the file that **collected** the test (a
class imported into two modules is a row in each; two classes of one name are
`#2`, `#3`), the concrete class, the method — with `result` one of `pass`, `fail`,
`error`, `skipped` and its `seconds`. A failing subTest fails its test, an error
in one makes it an error, a skip in one skips the test that ran it: every answer
names the test case, never unittest's `_SubTest`. An expected failure passes and
an unexpected success fails. A module that will not load, a failing `setUpClass`
or `setUpModule` or `tearDownClass`/`tearDownModule`, and a test that leaves the
process (`sys.exit` in a fixture, `os._exit`) each keep their own row or their own
`incomplete` file. A test whose file is outside the tree has no honest id: it is
not a row, `run` names it and refuses (`test_outside_root`, exit 2).

The report names what it measured: `commit`, `tree` and `dirty` from git (a tree
that is no repository is `not_a_repository`; `dirty` is true when any tracked file
of the tree differs in content, staged or not — `git status --porcelain
--untracked-files=no` over the whole tree — or when an untracked file lies in the
suite's folder, `git status --porcelain --untracked-files=all -- <suite>`; both run
with `GIT_OPTIONAL_LOCKS=0`, a touched time stamp is not a change, the run's own
report and `test-reports/` are untracked outside a suite and do not count, and a
git call that fails refuses the run rather than calling it clean), and
`run_id`/`attempt` from `GITHUB_RUN_ID`/`GITHUB_RUN_ATTEMPT` when the host sets
them. An old report at the
path is removed before the first write, and a removal or first write that fails
stops the run red by name. It says `incomplete` before discovery starts, and
`complete` with the run's exit code only if the run returned normally and every
test the suite collected before the run has a row — one a class or module hook
took away is accounted for by the hook's row — so a test that stops the result
(`result.stop()`) or any other lost or invented row is `failed`, with both numbers
in `note`. Progress is written at most every fifth of a second; a progress write
that fails is silent, the last one decides, and a last one that fails makes the
run red with the reason on stderr.

## The joined report

```
python scripts/run_report.py join --manifest docs/ab/manifest.json --suites test-reports \
    --outputs evals/replay/out --run-id <host run id> --attempt <n> --sha <commit> \
    [--manifest-at <commit>] --out report.json
```

One file per suite, named `<suite with / -> __>.json` — the name `run` writes and
the only name `join` looks for. The joined file holds `run_id`, `attempt`, `sha`,
`tree_sha`, `manifest_sha256`, `status`, `tests`, `absent` and `outputs`:
`sha`/`tree_sha` are resolved from git, `manifest_sha256` is the sha256 of the
manifest's **blob** at `--sha` (or at `--manifest-at`, for an arm whose own tree
has none) — the working copy is never read — and `outputs` is an absolute path.

A suite of the manifest that is not in the tree of `--sha` is finished with no
test and listed in `absent`; a suite that is in the tree under another case is
refused (`suite_case_differs`); a suite that is there and has no finished report
leaves `incomplete`; a `complete` report with no test of a suite that has test
files is refused (`report_empty_suite`). Every suite report must name the same
tree — which is how a pull request's merge checkout still matches, its commit
differing while its tree is the base's — carry `dirty` as `true` or `false`, hold
only ids under its own suite folder, come from one run and one attempt, and agree
with `--run-id`/`--attempt`. `--root` must be the top of its tree
(`root_not_top`), and `--manifest` must name a path inside it
(`manifest_outside_root`). Refusals, exit 2, `{"refused": code, "code": code,
"detail": ...}`: `argument_invalid`, `manifest_missing`, `manifest_invalid`,
`manifest_outside_root`, `report_invalid`, `report_suite_differs`,
`report_id_outside_suite`, `report_empty_suite`, `outputs_missing`, `sha_invalid`,
`git_failed`, `not_a_repository`, `root_not_top`, `suite_case_differs`,
`run_elsewhere`, `run_dirty`, `run_mixed`, `run_id_differs`, `attempt_differs`,
`test_outside_root`. An incomplete arm exits 1 with its report written.

CI joins arm B itself: a last step of the `suites` job runs the join over that
run's own `test-reports/` when `docs/ab/manifest.json` is in the tree, prints the
status and the number of tests, is red if the join refuses, and the upload keeps
`report.json` beside the reports.

## From a frozen head to three reports

`<base>` is the frozen head (the base commit), `<head>` the merged candidate, `<R>`
the host run id and `<A>` its attempt. Arm A runs the **base** tree with the
**candidate's** script; arm B is the CI run's own reports.

```
git worktree add --detach ../base <base>          # the base tree, beside the candidate's
mkdir -p evals/replay/out test-reports            # outputs empty until S10 writes them
for s in <the suites of docs/ab/manifest.json>; do
  python scripts/run_report.py run --root ../base --suite "$s" \
      --out "test-reports/${s//\//__}.json"        # arm A, reference
done
GITHUB_RUN_ID=<R> GITHUB_RUN_ATTEMPT=<A> python scripts/run_report.py join \
    --manifest docs/ab/manifest.json --manifest-at <head> --suites test-reports \
    --outputs evals/replay/out --run-id <R> --attempt <A> --sha <base> --out reference.json
```

The repeat is the same two commands in a second run of the same push
(`.github/workflows/ab-arm-a-repeat.yml`, job `repeat`, beside
`ab-arm-a.yml`'s job `reference`; one push starts one run per workflow file, so
the two reports have two run ids — S11-s2's W4; both on an `ab/arm-a/**` branch
whose `docs/ab/arm-a-base.txt` holds `<base>` on its first line; neither is a
required check). Arm B is CI's own run: its suite step writes
`test-reports/<suite>.json` and the artifact `test-reports-<run id>-<attempt>`
keeps them, so

```
python scripts/run_report.py join --manifest docs/ab/manifest.json --suites test-reports \
    --outputs evals/replay/out --run-id <R> --attempt <A> --sha <head> --out candidate.json
```

is the third report. A run outside a host sets `GITHUB_RUN_ID`/`GITHUB_RUN_ATTEMPT`
to the values the join is given, or the join refuses `run_id_differs`.

## Checks it carries

`scripts/tests/test_run_report.py` holds the cases above and one real suite whose
ids equal the number `scripts/count_tests.py` reads. The control
`s-rep-join-refuses-an-absent-manifest` (registry file
`docs/controls/registry/scripts__run_report.json`) proves the refusal through the
shipped entry point, with a clean twin.

## Limits

- Whoever can change the tree can change the report: the recorder runs inside the
  process under test, so a test — or a module imported by one — can rewrite the
  file, replace `unittest`'s result class, or exit before the end. Detect, never
  proof of the report's own honesty.
- The rows are at most a fifth of a second behind the run; a killed run keeps the
  tests it had finished.
- `join` reads results, not reasons: two arms that both fail are `same`.
- A report whose suite folder had tracked changes or an untracked test file is
  refused, so an arm runs on a clean suite; `test-reports/` and
  `current-counts.json` sit outside the suite and do not count as changes.
- The manifest rule is one per sprint, and a sprint that adds a suite while the
  base already has a manifest needs both arms to agree on which manifest is the
  sprint's; that rule is S11's, before sprint 2.
