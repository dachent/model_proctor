# S-CI step plan: the suite matrix in parallel, inside the one `suites` job

Step `S-CI`, a small separate task before `S2-MT` continues (lead's brief,
2026-12-22). Branch `step/S-CI` cut from `origin/integration/s1`
(`fcbdea0`); one PR into `integration/s1`.

## Problem

The required `suites` job took 19m05s of its 20-minute limit on `2432486`
(`core/tests` 370 s, the delegate suite 402 s, the rest small), with seven
open PRs adding tests. The suites run one after another.

## Change

`.github/workflows/ci.yml` keeps its one `suites` job, `windows-latest`,
Python 3.10, `timeout-minutes: 20` and every step, and the **Suite matrix**
step now calls `scripts/run_suites.py` instead of a sequential loop:

- the suite list stays the literal `$suites = @( ... )` array in `ci.yml` and is
  the only list anywhere: the step builds the runner's `--suite` arguments from
  it, and the script holds no list of its own (S4's reader checks that array);
- every suite is still run, in the same order and with the same command for an
  unsplit suite (`python -m unittest discover -s <suite>`); `core/tests` is
  split by module, largest files first into the least loaded part, over a
  **count computed from the files found** (five modules a part, at most eight),
  so a suite that gains or loses a module re-balances itself and no split
  number is typed in the workflow;
- each part is its own process with its own `TEMP`/`TMP`/`TMPDIR` and
  `PYTHONDONTWRITEBYTECODE=1`, so no part sees another's temporary files;
- the strictness is the sequential loop's, and stricter where it can be:
  a part must print one `Ran N tests in ...` line, run at least one test and
  exit 0 or 1 (a crash, a timeout, an interrupted run or an unreadable part is
  failed); `failures=` and `errors=` are summed per suite; a split suite's
  modules must be partitioned exactly (a module in no part, or in two, fails
  the matrix); one failure fails the job;
- `current-counts.json` keeps its exact shape and `scripts/check_baseline.py`
  is untouched;
- one child mode does all the loading, split or not: it discovers the suite with
  unittest's own discovery (as `python -m unittest discover -s <suite>` from the
  repository root sees it: the root is importable, `scripts/` is not), keeps the
  tests of its modules, runs them, and writes the ids it loaded plus the counts
  it observed on the TestResult to a JSON file. The parent reads no printed
  text: the file is the only source of `ran`, `skipped` and `failed` (failures +
  errors + unexpected successes), and a missing, unreadable or incomplete file,
  an exit code that contradicts it, or ids that differ from the suite's full
  discovery (missing, twice, foreign) make the matrix red;
- one deadline governs the whole matrix (15 minutes): a part gets what is left
  of it, a part over its share is killed with its whole process tree and its
  output so far is printed;
- a part's full output is printed the moment it ends, under a lock, so the log
  never interleaves two parts and a hang cannot leave an empty log;
- the delegate suite runs first with nothing beside it (`--alone`): its
  breakaway/Job-Object tests are timing-sensitive, and the measured runs below
  show it is faster alone (371 s) than alongside the others (511 s) or split
  over three parts (542 s); any process still holding the alone wave's
  temporary directories when it ends is killed before the parallel wave starts,
  and the count is printed (`end_leftovers`); on the runner's run 4 it
  ended one `pwsh.exe`, so this is not a theoretical case.

New files: `scripts/run_suites.py` and `scripts/tests/test_run_suites.py`
(26 tests: the partition and its computed split, the old loop's verdicts on the
review's fixtures, the names and the red cases — a failing test, a crashed
part, a zero-test part, a timeout, a lost test id, a child whose exit code
contradicts its result file — plus two parts seeing different `TEMP`s, the
leftover scan and the counts shape). `scripts/tests` gains 26 tests,
so its `ran` rises from 135; the baseline floor is not touched.

## Isolation and load

Each part's `TEMP` is removed after the part. The delegate suite's
`test_nothing_lands_in_system_temp` therefore scans only its own part's temp
directory. The parts that carry time limits (the runner suite's subprocess
timeouts, the core tree-measurement budgets) run alongside at most `--jobs`
parts; if one of them proves load-sensitive on the runner, it is a finding and
is run alone (a `--suite` with no `--split` is already one part), never
loosened.

## Red evidence

`scripts/tests/test_run_suites.py` shows each of the five red cases above
locally, and the runner's own messages name the part and the reason.

## Measurement

At least three CI runs on the PR head, each through a new commit (not a
re-run), with per-suite and total times read from the job log; the target is
at most 12 minutes with today's tests. The numbers are in the lane report.

## Not in this PR

`.github/workflows/pinned-check.yml` (it runs from `main` and needs the
owner's approval; the matching change is written into "Needs lead or owner"),
`timeout-minutes`, the baselines, and any other lane's file. S4 (PR #156)
adds two steps to `ci.yml`; this change keeps the step list and order, so those
two steps append after **Suite matrix** without touching it.
