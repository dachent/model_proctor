#!/usr/bin/env python3
"""run_suites — the CI suite matrix, in parallel, inside the one `suites` job.

    python scripts/run_suites.py --counts current-counts.json --jobs 4 \
        --suite packages/arguspilot/tests ... --split core/tests \
        --alone harnesses/kimi-code/delegate/tests

The workflow's literal `$suites = @( ... )` array is the only list of suites;
this script holds none. `--split`, `--alone` and a duplicate `--suite` are
refused unless they name the list exactly once.

One child mode does all the loading, split or not: `--child <suite> <result
file> [module ...]` discovers the suite with unittest's own discovery (as
`python -m unittest discover -s <suite>` from the repository root sees it: the
root is importable, `scripts/` is not), keeps the tests of the modules it was
given, runs them, and writes the ids it loaded plus the counts it observed on
the TestResult to that file. The parent takes every count from that file, never
from printed text; a missing, unreadable or incomplete file, an exit code that
contradicts it, or ids that differ from the suite's full discovery (missing,
twice, foreign) make the matrix red. `failed` is failures + errors +
unexpected successes.

Each part gets its own TEMP/TMP/TMPDIR. One deadline governs the whole matrix
(15 minutes by default): a part gets what is left of it, a part over its share
is killed with its whole process tree, and its output so far is printed. A
part's full output is printed the moment it ends, under a lock, so the log
never interleaves two parts. After the suites that run alone, any process
still holding their temporary directories is ended before the others start.

Stdlib only, Python 3.10.
"""
import argparse
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

DEFAULT_DEADLINE_S = 900
MODULES_PER_PART = 5
MAX_PARTS = 8
RESULT_KEYS = ("suite", "modules", "ids", "ran", "failures", "errors", "skipped",
               "expected_failures", "unexpected_successes", "was_successful")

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
        self.result = None

    @property
    def label(self):
        if self.modules is None:
            return f"{self.suite} (discover)"
        return f"{self.suite} part {self.index}/{self.of}: {', '.join(self.modules)}"


def modules_of(suite_dir, root="."):
    """The test modules of a suite, by file name, as discovery finds them."""
    return sorted(item.stem for item in (Path(root) / suite_dir).glob("test_*.py"))


