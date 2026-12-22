#!/usr/bin/env python3
"""run_suites — the CI suite matrix, in parallel, inside the one `suites` job.

    python scripts/run_suites.py --counts current-counts.json --jobs 4 \
        --suite packages/arguspilot/tests --suite harnesses/kimi-code/delegate/tests \
        ... --split core/tests --alone harnesses/kimi-code/delegate/tests

The workflow's literal `$suites = @( ... )` array is the only list of suites;
this script holds none. `--split` and `--alone` may only name suites from that
list, and a name that is not in it fails the matrix.

Each *part* is one process: a suite that is not split runs exactly as before
(`python -m unittest discover -s <suite>`), and a split suite runs one process
per group of modules, the group count computed from the files found (five
modules a part, at most eight). Every part gets its own TEMP/TMP/TMPDIR so two
parts never see each other's temporary files.

One deadline governs the whole matrix (15 minutes by default): each part's
timeout is what is left of it, a part over its share is killed with its whole
process tree (a grandchild that holds the pipe would otherwise block the read)
and its output so far is printed. A part's full output is printed the moment it
ends, under a lock, so the log never interleaves two parts.

Strict, as the sequential loop was, and stricter:

  * every part must print one `Ran N tests in ...` line, run at least one test,
    and exit 0 or 1; anything else (a crash, a deadline overrun, an interrupted
    run) is a failed part;
  * a part's `failures=` and `errors=` are summed into its suite, and a
    non-zero exit with no counted failure is one failure;
  * a split suite's modules must be partitioned, and its parts' test ids must
    equal unittest's own discovery of that suite - a test id the parts do not
    load, or one they load twice, fails the matrix in either direction;
  * the per-suite counts are written to `current-counts.json` in the shape
    `scripts/check_baseline.py` reads, and any failure exits 1.

Stdlib only, Python 3.10.
"""
import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

RAN = re.compile(r"(?m)^Ran (\d+) tests? in ")
SKIPPED = re.compile(r"skipped=(\d+)")
COUNTED = re.compile(r"(?:failures|errors)=(\d+)")
IDS_LINE = "# run_suites ids: "
DEFAULT_DEADLINE_S = 900
MODULES_PER_PART = 5
MAX_PARTS = 8

# A suite's output can carry characters the console's code page cannot encode;
# the log must never fail because of that.
for _stream in (sys.stdout, sys.stderr):
    try:
        _stream.reconfigure(encoding="utf-8", errors="replace")
    except (AttributeError, OSError):
        pass


class SuiteError(RuntimeError):
    """A part, a name or the partition is not what the matrix requires."""


class Part:
    """One process: a whole suite (`discover`) or a group of its modules."""

    def __init__(self, suite, modules=None, index=1, of=1):
        self.suite = suite
        self.modules = list(modules) if modules else None
        self.index = index
        self.of = of
        self.returncode = None
        self.output = ""
        self.ids = []
        self.ran = 0
        self.skipped = 0
        self.failed = 0
        self.seconds = 0.0
        self.problem = None

    @property
    def label(self):
        if self.modules is None:
            return f"{self.suite} (discover)"
        return f"{self.suite} part {self.index}/{self.of}: {', '.join(self.modules)}"


def modules_of(suite_dir, root="."):
    """The test modules of a suite, by file name, as `discover` would import them."""
    return sorted(item.stem for item in (Path(root) / suite_dir).glob("test_*.py"))


