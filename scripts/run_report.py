#!/usr/bin/env python3
"""run_report — one result per test for one run, and the joined report of an arm.

    python scripts/run_report.py run --suite core/tests --out reports/core__tests.json
    python scripts/run_report.py run --root <other tree> --suite core/tests --out ...
    python scripts/run_report.py join --manifest docs/ab/manifest.json --suites reports \\
        --outputs evals/replay/out --run-id 51234567890 --attempt 1 --sha <commit> \\
        [--manifest-at <commit>] --out report.json

`run` is `python -m unittest discover -s <suite>` with a recorder beside it: the
same suite, order, argv, text, streams and exit code, plus one row per test,
`<path>::<Class>.<method>`, collected the way unittest collected it (a class
imported into two modules is a row per module; two classes of one name are named
`#2`), with `pass`, `fail`, `error` or `skipped` and its seconds. A failing
subTest fails its test, an error in one makes it an error, a skip in one skips
the test that ran it. The report names what it measured: commit, tree, whether
tracked files were changed, and the host's run id and attempt. It says
`incomplete` before discovery starts and `complete` only when the run returned
normally and its rows fit `testsRun`; a test whose file is outside the tree, or
a row set that does not fit, is named and refused.

`join` is the one report of `docs/steps/S11-inc-B.md`: `complete` only when every
manifest suite that exists in the tree has a finished report, the suites come
from one run and one attempt of that tree, and the manifest's blob there is what
was hashed. `--root` is the tree; nothing of this script's tree is imported.

Whoever can change the tree can change the report (Detect). Stdlib only, 3.10.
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
HOOKS = ("setUpClass", "tearDownClass", "setUpModule", "tearDownModule")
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
# ids


class _Paths:
    """The id of a test: the file that collected it, its class and its method."""

    def __init__(self, root, suite, loader=None):
        self.root, self.suite, self.loader = root, suite.rstrip("/"), loader
        self.outside, self.by_key, self.by_token, self.alive = [], {}, {}, {}

    def module(self, name, record=True):
        module = sys.modules.get(name)
        file = getattr(module, "__file__", None) if module is not None else None
        if not (file and os.path.isabs(file)):
            return "%s/%s.py" % (self.suite, name.replace(".", "/"))
        return self.file(file, record)

    def file(self, file, record=True):
        if file.endswith((".pyc", ".pyo")):
            file = file[:-1]
        try:
            rel = os.path.relpath(file, self.root).replace(os.sep, "/")
        except ValueError:
            rel = file.replace(os.sep, "/")
        if record and (rel == ".." or rel.startswith("../") or os.path.isabs(rel)
                       or ":" in rel.split("/")[0]) and rel not in self.outside:
            self.outside.append(rel)
        return rel

    def of(self, test):
        """The file unittest collected this test from, else the class's own."""
        origin = getattr(self.loader, "origin", {}).get(id(test))
        if origin:
            return self.file(origin)
        own = self.module(type(test).__module__, record=False)
        if own not in self.outside and not (own == ".." or own.startswith("../")
                                            or os.path.isabs(own)):
            return own
        name = getattr(test, "_testMethodName", "") or ""
        candidate = "%s/%s.py" % (self.suite, name.replace(".", "/"))
        if name and name != "runTest" and os.path.isfile(
                os.path.join(self.root, *candidate.split("/"))):
            return candidate            # a synthetic test of a module that would not load
        return self.module(type(test).__module__)

    def unique(self, test, key):
        """One id per test object; two objects with one name are `#2`, `#3`, ..."""
        token = id(test)
        if token in self.by_token:
            return self.by_token[token]
        found, index = key, 2
        while found in self.by_key:
            found, index = "%s#%d" % (key, index), index + 1
        self.alive[token] = test                 # keep it, so its id() is never reused
        self.by_key[found] = token
        self.by_token[token] = found
        return found

    def foreign(self, key):
        return key.split("::", 1)[0] in self.outside


def _case_of(test):
    """The test case behind a subTest: a result names the case that ran, never `_SubTest`."""
    case = getattr(test, "test_case", None)
    return case if isinstance(case, unittest.TestCase) else test


def _vendor(test):
    """A test unittest did not build from this tree's classes: its own name."""
    for label in ("_FailedTest", "_ErrorHolder"):
        kind = getattr(getattr(unittest, "loader" if label == "_FailedTest" else "suite"),
                       label, None)
        if kind is not None and isinstance(test, kind):
            return label
    return None


