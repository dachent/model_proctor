#!/usr/bin/env python3
"""run_suites — the CI suite matrix, in parallel, inside the one `suites` job.

    python scripts/run_suites.py --counts current-counts.json --jobs 4 \
        --suite packages/arguspilot/tests --suite harnesses/kimi-code/delegate/tests \
        ... --split core/tests=6

Each *part* is one process: a suite that is not split runs exactly as before
(`python -m unittest discover -s <suite>`), and a split suite runs one process
per group of test modules. Every part gets its own TEMP/TMP/TMPDIR so two parts
never see each other's temporary files, and `PYTHONDONTWRITEBYTECODE=1` so they
never write to the same `__pycache__`.

Strict, as the sequential loop was:

  * every part must print one `Ran N tests in ...` line, run at least one test,
    and exit 0 or 1; anything else (a crash, a timeout, an interrupted run) is
    a failed part;
  * a part's `failures=` and `errors=` are summed into its suite, and a
    non-zero exit with no counted failure is one failure;
  * a split suite's modules must be partitioned exactly: a module in no part,
    or in two parts, fails the matrix;
  * the per-suite counts are written to `current-counts.json` in the same shape
    `scripts/check_baseline.py` reads, and any failure exits 1.

The full output of every part is printed at the end, grouped by suite and in
part order, so the log never interleaves two parts.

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
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

RAN = re.compile(r"(?m)^Ran (\d+) tests? in ")

# A suite's output can carry characters the console's code page cannot encode;
# the log must never fail because of that.
for _stream in (sys.stdout, sys.stderr):
    try:
        _stream.reconfigure(encoding="utf-8", errors="replace")
    except (AttributeError, OSError):
        pass
SKIPPED = re.compile(r"skipped=(\d+)")
COUNTED = re.compile(r"(?:failures|errors)=(\d+)")
DEFAULT_TIMEOUT_S = 1500


class SuiteError(RuntimeError):
    """A part or the partition is not what the matrix requires."""


class Part:
    """One process: a whole suite (`discover`) or a group of its modules."""

    def __init__(self, suite, modules=None, index=1, of=1):
        self.suite = suite
        self.modules = list(modules) if modules else None
        self.index = index
        self.of = of
        self.returncode = None
        self.output = ""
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

    @property
    def command_hint(self):
        if self.modules is None:
            return ["-m", "unittest", "discover", "-s", self.suite]
        return ["run_suites.py --part", self.suite] + self.modules

    def contains(self, module):
        return self.modules is not None and module in self.modules


def modules_of(suite_dir, root="."):
    """The test modules of a suite, by file name, as `discover` would import them."""
    return sorted(item.stem for item in (Path(root) / suite_dir).glob("test_*.py"))


def plan(suites, splits, root="."):
    """The parts, with a split suite's modules spread over `k` even groups."""
    parts = []
    for suite in suites:
        k = int(splits.get(suite, 0) or 0)
        names = modules_of(suite, root)
        if k <= 0 or len(names) < 2:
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


def check_partition(parts, suites, splits, root="."):
    """A split suite's modules appear once and only once across its parts."""
    for suite, k in splits.items():
        if int(k) <= 0:
            continue
        expected = modules_of(suite, root)
        seen = [module for part in parts if part.suite == suite
                for module in (part.modules or [])]
        missing = sorted(set(expected) - set(seen))
        twice = sorted({module for module in seen if seen.count(module) > 1})
        if missing:
            raise SuiteError(f"{suite}: modules in no part: {missing}")
        if twice:
            raise SuiteError(f"{suite}: modules in two parts: {twice}")
        if not seen:
            raise SuiteError(f"{suite}: the split produced no part")


def parse(output, returncode):
    """(ran, skipped, failed) from one part's output; raises when it cannot be read."""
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


def run_part(part, root, base_env, timeout_s, tree):
    """Run one part in its own temp dir and keep its output."""
    started = time.time()
    tmp = Path(tempfile.mkdtemp(prefix="suite-", dir=str(root)))
    env = dict(base_env)
    env["TEMP"] = env["TMP"] = env["TMPDIR"] = str(tmp)
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    if part.modules is None:
        command = [sys.executable, "-m", "unittest", "discover", "-s", part.suite]
    else:
        command = ([sys.executable, str(Path(__file__).resolve()), "--part",
                    part.suite] + part.modules)
    try:
        proc = subprocess.run(command, cwd=str(tree), env=env, capture_output=True,
                              text=True, encoding="utf-8", errors="replace",
                              timeout=timeout_s)
        part.returncode = proc.returncode
        part.output = (proc.stdout or "") + (proc.stderr or "")
    except subprocess.TimeoutExpired as exc:
        part.returncode = None
        part.output = ((exc.stdout or "") if isinstance(exc.stdout, str)
                       else (exc.stdout or b"").decode("utf-8", "replace"))
        part.output += ((exc.stderr or "") if isinstance(exc.stderr, str)
                        else (exc.stderr or b"").decode("utf-8", "replace"))
        part.problem = f"timed out after {timeout_s}s"
    except OSError as exc:
        part.returncode = None
        part.output = ""
        part.problem = f"could not start: {exc}"
    part.seconds = time.time() - started
    if part.problem is None:
        try:
            part.ran, part.skipped, part.failed = parse(part.output, part.returncode)
        except SuiteError as exc:
            part.problem = str(exc)
    shutil.rmtree(tmp, ignore_errors=True)
    return part