def parts_for(module_count):
    """How many parts a split suite gets, computed from the files found.

    Five modules a part, at least two for a suite that can be split and never
    more than eight; the count is never typed in the workflow, so a suite that
    gains or loses a module re-balances itself.
    """
    if module_count < 2:
        return 1
    return max(2, min(MAX_PARTS, -(-module_count // MODULES_PER_PART)))


def plan(suites, splits, root="."):
    """The parts, with a split suite's modules spread over its computed groups."""
    parts = []
    for suite in suites:
        names = modules_of(suite, root)
        wanted = splits.get(suite, 0)
        if wanted is None:
            k = parts_for(len(names))
        else:
            k = int(wanted or 0)
        if k <= 1 or len(names) < 2:
            parts.append(Part(suite))
            continue
        k = min(k, len(names))
        groups = [[] for _ in range(k)]
        loads = [0] * k
        sizes = {name: (Path(root) / suite / (name + ".py")).stat().st_size
                 for name in names}
        for name in sorted(names, key=lambda item: (-sizes[item], item)):
            target = loads.index(min(loads))
            groups[target].append(name)
            loads[target] += sizes[name]
        for index, group in enumerate(groups, 1):
            parts.append(Part(suite, sorted(group), index, k))
    return parts


def discovered_ids(suite, root=".", timeout_s=300):
    """unittest's own discovery of a suite, as test ids (nothing is run).

    Discovery imports every candidate module, so it runs in its own process:
    a module in the tree that kills a process on import must not kill the
    matrix.
    """
    command = [sys.executable, str(Path(__file__).resolve()), "--ids", suite]
    try:
        proc = subprocess.run(command, cwd=str(root), capture_output=True, text=True,
                              encoding="utf-8", errors="replace", timeout=timeout_s)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise SuiteError(f"{suite}: discovery could not run: {exc}")
    for line in (proc.stdout or "").splitlines():
        if line.startswith(IDS_LINE):
            try:
                return json.loads(line[len(IDS_LINE):])
            except ValueError:
                break
    raise SuiteError(f"{suite}: discovery printed no test ids "
                     f"(exit {proc.returncode}): {(proc.stderr or '')[-300:]}")


def _walk_ids(suite):
    ids = []
    for item in suite:
        if isinstance(item, unittest.TestSuite):
            ids.extend(_walk_ids(item))
        else:
            ids.append(item.id())
    return ids


def check_names(suites, splits, alone):
    """`--split` and `--alone` may only name suites from the workflow's list."""
    known = set(suites)
    unknown = sorted((set(splits) | set(alone)) - known)
    if unknown:
        raise SuiteError(f"not in the suite list: {unknown}")


def check_partition(parts, suites, splits, root="."):
    """A split suite's parts load exactly the test ids discovery finds.

    File names are not enough: discovery may load a package below the suite, or
    skip a file, and a part that loads a module by name may pick up a test the
    plan never counted. The comparison is on ids, in both directions.
    """
    for suite, _k in splits.items():
        mine = [part for part in parts if part.suite == suite]
        if not mine or all(part.modules is None for part in mine):
            continue
        planned = [module for part in mine for module in (part.modules or [])]
        twice = sorted({module for module in planned if planned.count(module) > 1})
        if twice:
            raise SuiteError(f"{suite}: modules in two parts: {twice}")
        expected = set(discovered_ids(suite, root))
        loaded = [test_id for part in mine for test_id in part.ids]
        if any(part.ids == [] and part.problem is None for part in mine):
            raise SuiteError(f"{suite}: a part reported no test ids")
        seen = set()
        for test_id in loaded:
            if test_id in seen:
                raise SuiteError(f"{suite}: a test id is loaded twice: {test_id}")
            seen.add(test_id)
        missing = sorted(expected - seen)
        extra = sorted(seen - expected)
        if missing:
            raise SuiteError(f"{suite}: {len(missing)} test ids in no part, "
                             f"first: {missing[:3]}")
        if extra:
            raise SuiteError(f"{suite}: {len(extra)} test ids discovery does not "
                             f"load, first: {extra[:3]}")


def parse(output, returncode):
    """(ran, skipped, failed) from one part's output; raises when unreadable."""
    match = RAN.search(output)
    if not match:
        raise SuiteError(f"the part exited {returncode} and printed no "
                         f"'Ran N tests in ...' line")
    ran = int(match.group(1))
    if ran == 0:
        raise SuiteError("the part ran zero tests")
    skipped = int(SKIPPED.search(output).group(1)) if SKIPPED.search(output) else 0
    failed = sum(int(item) for item in COUNTED.findall(output))
    if returncode not in (0, 1):
        raise SuiteError(f"the part exited {returncode}")
    if returncode != 0 and failed == 0:
        failed = 1
    return ran, skipped, failed


def _kill_tree(pid):
    """Kill a process and everything it started; a grandchild holds the pipe."""
    try:
        if os.name == "nt":
            subprocess.run(["taskkill", "/F", "/T", "/PID", str(pid)],
                           capture_output=True, timeout=30)
        else:
            os.killpg(pid, 9)
    except (OSError, subprocess.SubprocessError):
        pass


def _print_part(part, echo, lock):
    """One part's full output, in one piece, the moment the part ends."""
    with lock:
        echo("", flush=True)
        echo("=" * 72, flush=True)
        echo(f"=== {part.label} ===", flush=True)
        echo("=" * 72, flush=True)
        for line in part.output.rstrip("\n").splitlines():
            if line.startswith(IDS_LINE):
                continue
            echo(line, flush=True)
        if part.problem:
            echo(f"PART FAILED: {part.problem}", flush=True)


def run_part(part, root, base_env, budget_s, tree):
    """Run one part with what is left of the deadline, killing its whole tree."""
    started = time.time()
    if budget_s <= 0:
        part.problem = "no time left before the matrix deadline"
        part.seconds = 0.0
        return part
    tmp = Path(tempfile.mkdtemp(prefix="suite-", dir=str(root)))
    env = dict(base_env)
    env["TEMP"] = env["TMP"] = env["TMPDIR"] = str(tmp)
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    if part.modules is None:
        command = [sys.executable, "-m", "unittest", "discover", "-s", part.suite]
    else:
        command = ([sys.executable, str(Path(__file__).resolve()), "--part",
                    part.suite] + part.modules)
    chunks = []
    try:
        proc = subprocess.Popen(command, cwd=str(tree), env=env,
                                stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                text=True, encoding="utf-8", errors="replace",
                                bufsize=1)

        def reader():
            try:
                for line in proc.stdout:
                    chunks.append(line)
            except (OSError, ValueError):
                pass

        thread = threading.Thread(target=reader, daemon=True)
        thread.start()
        try:
            part.returncode = proc.wait(timeout=budget_s)
        except subprocess.TimeoutExpired:
            _kill_tree(proc.pid)
            try:
                part.returncode = proc.wait(timeout=30)
            except subprocess.TimeoutExpired:
                proc.kill()
            part.problem = f"timed out after {budget_s:.0f}s (matrix deadline)"
        thread.join(timeout=20)
        part.output = "".join(chunks)
        try:
            proc.stdout.close()
        except (OSError, ValueError):
            pass
    except OSError as exc:
        part.problem = f"could not start: {exc}"
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    part.seconds = time.time() - started
    for line in part.output.splitlines():
        if line.startswith(IDS_LINE):
            try:
                part.ids = json.loads(line[len(IDS_LINE):])
            except ValueError:
                part.problem = part.problem or "the part's test-id line is unreadable"
    if part.problem is None:
        try:
            part.ran, part.skipped, part.failed = parse(part.output, part.returncode)
        except SuiteError as exc:
            part.problem = str(exc)
    return part


def run_matrix(suites, splits, jobs, deadline_s, root, base_env, echo=print,
               tree=None, alone=()):
    """The whole matrix under one deadline; each part printed as it ends."""
    tree = tree or os.getcwd()
    check_names(suites, splits, alone)
    parts = plan(suites, splits, ".")
    # a suite named `--alone` runs first with nothing beside it: its tests are
    # timing-sensitive (subprocess ceilings, WMI), and a part that fails only
    # under load is not something to loosen.
    first = [part for part in parts if part.suite in alone]
    order = {suite: index for index, suite in enumerate(suites)}
    queue = sorted([part for part in parts if part.suite not in alone],
                   key=lambda part: (order[part.suite], -len(part.modules or [])))
    results = []
    lock = threading.Lock()
    started = time.time()

    def budget():
        return deadline_s - (time.time() - started)

    def finish(part):
        results.append(part)
        _print_part(part, echo, lock)
        verdict = part.problem or f"ran {part.ran}, failed {part.failed}"
        echo(f"[{part.seconds:6.1f}s] {part.label} -> {verdict}", flush=True)
        return part

    for part in first:
        finish(run_part(part, root, base_env, budget(), tree))
    with ThreadPoolExecutor(max_workers=max(1, jobs)) as pool:
        futures = [pool.submit(run_part, part, root, base_env, budget(), tree)
                   for part in queue]
        for future in futures:
            finish(future.result())
    total = time.time() - started
    check_partition(results, suites, splits, ".")
    ordered = sorted(results, key=lambda part: (order[part.suite], part.index))
    return ordered, total


def summarise(results, suites):
    """The per-suite counts, or the list of reasons the matrix is red."""
    counts, problems = {}, []
    for suite in suites:
        parts = [part for part in results if part.suite == suite]
        if not parts:
            problems.append(f"{suite}: no part ran")
            continue
        for part in parts:
            if part.problem:
                problems.append(f"{part.label}: {part.problem}")
        counts[suite] = {
            "ran": sum(part.ran for part in parts),
            "skipped": sum(part.skipped for part in parts),
            "failed": sum(part.failed for part in parts),
        }
        if not any(part.problem for part in parts) and counts[suite]["ran"] == 0:
            problems.append(f"{suite}: ran zero tests")
        if counts[suite]["failed"]:
            problems.append(f"{suite}: {counts[suite]['failed']} failed")
    return counts, problems


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--suite", action="append", default=[],
                        help="a suite directory, in the order the matrix runs them")
    parser.add_argument("--split", action="append", default=[],
                        help="<suite>: split it over as many processes as its files "
                             "call for (five modules a part); <suite>=<n> pins it")
    parser.add_argument("--alone", action="append", default=[],
                        help="a suite that runs first, with nothing beside it")
    parser.add_argument("--jobs", type=int, default=4, help="concurrent parts")
    parser.add_argument("--deadline-s", type=int, default=DEFAULT_DEADLINE_S,
                        help="the whole matrix's deadline; a part gets what is left")
    parser.add_argument("--counts", default="current-counts.json")
    parser.add_argument("--root", default=None,
                        help="where the parts' temp dirs live (default: a fresh temp dir)")
    parser.add_argument("--part", nargs=argparse.REMAINDER,
                        help="internal: run one part's modules in this process")
    parser.add_argument("--ids", default=None,
                        help="internal: print discovery's test ids for a suite")
    args = parser.parse_args(argv)

    if args.part:
        return run_one_part(args.part)
    if args.ids:
        return run_discovery(args.ids)

    if not args.suite:
        parser.error("at least one --suite is required")
    splits = {}
    for item in args.split:
        suite, sep, count = item.partition("=")
        # `--split <suite>` computes the count from the files found; an
        # explicit `=<n>` is kept for the runner's own tests only
        splits[suite] = int(count) if sep and count else None
    root = Path(args.root) if args.root else Path(tempfile.mkdtemp(prefix="ci-suites-"))
    root.mkdir(parents=True, exist_ok=True)
    base_env = {key: value for key, value in os.environ.items()}
    try:
        try:
            results, total = run_matrix(args.suite, splits, args.jobs,
                                        args.deadline_s, root, base_env,
                                        alone=args.alone)
        except SuiteError as exc:
            Path(args.counts).write_text("{}", encoding="utf-8")
            print(f"MATRIX FAILED: {exc}", flush=True)
            return 1
        counts, problems = summarise(results, args.suite)
        Path(args.counts).write_text(json.dumps(counts, indent=2, sort_keys=True),
                                     encoding="utf-8")
        print("", flush=True)
        print("suite".ljust(46) + "ran".rjust(6) + "skip".rjust(6)
              + "fail".rjust(6) + "secs".rjust(8), flush=True)
        for suite in args.suite:
            seconds = sum(part.seconds for part in results if part.suite == suite)
            entry = counts.get(suite, {"ran": 0, "skipped": 0, "failed": 0})
            print(suite.ljust(46) + str(entry["ran"]).rjust(6)
                  + str(entry["skipped"]).rjust(6) + str(entry["failed"]).rjust(6)
                  + f"{seconds:8.1f}", flush=True)
        print("".ljust(46) + f"{total:8.1f} wall", flush=True)
        if problems:
            for problem in problems:
                print(f"MATRIX FAILED: {problem}", flush=True)
            return 1
        return 0
    finally:
        shutil.rmtree(root, ignore_errors=True)


def run_discovery(suite):
    """The ids unittest's own discovery finds for `suite`."""
    start = str(Path(suite).resolve())
    loader = unittest.TestLoader()
    try:
        found = loader.discover(start)
    except Exception as exc:
        print(f"cannot discover {suite}: {exc}", file=sys.stderr)
        return 2
    print(IDS_LINE + json.dumps(_walk_ids(found)), flush=True)
    return 0


def run_one_part(argv):
    """One part: the suite's modules, loaded from the suite's own directory."""
    if not argv:
        print("--part needs <suite> and at least one module", file=sys.stderr)
        return 2
    suite, modules = argv[0], argv[1:]
    if not modules:
        print("--part needs at least one module", file=sys.stderr)
        return 2
    sys.path.insert(0, str(Path(suite).resolve()))
    loader = unittest.TestLoader()
    try:
        suite_tests = loader.loadTestsFromNames(modules)
    except Exception as exc:  # a module that cannot be imported is a failed part
        print(f"cannot load {modules}: {exc}", file=sys.stderr)
        return 2
    print(IDS_LINE + json.dumps(_walk_ids(suite_tests)), flush=True)
    runner = unittest.TextTestRunner(verbosity=1)
    result = runner.run(suite_tests)
    return 0 if result.wasSuccessful() else 1


if __name__ == "__main__":
    sys.exit(main())