def _holder_id(description, paths):
    """`setUpClass (pkg.mod.Cls)` or `setUpModule (pkg.mod)`, by the module it names."""
    hook, _, rest = description.partition(" (")
    parts = (rest.rstrip(")").strip() if rest else description).split(".")
    for cut in range(len(parts), 0, -1):
        prefix = ".".join(parts[:cut])
        module = sys.modules.get(prefix)
        if module is not None and getattr(module, "__file__", None):
            return "%s::%s.%s" % (paths.module(prefix), ".".join(parts[cut:]) or prefix,
                                  hook)
    return "%s::%s" % (paths.suite, description)


def _test_id(test, paths):
    test = _case_of(test)
    if getattr(test, "description", None) and not hasattr(test, "_testMethodName"):
        return paths.unique(test, _holder_id(test.description, paths))
    if _vendor(test) == "_FailedTest":
        name = getattr(test, "_testMethodName", "unknown")
        return paths.unique(test, "%s::%s" % (paths.module(name), name))
    return paths.unique(test, "%s::%s.%s" % (
        paths.of(test), type(test).__name__,
        getattr(test, "_testMethodName", None) or "runTest"))


def _flatten(suite):
    for test in suite:
        if isinstance(test, unittest.TestSuite):
            yield from _flatten(test)
        else:
            yield test