def run_matrix(suites, splits, jobs, timeout_s, root, base_env, echo=print,
               tree=None, alone=()):
    # the tree is the working directory; `root` is only where part temp dirs live
    parts = plan(suites, splits, ".")
    check_partition(parts, suites, splits, ".")
    order = {suite: index for index, suite in enumerate(suites)}
    # the longest parts first, so the pool does not end on one straggler
    tree = tree or os.getcwd()
    # a suite named `--alone` runs first with nothing else beside it: its tests
    # are timing-sensitive (subprocess ceilings, WMI), and a part that fails
    # only under load is not something to loosen.
    first = [part for part in parts if part.suite in alone]
    queue = sorted([part for part in parts if part.suite not in alone],
                   key=lambda part: (order[part.suite], -len(part.modules or [])))
    results = []
    started = time.time()
    for part in first:
        part = run_part(part, root, base_env, timeout_s, tree)
        results.append(part)
        verdict = part.problem or f"ran {part.ran}, failed {part.failed}"
        echo(f"[{part.seconds:6.1f}s] {part.label} -> {verdict}", flush=True)
    with ThreadPoolExecutor(max_workers=max(1, jobs)) as pool:
        futures = []
        for part in queue:
            futures.append(pool.submit(run_part, part, root, base_env,
                                       timeout_s, tree))
        for future in futures:
            part = future.result()
            results.append(part)
            verdict = part.problem or f"ran {part.ran}, failed {part.failed}"
            echo(f"[{part.seconds:6.1f}s] {part.label} -> {verdict}", flush=True)
    total = time.time() - started
    results.sort(key=lambda part: (order[part.suite], part.index))
    return results, total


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


def print_grouped(results, echo=print):  # noqa: D401 - a small printer
    for part in results:
        echo("", flush=True)
        echo("=" * 72, flush=True)
        echo(f"=== {part.label} ===", flush=True)
        echo("=" * 72, flush=True)
        echo(part.output.rstrip("\n"), flush=True)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--suite", action="append", default=[],
                        help="a suite directory, in the order the matrix runs them")
    parser.add_argument("--split", action="append", default=[],
                        help="<suite>=<parts>: split this suite over that many processes")
    parser.add_argument("--jobs", type=int, default=4, help="concurrent parts")
    parser.add_argument("--alone", action="append", default=[],
                        help="a suite that runs first, with nothing beside it")
    parser.add_argument("--timeout-s", type=int, default=DEFAULT_TIMEOUT_S,
                        help="one part's ceiling; a part over it fails")
    parser.add_argument("--counts", default="current-counts.json")
    parser.add_argument("--root", default=None,
                        help="where the parts' temp dirs live (default: a fresh temp dir)")
    parser.add_argument("--part", nargs=argparse.REMAINDER,
                        help="internal: run one part's modules in this process")
    args = parser.parse_args(argv)

    if args.part:
        return run_one_part(args.part)

    if not args.suite:
        parser.error("at least one --suite is required")
    splits = {}
    for item in args.split:
        suite, _, count = item.partition("=")
        splits[suite] = int(count or 0)
    root = Path(args.root) if args.root else Path(tempfile.mkdtemp(prefix="ci-suites-"))
    root.mkdir(parents=True, exist_ok=True)
    base_env = {key: value for key, value in os.environ.items()}
    try:
        try:
            results, total = run_matrix(args.suite, splits, args.jobs, args.timeout_s,
                                        root, base_env, alone=args.alone)
        except SuiteError as exc:
            Path(args.counts).write_text("{}", encoding="utf-8")
            print(f"MATRIX FAILED: {exc}", flush=True)
            return 1
        counts, problems = summarise(results, args.suite)
        Path(args.counts).write_text(json.dumps(counts, indent=2, sort_keys=True),
                                     encoding="utf-8")
        print_grouped(results)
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
    import unittest

    loader = unittest.TestLoader()
    try:
        suite_tests = loader.loadTestsFromNames(modules)
    except Exception as exc:  # a module that cannot be imported is a failed part
        print(f"cannot load {modules}: {exc}", file=sys.stderr)
        return 2
    runner = unittest.TextTestRunner(verbosity=1)
    result = runner.run(suite_tests)
    return 0 if result.wasSuccessful() else 1


if __name__ == "__main__":
    sys.exit(main())
