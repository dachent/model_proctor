#!/usr/bin/env python3
"""run_report — one result per test for one run, and the joined report of an arm.

    python scripts/run_report.py run --suite core/tests --out reports/core__tests.json
    python scripts/run_report.py run --root <other tree> --suite core/tests --out ...
    python scripts/run_report.py join --manifest docs/ab/manifest.json --suites reports \\
        --outputs evals/replay/out --run-id 51234567890 --attempt 1 --sha <commit> \\
        --out report.json

`run` is `python -m unittest discover -s <suite>` with a recorder beside it: the
same suite, order, text, streams and exit code, plus one row per test,
`<path>::<Class>.<method>` (the concrete class for an inherited test), with
`pass`, `fail`, `error` or `skipped` and its seconds. A failing subTest fails its
test, an expected failure passes, an unexpected success fails, and a module that
will not load or a failing setUpClass/setUpModule keeps its own row. The report
says `incomplete` until the run ends, when it is renamed `complete`.

`join` is the one report of the page `docs/steps/S11-inc-B.md`: `complete` only
when every manifest suite has a finished report, and the tree and the manifest
hash computed here, never typed. A suite report is
`<suites>/<suite with / -> __>.json`, the name `run` writes.

`--root` is the tree whose tests run; nothing of this script's tree is imported,
so it measures `main` (which has no copy of this file) from the candidate tree.
`--suite` resolves against the root, `--out` against the caller's directory.
Whoever can change the tree can change the report (Detect).

Stdlib only, Python 3.10.
"""
import argparse
import hashlib
import json
import os
import re
import subprocess
import sys
import time
import traceback
import unittest

# The controls this module ships; core/control_registry.py scans it.
CONTROLS = ("s-rep-join-refuses-an-absent-manifest",)
SUITE_SCHEMA = "bvh.run.suite/1"
MANIFEST_SCHEMA = "bvh.ab.manifest/1"
RESULTS = ("pass", "fail", "error", "skipped")
RANK = {"pass": 0, "skipped": 1, "fail": 2, "error": 3}
HEX40 = re.compile(r"^[0-9a-f]{40}$")
WRITE_EVERY_S = 0.2


class Refused(RuntimeError):
    """The command cannot answer; the code is printed and the status is 2."""
    def __init__(self, code, detail=""):
        super().__init__(detail or code)
        self.code, self.detail = code, detail


def _refuse(code, detail=""):
    raise Refused(code, detail)


# ---------------------------------------------------------------------------
# one suite


class _Paths:
    """The id of a test is `<path>::<Class>.<method>`; a file outside the root is named."""

    def __init__(self, root, suite):
        self.root, self.suite, self.outside = root, suite.rstrip("/"), []

    def module(self, name):
        module = sys.modules.get(name)
        file = getattr(module, "__file__", None) if module is not None else None
        if not (file and os.path.isabs(file)):
            return "%s/%s.py" % (self.suite, name.replace(".", "/"))
        if file.endswith((".pyc", ".pyo")):
            file = file[:-1]
        try:
            rel = os.path.relpath(file, self.root).replace(os.sep, "/")
        except ValueError:
            rel = file.replace(os.sep, "/")
        if (rel == ".." or rel.startswith("../") or os.path.isabs(rel)
                or ":" in rel.split("/")[0]) and rel not in self.outside:
            self.outside.append(rel)
        return rel

    def foreign(self, key):
        return key.split("::", 1)[0] in self.outside


def _case_of(test):
    """The test case behind a subTest: a result names the case that ran, never `_SubTest`."""
    case = getattr(test, "test_case", None)
    return case if isinstance(case, unittest.TestCase) else test


def _holder_id(description, paths):
    """`setUpClass (pkg.mod.Cls)` or `setUpModule (pkg.mod)`, by the module it names."""
    hook, _, rest = description.partition(" (")
    parts = (rest.rstrip(")").strip() if rest else description).split(".")
    for cut in range(len(parts), 0, -1):
        prefix = ".".join(parts[:cut])
        module = sys.modules.get(prefix)
        if module is not None and getattr(module, "__file__", None):
            tail = ".".join(parts[cut:]) or prefix
            return "%s::%s.%s" % (paths.module(prefix), tail, hook)
    return "%s::%s" % (paths.suite, description)