def parts_for(module_count):
    """How many parts a split suite gets, computed from the files found."""
    if module_count < 2:
        return 1
    return max(2, min(MAX_PARTS, -(-module_count // MODULES_PER_PART)))


def plan(suites, splits, root="."):
    """The parts, with a split suite's modules spread over its computed groups."""
    parts = []
    for suite in suites:
        names = modules_of(suite, root)
        wanted = splits.get(suite, 0)
        k = parts_for(len(names)) if wanted is None else int(wanted or 0)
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


def check_names(suites, splits, alone):
    """Every suite is named once, and only names from the list are split or alone."""
    twice = sorted({suite for suite in suites if suites.count(suite) > 1})
    if twice:
        raise SuiteError(f"a suite is listed twice: {twice}")
    known = set(suites)
    unknown = sorted((set(splits) | set(alone)) - known)
    if unknown:
        raise SuiteError(f"not in the suite list: {unknown}")


def _walk_ids(suite):
    ids = []
    for item in suite:
        if isinstance(item, unittest.TestSuite):
            ids.extend(_walk_ids(item))
        else:
            ids.append(item.id())
    return ids


def check_partition(parts, suites, splits, root="."):
    """A split suite's parts load exactly the test ids discovery finds.

    File names are not enough: discovery may load a package below the suite, or
    skip a file, and a part may pick up a test the plan never counted. The
    comparison is on ids, in both directions and with no id twice.
    """
    for suite in splits:
        mine = [part for part in parts if part.suite == suite]
        if not mine or all(part.modules is None for part in mine):
            continue
        planned = [module for part in mine for module in (part.modules or [])]
        twice = sorted({module for module in planned if planned.count(module) > 1})
        if twice:
            raise SuiteError(f"{suite}: modules in two parts: {twice}")
        expected = set(discovery_ids(suite, root))
        loaded = []
        for part in mine:
            if part.problem:
                raise SuiteError(f"{part.label}: {part.problem}")
            if not part.ids:
                raise SuiteError(f"{part.label}: the result file holds no test ids")
            loaded.extend(part.ids)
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
            raise SuiteError(f"{suite}: {len(extra)} ids discovery does not load, "
                             f"first: {extra[:3]}")


def discovery_ids(suite, root=".", timeout_s=600):
    """unittest's own discovery of a suite, as test ids.

    It runs in its own process: discovery imports the suite's modules, and a
    module that kills a process on import must not kill the matrix.
    """
    result = Path(tempfile.mkdtemp(prefix="ids-")) / "ids.json"
    command = [sys.executable, str(Path(__file__).resolve()), "--child", suite,
               str(result)]
    try:
        proc = subprocess.run(command, cwd=str(root), capture_output=True, text=True,
                              encoding="utf-8", errors="replace", timeout=timeout_s)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise SuiteError(f"{suite}: discovery could not run: {exc}")
    try:
        return list(read_result(result)["ids"])
    except (OSError, ValueError, KeyError) as exc:
        raise SuiteError(f"{suite}: discovery wrote no ids (exit {proc.returncode}): "
                         f"{exc} {(proc.stderr or '')[-200:]}")


def read_result(path):
    """The child's result file, refused when it is missing, unreadable or short."""
    doc = json.loads(Path(path).read_text(encoding="utf-8"))
    if not isinstance(doc, dict):
        raise SuiteError("the result file is not an object")
    missing = [key for key in RESULT_KEYS if key not in doc]
    if missing:
        raise SuiteError(f"the result file lacks {missing}")
    return doc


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


def end_leftovers(markers, echo=print):
    """End processes whose command line still names one of `markers`.

    The delegate suite's tests start children of their own; one that outlives
    the suite would run beside the next parts. This runs after the suites that
    are alone, before the parallel wave.
    """
    if os.name != "nt" or not markers:
        return []
    script = ("Get-CimInstance Win32_Process | Where-Object { $_.CommandLine -ne $null } "
              "| Where-Object { $m = $_.CommandLine; "
              + " -or ".join(f"$m.Contains('{marker}')" for marker in markers)
              + " } | Select-Object ProcessId, Name | ConvertTo-Json -Compress")
    try:
        proc = subprocess.run(["pwsh", "-NoProfile", "-NonInteractive", "-Command",
                               script], capture_output=True, text=True, timeout=120)
    except (OSError, subprocess.SubprocessError):
        return []
    try:
        found = json.loads(proc.stdout or "[]")
    except ValueError:
        return []
    if isinstance(found, dict):
        found = [found]
    ended = []
    for item in found:
        pid = item.get("ProcessId")
        if not isinstance(pid, int) or pid in (os.getpid(),):
            continue
        _kill_tree(pid)
        ended.append({"pid": pid, "name": item.get("Name")})
    if ended:
        echo(f"ended {len(ended)} process(es) left by the suite that ran alone: "
             f"{ended}", flush=True)
    return ended


def _print_part(part, echo, lock):
    """One part's full output, in one piece, the moment the part ends."""
    with lock:
        echo("", flush=True)
        echo("=" * 72, flush=True)
        echo(f"=== {part.label} ===", flush=True)
        echo("=" * 72, flush=True)
        echo(part.output.rstrip("\n"), flush=True)
        if part.problem:
            echo(f"PART FAILED: {part.problem}", flush=True)


def run_part(part, root, base_env, budget_s, tree):
    """Run one part through the child mode; every count comes from its file."""
    started = time.time()
    if budget_s <= 0:
        part.problem = "no time left before the matrix deadline"
        return part
    tmp = Path(tempfile.mkdtemp(prefix="suite-", dir=str(root)))
    env = dict(base_env)
    env["TEMP"] = env["TMP"] = env["TMPDIR"] = str(tmp)
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    result = Path(tempfile.mkdtemp(prefix="result-", dir=str(root))) / "result.json"
    command = ([sys.executable, str(Path(__file__).resolve()), "--child",
                part.suite, str(result)] + (part.modules or []))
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
    if part.problem is None:
        try:
            doc = read_result(result)
        except (OSError, ValueError, SuiteError) as exc:
            part.problem = f"the result file cannot be used: {exc}"
        else:
            part.result = doc
            part.ids = list(doc["ids"])
            part.ran = int(doc["ran"])
            part.skipped = int(doc["skipped"])
            part.failed = (int(doc["failures"]) + int(doc["errors"])
                           + int(doc["unexpected_successes"]))
            ok = bool(doc["was_successful"])
            if ok != (part.returncode == 0):
                part.problem = (f"the child exited {part.returncode} but its result "
                                f"says wasSuccessful={ok}")
            elif part.failed == 0 and not ok:
                part.problem = "the result says not successful and counts no failure"
            elif part.ran == 0:
                part.problem = "the part ran zero tests"
    shutil.rmtree(result.parent, ignore_errors=True)
    return part


def run_matrix(suites, splits, jobs, deadline_s, root, base_env, echo=print,
               tree=None, alone=()):
    """The whole matrix under one deadline; each part printed as it ends."""
    tree = tree or os.getcwd()
    check_names(suites, splits, alone)
    parts = plan(suites, splits, ".")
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
    if first:
        end_leftovers([str(root)], echo)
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
                             "call for; <suite>=<n> pins the count")
    parser.add_argument("--alone", action="append", default=[],
                        help="a suite that runs first, with nothing beside it")
    parser.add_argument("--jobs", type=int, default=4, help="concurrent parts")
    parser.add_argument("--deadline-s", type=int, default=DEFAULT_DEADLINE_S,
                        help="the whole matrix's deadline; a part gets what is left")
    parser.add_argument("--counts", default="current-counts.json")
    parser.add_argument("--root", default=None,
                        help="where the parts' temp dirs live (default: a fresh temp dir)")
    parser.add_argument("--child", nargs=argparse.REMAINDER,
                        help="internal: run one part and write its result file")
    args = parser.parse_args(argv)

    if args.child:
        return run_child(args.child)

    if not args.suite:
        parser.error("at least one --suite is required")
    splits = {}
    for item in args.split:
        suite, sep, count = item.partition("=")
        if sep and not count.strip():
            print(f"MATRIX FAILED: --split {suite}= needs a number", flush=True)
            return 1
        splits[suite] = int(count) if sep else None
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


_DEFAULT_PATH = None


def _default_path():
    """The interpreter's own sys.path, without this process's additions."""
    global _DEFAULT_PATH
    if _DEFAULT_PATH is None:
        proc = subprocess.run([sys.executable, "-c",
                               "import json, sys; print(json.dumps(sys.path))"],
                              capture_output=True, text=True, timeout=120)
        try:
            entries = json.loads(proc.stdout or "[]")
        except ValueError:
            entries = []
        _DEFAULT_PATH = [str(Path(entry).resolve()) for entry in entries if entry]
    return _DEFAULT_PATH


def _child_path(suite):
    """The child's sys.path, as `python -m unittest discover -s <suite>` sees it.

    From the repository root, `-m` puts the working directory first and
    discovery adds the suite's own folder; nothing a caller imported (this
    script's `scripts/`, a test's own additions) is on it.
    """
    root = str(Path.cwd().resolve())
    suite_dir = str(Path(suite).resolve())
    keep = [suite_dir, root]
    for entry in _default_path():
        if entry not in keep:
            keep.append(entry)
    return keep


def run_child(argv):
    """One part: discover, keep this part's modules, run, write the result file."""
    if len(argv) < 2:
        print("--child needs <suite> and a result file", file=sys.stderr)
        return 2
    suite, result_path = argv[0], argv[1]
    modules = argv[2:]
    sys.path[:] = _child_path(suite)
    loader = unittest.TestLoader()
    try:
        discovered = loader.discover(str(Path(suite).resolve()))
    except Exception as exc:  # a module that cannot be imported is a failed part
        print(f"cannot discover {suite}: {exc}", file=sys.stderr)
        return 2
    wanted = set(modules)
    if wanted:
        discovered = _only_modules(discovered, wanted)
    ids = _walk_ids(discovered)
    runner = unittest.TextTestRunner(verbosity=1)
    outcome = runner.run(discovered)
    doc = {
        "suite": suite,
        "modules": sorted(wanted),
        "ids": ids,
        "ran": outcome.testsRun,
        "failures": len(outcome.failures),
        "errors": len(outcome.errors),
        "skipped": len(outcome.skipped),
        "expected_failures": len(outcome.expectedFailures),
        "unexpected_successes": len(outcome.unexpectedSuccesses),
        "was_successful": outcome.wasSuccessful(),
    }
    target = Path(result_path)
    target.parent.mkdir(parents=True, exist_ok=True)
    temp = target.with_suffix(".tmp")
    temp.write_text(json.dumps(doc, indent=2, sort_keys=True), encoding="utf-8")
    os.replace(temp, target)
    return 0 if doc["was_successful"] else 1


def _only_modules(suite, wanted):
    """The tests of `wanted` modules, keeping each suite's own shape."""
    kept = unittest.TestSuite()
    for item in suite:
        if isinstance(item, unittest.TestSuite):
            inner = _only_modules(item, wanted)
            if inner.countTestCases():
                kept.addTest(inner)
            continue
        module = item.id().split(".")[0]
        if module in wanted:
            kept.addTest(item)
    return kept


if __name__ == "__main__":
    sys.exit(main())