class _Loader(unittest.TestLoader):
    """unittest's loader, remembering which module collected each test."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.origin = {}

    def loadTestsFromModule(self, module, *args, **kwargs):
        suite = super().loadTestsFromModule(module, *args, **kwargs)
        file = getattr(module, "__file__", None)
        if file:
            for test in _flatten(suite):
                self.origin.setdefault(id(test), file)
        return suite


# ---------------------------------------------------------------------------
# one suite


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
        """Every test startTest saw has a row: one that no answer named is an error."""
        now = time.perf_counter()
        for key, started in self._seen.items():
            if key in self.rows or self.paths.foreign(key):
                continue
            self.rows[key] = {"result": "error", "seconds": round(now - started, 4)}

    def case_rows(self):
        return [key for key in self.rows if key.rsplit(".", 1)[-1] not in HOOKS]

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
    """The report on disk: a temp file replaced by a rename, as it grows.

    A progress write that fails is silent — the next one may succeed — but the
    last one decides the run, and a reader that holds the file cannot lose it.
    """

    def __init__(self, path, document):
        self.path, self.document = path, document
        self.temp, self._at, self._rows = path + ".tmp", 0.0, False
        self.failed = None

    def write(self, force=False):
        now = time.monotonic()
        if not force and self.document["tests"] and not self._rows:
            force = True                       # the first finished test is worth a write
        if not force and now - self._at < WRITE_EVERY_S:
            return True
        self._at = now
        try:
            parent = os.path.dirname(self.path)
            if parent:
                os.makedirs(parent, exist_ok=True)
            with open(self.temp, "w", encoding="utf-8", newline="\n") as handle:
                json.dump(self.document, handle, ensure_ascii=True, indent=2)
                handle.write("\n")
            _replace(self.temp, self.path)
        except OSError as exc:
            self.failed = "%s: %s" % (type(exc).__name__, exc)
            return False
        self.failed = None
        self._rows = self._rows or bool(self.document["tests"])
        return True

    def close(self, status, exit_code):
        self.document.update(status=status, exit_code=exit_code)
        return self.write(force=True)


def _enter(root):
    """The tree's modules first; nothing of this script's tree stays on the path."""
    here = os.path.dirname(os.path.abspath(__file__))
    sys.path[:] = [p for p in sys.path if os.path.abspath(p or os.getcwd()) != here]
    os.chdir(root)
    sys.path.insert(0, root)


def _git(root, argv, code, binary=False):
    try:
        run = subprocess.run(["git", "-C", root] + list(argv), capture_output=True,
                             text=not binary, timeout=300)
    except (OSError, subprocess.TimeoutExpired) as exc:
        _refuse("git_failed", "%s: %s" % (type(exc).__name__, exc))
    if run.returncode != 0:
        detail = (run.stderr or run.stdout or b"")
        detail = detail.decode("utf-8", "replace") if binary else detail
        _refuse(code, detail.strip()[-300:])
    return run.stdout if binary else run.stdout.strip()


def _facts(root):
    """What this run measured: the commit, its tree, and whether it was dirty."""
    resolved = _git(root, ["rev-parse", "HEAD", "HEAD^{tree}"], "not_a_repository").split()
    if len(resolved) != 2 or not all(HEX40.match(part) for part in resolved):
        _refuse("not_a_repository", "%s names no commit" % root)
    dirty = subprocess.run(["git", "-C", root, "diff-index", "--quiet", "HEAD", "--"],
                           capture_output=True, timeout=300).returncode != 0
    return {"commit": resolved[0], "tree": resolved[1], "dirty": dirty}


def _host(name, kind=str):
    value = os.environ.get(name, "").strip()
    if not value:
        return None
    try:
        return kind(value)
    except ValueError:
        return None


def _status_code(result):
    if not result.wasSuccessful():
        return 1
    none = getattr(sys.modules.get("unittest.main"), "_NO_TESTS_EXITCODE", None)
    if none is not None and result.testsRun == 0 and not result.skipped:
        return none
    return 0


def cmd_run(args):
    root = os.path.abspath(args.root or os.getcwd())
    out = os.path.abspath(args.out)
    _enter(root)
    facts = _facts(root)
    document = {"schema": SUITE_SCHEMA, "suite": args.suite, "status": "incomplete",
                "exit_code": None, "commit": facts["commit"], "tree": facts["tree"],
                "dirty": facts["dirty"], "run_id": _host("GITHUB_RUN_ID"),
                "attempt": _host("GITHUB_RUN_ATTEMPT", int), "tests": {}}
    sink = _Sink(out, document)
    sink.write(force=True)                     # incomplete on disk before discovery
    consumed = {}

    class Runner(_Runner):
        def _makeResult(self):
            result = super()._makeResult()
            result.paths = _Paths(root, args.suite, loader)
            result.rows, result.saved = document["tests"], sink.write
            return result

        def run(self, test):
            result = super().run(test)
            result.finish()
            consumed["result"] = result
            return result

    loader = _Loader()
    argv = [sys.argv[0] or "python", "discover", "-s", args.suite]
    sys.argv[:] = argv
    status, code = "complete", 0
    try:
        program = unittest.TestProgram(module=None, argv=argv, testLoader=loader,
                                       testRunner=Runner, exit=False)
    except SystemExit as exc:                  # a test left the run: never complete
        raw = exc.code
        status, code = "failed", 0 if raw is None else (int(raw) if isinstance(raw, int)
                                                        else 1)
    except KeyboardInterrupt:
        sink.close("incomplete", 1)
        raise
    except BaseException:
        status, code = "failed", 1
        traceback.print_exc()
    else:
        code = _status_code(program.result)
    result = consumed.get("result")
    if result is not None and status == "complete" and len(result.case_rows()) != result.testsRun:
        status = "failed"                      # a row lost or invented: not a report
    outside = list(result.paths.outside) if result is not None else []
    if outside:
        status, code = "failed", 2
    written = sink.close(status, code)
    if outside:
        # A test whose file is not in this tree has no honest id: it is named.
        print(json.dumps({"refused": "test_outside_root", "code": "test_outside_root",
                          "detail": outside}, indent=2))
        return 2
    if not written:
        # The last write is the report: without it the run is red, not green.
        print("run_report: the report %s could not be written: %s"
              % (out, sink.failed), file=sys.stderr)
        return 1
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


def _relative(path, root):
    try:
        rel = os.path.relpath(path, root).replace(os.sep, "/")
    except ValueError:
        return None
    return None if rel in (".", "..") or rel.startswith("../") else rel


def _manifest(args, root, commit):
    """(suite list, sha256 of the manifest's bytes) — from the tree, never the working copy."""
    path = os.path.abspath(args.manifest)
    rel = _relative(path, root)
    if rel is None:
        if not os.path.isfile(path):
            _refuse("manifest_missing", path)
        with open(path, "rb") as handle:
            raw = handle.read()                # the caller's own copy, outside the tree
    else:
        at = args.manifest_at or commit
        raw = _git(root, ["cat-file", "blob", "%s:%s" % (at, rel)], "manifest_missing", True)
    try:
        data = json.loads(raw.decode("utf-8-sig"))
    except (UnicodeError, ValueError) as exc:
        _refuse("manifest_invalid", "%s: %s" % (rel or path, exc))
    if not isinstance(data, dict) or data.get("schema") != MANIFEST_SCHEMA:
        _refuse("manifest_invalid", "%s: schema must be %r" % (rel or path, MANIFEST_SCHEMA))
    for field in ("suites", "outputs"):
        listed = data.get(field)
        if not isinstance(listed, list) or not listed or not all(
                isinstance(name, str) and name.strip() for name in listed):
            _refuse("manifest_invalid",
                    "%s: %s must be a non-empty list of paths" % (rel or path, field))
    if len(set(data["suites"])) != len(data["suites"]):
        _refuse("manifest_invalid", "%s: a suite is named twice" % (rel or path))
    return data, hashlib.sha256(raw).hexdigest()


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
    return {"status": data.get("status"), "tests": found, "tree": data.get("tree"),
            "dirty": data.get("dirty"), "run_id": data.get("run_id"),
            "attempt": data.get("attempt")}, ""


def _write(path, document):
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    with open(path + ".tmp", "w", encoding="utf-8", newline="\n") as handle:
        json.dump(document, handle, ensure_ascii=True, indent=2)
        handle.write("\n")
    _replace(path + ".tmp", path)


def cmd_join(args):
    root = os.path.abspath(args.root or os.getcwd())
    if args.attempt < 1:
        _refuse("argument_invalid", "--attempt must be a positive integer")
    if not str(args.run_id).strip():
        _refuse("argument_invalid", "--run-id must name the host's run")
    _git(root, ["rev-parse", "--git-dir"], "not_a_repository")
    resolved = _git(root, ["rev-parse", "%s^{commit}" % args.sha,
                           "%s^{commit}^{tree}" % args.sha], "sha_invalid").split()
    if len(resolved) != 2 or not all(HEX40.match(part) for part in resolved):
        _refuse("sha_invalid", "%r is not a commit of %s" % (args.sha, root))
    commit, tree = resolved
    manifest, digest = _manifest(args, root, commit)
    if not os.path.isdir(args.outputs):
        _refuse("outputs_missing", args.outputs)
    tests, unfinished, absent, runs = {}, [], [], set()
    for suite in manifest["suites"]:
        if not _git(root, ["ls-tree", "-r", "--name-only", commit, "--", suite],
                    "sha_invalid"):
            absent.append(suite)               # not in this tree: finished with no test
            continue
        report, why = _suite_report(args.suites, suite)
        if report is None:
            unfinished.append({"suite": suite, "why": why})
            continue
        if report["tree"] != tree:
            _refuse("run_elsewhere", "%s ran on tree %r, the tree of %s is %s"
                    % (suite, report["tree"], commit[:7], tree))
        if report["dirty"]:
            _refuse("run_dirty", "%s ran on a tree with tracked changes" % suite)
        runs.add((report["run_id"], report["attempt"]))
        if report["status"] != "complete":
            unfinished.append({"suite": suite,
                               "why": "the suite report is %r" % report["status"]})
            continue
        tests.update(report["tests"])
    if len(runs) > 1:
        _refuse("run_mixed", "suite reports of %d runs or attempts: %s"
                % (len(runs), sorted(runs, key=str)))
    if runs:
        found = runs.pop()
        if found[0] != str(args.run_id):
            _refuse("run_id_differs", "the suite reports name run %r, not %r"
                    % (found[0], str(args.run_id)))
        if found[1] != args.attempt:
            _refuse("attempt_differs", "the suite reports name attempt %r, not %r"
                    % (found[1], args.attempt))
    status = "complete" if not unfinished else "incomplete"
    document = {"run_id": str(args.run_id), "attempt": args.attempt, "sha": commit,
                "tree_sha": tree, "manifest_sha256": digest, "status": status,
                "tests": tests, "absent": absent,
                "outputs": os.path.abspath(args.outputs).replace("\\", "/") + "/"}
    _write(args.out, document)
    print(json.dumps({"out": args.out, "status": status, "tests": len(tests),
                      "absent": absent, "unfinished": unfinished}, indent=2))
    return 0 if status == "complete" else 1


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    commands = parser.add_subparsers(dest="command", required=True)
    run = commands.add_parser("run", help="one suite, one report")
    for name in ("--suite", "--out", "--root"):
        run.add_argument(name, required=name != "--root", default=None)
    join = commands.add_parser("join", help="the manifest's suites, one report")
    for name in ("--manifest", "--suites", "--outputs", "--sha", "--out", "--root",
                 "--manifest-at"):
        join.add_argument(name, required=name not in ("--root", "--manifest-at"),
                          default=None)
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