def _test_id(test, paths):
    test = _case_of(test)
    if getattr(test, "description", None) and not hasattr(test, "_testMethodName"):
        return _holder_id(test.description, paths)
    failed = getattr(unittest.loader, "_FailedTest", None)
    if failed is not None and isinstance(test, failed):
        name = getattr(test, "_testMethodName", "unknown")
        return "%s::%s" % (paths.module(name), name)
    cls = type(test)
    return "%s::%s.%s" % (paths.module(getattr(cls, "__module__", "")), cls.__name__,
                          getattr(test, "_testMethodName", None) or "runTest")


class _Record(unittest.TextTestResult):
    """unittest's own text result, plus one row per test."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.paths = self.rows = self.saved = None
        self._started, self._seen = {}, {}

    def startTest(self, test):
        super().startTest(test)
        self._started[id(test)] = time.perf_counter()
        self._seen.setdefault(_test_id(test, self.paths), self._started[id(test)])
        self._save()

    def stopTest(self, test):
        started = self._started.pop(id(test), None)
        super().stopTest(test)
        row = self.rows.get(_test_id(test, self.paths)) if started is not None else None
        if row is not None and not row["seconds"]:
            row["seconds"] = round(time.perf_counter() - started, 4)
        self._save()

    def finish(self):
        """Every test startTest saw has a row: one that none of the answers named is an error."""
        now = time.perf_counter()
        for key, started in self._seen.items():
            if key in self.rows or self.paths.foreign(key):
                continue
            self.rows[key] = {"result": "error", "seconds": round(now - started, 4)}

    def _save(self):
        if self.saved is not None:
            self.saved()

    def _mark(self, test, result):
        key = _test_id(test, self.paths)
        if self.paths.foreign(key):
            return
        row = self.rows.setdefault(key, {"result": "pass", "seconds": 0.0})
        if RANK[result] > RANK[row["result"]]:
            row["result"] = result

    def addSuccess(self, test):
        super().addSuccess(test); self._mark(test, "pass")

    def addFailure(self, test, err):
        super().addFailure(test, err); self._mark(test, "fail")

    def addError(self, test, err):
        super().addError(test, err); self._mark(test, "error")

    def addSkip(self, test, reason):
        super().addSkip(test, reason); self._mark(test, "skipped")

    def addExpectedFailure(self, test, err):
        super().addExpectedFailure(test, err); self._mark(test, "pass")

    def addUnexpectedSuccess(self, test):
        super().addUnexpectedSuccess(test); self._mark(test, "fail")

    def addSubTest(self, test, subtest, err):
        super().addSubTest(test, subtest, err)
        if err is not None:
            case = _case_of(test)
            self._mark(case, "fail" if issubclass(err[0], case.failureException)
                       else "error")


class _Runner(unittest.TextTestRunner):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, resultclass=_Record, **kwargs)


def _replace(temp, path):
    """A rename that a reader holding the file open on Windows cannot defeat."""
    for attempt in range(20):
        try:
            os.replace(temp, path)
            return
        except PermissionError:
            if attempt == 19:
                raise
            time.sleep(0.05)


class _Sink:
    """The report on disk: a temp file replaced by a rename, as it grows."""

    def __init__(self, path, document):
        self.path, self.document = path, document
        self.temp, self._at, self._rows = path + ".tmp", 0.0, False

    def write(self, force=False):
        now = time.monotonic()
        if not force and self.document["tests"] and not self._rows:
            force = True                       # the first finished test is worth a write
        if not force and now - self._at < WRITE_EVERY_S:
            return
        self._at = now
        self._rows = self._rows or bool(self.document["tests"])
        parent = os.path.dirname(self.path)
        if parent:
            os.makedirs(parent, exist_ok=True)
        with open(self.temp, "w", encoding="utf-8", newline="\n") as handle:
            json.dump(self.document, handle, ensure_ascii=False, indent=2)
            handle.write("\n")
        _replace(self.temp, self.path)

    def close(self, status, exit_code):
        self.document.update(status=status, exit_code=exit_code)
        self.write(force=True)


def _enter(root):
    """The tree's modules first; nothing of this script's tree stays on the path."""
    here = os.path.dirname(os.path.abspath(__file__))
    sys.path[:] = [p for p in sys.path if os.path.abspath(p or os.getcwd()) != here]
    os.chdir(root)
    sys.path.insert(0, root)


def cmd_run(args):
    root = os.path.abspath(args.root or os.getcwd())
    out = os.path.abspath(args.out)
    _enter(root)
    document = {"schema": SUITE_SCHEMA, "suite": args.suite, "status": "incomplete",
                "exit_code": None, "tests": {}}
    sink = _Sink(out, document)
    seen = {}

    class Runner(_Runner):
        def _makeResult(self):
            result = super()._makeResult()
            result.paths = _Paths(root, args.suite)
            result.rows, result.saved = document["tests"], sink.write
            return result

        def run(self, test):
            result = super().run(test)
            result.finish()
            seen["result"] = result
            return result

    argv = [sys.argv[0] or "python", "discover", "-s", args.suite]
    status, code = "complete", 0
    try:
        unittest.TestProgram(module=None, argv=argv, testRunner=Runner, exit=True)
    except SystemExit as exc:
        raw = exc.code
        code = 0 if raw is None else (int(raw) if isinstance(raw, int) else 1)
        if raw is not None and not isinstance(raw, int):
            print(str(raw), file=sys.stderr)
    except KeyboardInterrupt:
        status, code = "incomplete", 1
        traceback.print_exc()
    except BaseException:
        status, code = "failed", 1
        traceback.print_exc()
    result = seen.get("result")
    outside = list(result.paths.outside) if result is not None else []
    if outside:
        status, code = "failed", 2
    sink.close(status, code)
    if outside:
        # A test whose file is not in this tree has no honest row: it is named.
        print(json.dumps({"refused": "test_outside_root", "code": "test_outside_root",
                          "detail": outside}, indent=2))
    return code


# ---------------------------------------------------------------------------
# the joined report


def _read(path, code):
    try:
        with open(path, "rb") as handle:
            return json.loads(handle.read().decode("utf-8-sig"))
    except OSError as exc:
        _refuse(code, "%s: %s" % (path, type(exc).__name__))
    except ValueError as exc:
        _refuse(code, "%s: %s" % (path, exc))


def _manifest(path):
    if not os.path.isfile(path):
        _refuse("manifest_missing", path)
    data = _read(path, "manifest_invalid")
    if not isinstance(data, dict) or data.get("schema") != MANIFEST_SCHEMA:
        _refuse("manifest_invalid", "%s: schema must be %r" % (path, MANIFEST_SCHEMA))
    for field in ("suites", "outputs"):
        listed = data.get(field)
        if not isinstance(listed, list) or not listed or not all(
                isinstance(name, str) and name.strip() for name in listed):
            _refuse("manifest_invalid",
                    "%s: %s must be a non-empty list of paths" % (path, field))
    if len(set(data["suites"])) != len(data["suites"]):
        _refuse("manifest_invalid", "%s: a suite is named twice" % path)
    return data


def _git(root, argv, code):
    """One git call: a git that cannot run is `git_failed`, a bad revision is `code`."""
    try:
        run = subprocess.run(["git", "-C", root] + list(argv), capture_output=True,
                             text=True, timeout=300)
    except (OSError, subprocess.TimeoutExpired) as exc:
        _refuse("git_failed", "%s: %s" % (type(exc).__name__, exc))
    if run.returncode != 0:
        _refuse(code, (run.stderr or run.stdout).strip()[-300:])
    return run.stdout.strip()


def _suite_report(folder, suite):
    path = os.path.join(folder, suite.replace("/", "__") + ".json")
    if not os.path.isfile(path):
        return None, "no report at %s" % path
    data = _read(path, "report_invalid")
    if not isinstance(data, dict) or data.get("schema") != SUITE_SCHEMA:
        _refuse("report_invalid", "%s: schema must be %r" % (path, SUITE_SCHEMA))
    if data.get("suite") != suite:
        _refuse("report_suite_differs", "%s names suite %r, the manifest %r"
                % (path, data.get("suite"), suite))
    if not isinstance(data.get("tests"), dict):
        _refuse("report_invalid", "%s: tests must be an object" % path)
    found = {}
    for name, row in data["tests"].items():
        value = row.get("result") if isinstance(row, dict) else row
        if value not in RESULTS:
            _refuse("report_invalid", "%s: %s is %r" % (path, name, value))
        found[name] = value
    return {"status": data.get("status"), "tests": found}, ""


def _write(path, document):
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    with open(path + ".tmp", "w", encoding="utf-8", newline="\n") as handle:
        json.dump(document, handle, ensure_ascii=False, indent=2)
        handle.write("\n")
    _replace(path + ".tmp", path)


def cmd_join(args):
    root = os.path.abspath(args.root or os.getcwd())
    if args.attempt < 1:
        _refuse("argument_invalid", "--attempt must be a positive integer")
    if not str(args.run_id).strip():
        _refuse("argument_invalid", "--run-id must name the host's run")
    manifest_path = os.path.abspath(args.manifest)
    manifest = _manifest(manifest_path)
    with open(manifest_path, "rb") as handle:
        digest = hashlib.sha256(handle.read()).hexdigest()
    resolved = _git(root, ["rev-parse", "%s^{commit}" % args.sha,
                           "%s^{commit}^{tree}" % args.sha], "sha_invalid").split()
    if len(resolved) != 2 or not all(HEX40.match(part) for part in resolved):
        _refuse("sha_invalid", "%r is not a commit of %s" % (args.sha, root))
    commit, tree = resolved
    if not os.path.isdir(args.outputs):
        _refuse("outputs_missing", args.outputs)
    tests, unfinished = {}, []
    for suite in manifest["suites"]:
        report, why = _suite_report(args.suites, suite)
        if report is None or report["status"] != "complete":
            unfinished.append({"suite": suite, "why": why or
                               "the suite report is %r" % (report and report["status"])})
            continue
        tests.update(report["tests"])
    status = "complete" if not unfinished else "incomplete"
    document = {"run_id": str(args.run_id), "attempt": args.attempt, "sha": commit,
                "tree_sha": tree, "manifest_sha256": digest, "status": status,
                "tests": tests,
                "outputs": args.outputs.replace("\\", "/").rstrip("/") + "/"}
    _write(args.out, document)
    print(json.dumps({"out": args.out, "status": status, "tests": len(tests),
                      "unfinished": unfinished}, indent=2))
    return 0 if status == "complete" else 1


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    commands = parser.add_subparsers(dest="command", required=True)
    run = commands.add_parser("run", help="one suite, one report")
    for name in ("--suite", "--out", "--root"):
        run.add_argument(name, required=name != "--root", default=None)
    join = commands.add_parser("join", help="the manifest's suites, one report")
    for name in ("--manifest", "--suites", "--outputs", "--sha", "--out", "--root"):
        join.add_argument(name, required=name != "--root", default=None)
    join.add_argument("--run-id", required=True, dest="run_id")
    join.add_argument("--attempt", required=True, type=int)
    args = parser.parse_args(sys.argv[1:] if argv is None else list(argv))
    try:
        return cmd_run(args) if args.command == "run" else cmd_join(args)
    except Refused as exc:
        # `refused` is the sprint page's name; `code` is the one a seed reads.
        print(json.dumps({"refused": exc.code, "code": exc.code,
                          "detail": exc.detail}, indent=2))
        return 2


if __name__ == "__main__":
    sys.exit(main())
