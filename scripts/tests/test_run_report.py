#!/usr/bin/env python3
"""`run_report` answers with unittest's own run, and writes what unittest does not.

The throw-away suites below are built in a temp repository: every kind of result,
an inherited test, an imported base, two classes of one name, a module that will
not load, a run killed before discovery, a crash, a report naming another tree,
and a join over suites that are absent, missing or unfinished. Each case is the
behaviour a reader of the report depends on; the text and the exit code are
compared with `python -m unittest discover` itself, not with a copy of it.
"""
import contextlib
import hashlib
import importlib.util
import io
import json
import os
import re
import subprocess
import sys
import tempfile
import time
import unittest
import unittest.runner
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
SCRIPT = ROOT / "scripts" / "run_report.py"
GIT = ["-c", "user.email=agent@example.invalid", "-c", "user.name=agent"]
KINDS = '''import unittest


class Kinds(unittest.TestCase):
    def test_pass(self):
        pass

    def test_fail(self):
        self.assertEqual(1, 2, "one is not two")

    def test_error(self):
        raise RuntimeError("boom")

    @unittest.skip("not today")
    def test_skip(self):
        pass

    def test_subtest(self):
        for n in (1, 2):
            with self.subTest(n=n):
                self.assertEqual(n, 1)

    @unittest.expectedFailure
    def test_expected(self):
        self.fail("expected")

    @unittest.expectedFailure
    def test_unexpected(self):
        pass
'''
KIND_RESULTS = {"test_pass": "pass", "test_fail": "fail", "test_error": "error",
                "test_skip": "skipped", "test_subtest": "fail",
                "test_expected": "pass", "test_unexpected": "fail"}
EDGE = {
    "tests/base_mod.py": '''import unittest


class Base(unittest.TestCase):
    def test_inherited(self):
        pass
''',
    "tests/test_inh.py": '''import unittest
from base_mod import Base


class Child(Base):
    def test_own(self):
        pass
''',
    "tests/test_again.py": '''import unittest
from base_mod import Base


class Again(Base):
    def test_own(self):
        pass
''',
    "tests/test_factory.py": '''import unittest


def make(number):
    class Named(unittest.TestCase):
        def test_one(self):
            self.assertEqual(number, 1)
    return Named


P = make(1)
Q = make(2)
''',
    "tests/test_argv.py": '''import sys
import unittest


class Argv(unittest.TestCase):
    def test_argv_is_unittest_s(self):
        self.assertEqual(sys.argv[1:], ["discover", "-s", "tests"])
''',
}
EDGE_IDS = ["tests/test_again.py::Again.test_inherited",
            "tests/test_again.py::Again.test_own",
            "tests/test_again.py::Base.test_inherited",
            "tests/test_argv.py::Argv.test_argv_is_unittest_s",
            "tests/test_factory.py::Named.test_one",
            "tests/test_factory.py::Named.test_one#2",
            "tests/test_inh.py::Base.test_inherited",
            "tests/test_inh.py::Child.test_inherited",
            "tests/test_inh.py::Child.test_own"]
SAME = '''import unittest


class Same(unittest.TestCase):
    def test_same(self):
        pass
'''
NON_ASCII = '''import unittest


class \u00dcn\u00efcode(unittest.TestCase):
    def test_r\u00e9sum\u00e9(self):
        self.fail("caf\u00e9")

    def test_ok(self):
        pass
'''
SLOW = '''import time
import unittest


class Slow(unittest.TestCase):
    def test_a_quick(self):
        pass

    def test_b_slow(self):
        time.sleep(60)
'''
STUCK = '''import time
time.sleep(60)
'''
SURRENDER = '''import sys
import unittest


class Gives(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        sys.exit(3)

    def test_a(self):
        pass
'''
EXITING = '''import os
import unittest


class Leaves(unittest.TestCase):
    def test_a(self):
        os._exit(0)
'''
STOPPED = '''import unittest


class Stops(unittest.TestCase):
    def test_a(self):
        self._outcome.result.stop()

    def test_b(self):
        pass

    def test_c(self):
        pass
'''
GRABBED = '''import os
import unittest


class Grab(unittest.TestCase):
    def test_takes_the_report_path(self):
        os.remove("r.json")
        os.makedirs("r.json")
'''
HELPER = '''import unittest


class Shared(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        raise unittest.SkipTest("no shared setup")

    def test_shared(self):
        pass
'''
USES = '''import unittest
from helper_mod import Shared
'''
KIT_MODULE = '''import unittest


def setUpModule():
    raise unittest.SkipTest("no tool here")


class Kit(unittest.TestCase):
    def test_one(self):
        pass

    def test_two(self):
        pass
'''
KIT_USES = '''from kit_module import Kit
'''
TWINS = '''import unittest


def make(skips):
    class Named(unittest.TestCase):
        @classmethod
        def setUpClass(cls):
            if skips:
                raise unittest.SkipTest("no")

        def test_one(self):
            pass
    return Named


P = make(True)
Q = make(False)


def load_tests(loader, tests, pattern):
    case = Q("test_one")
    return unittest.TestSuite([P("test_one"), case, case])
'''
MADE = '''import unittest


def make():
    class Named(unittest.TestCase):
        @classmethod
        def setUpClass(cls):
            raise RuntimeError("no setup")

        def test_named(self):
            pass
    return Named


Named = make()
'''
DOUBLE = '''import unittest


class A(unittest.TestCase):
    def test_a(self):
        pass


def load_tests(loader, tests, pattern):
    case = A("test_a")
    return unittest.TestSuite([case, case])
'''
GHOST = '''import unittest


class A(unittest.TestCase):
    def test_a(self):
        ghost = type("Ghost", (unittest.TestCase,), {"test_g": lambda self: None})("test_g")
        self._outcome.result.addSuccess(ghost)

    def test_b(self):
        pass
'''
STOP_WITH_TEARDOWN = '''import unittest


class A(unittest.TestCase):
    def test_a(self):
        self._outcome.result.stop()

    def test_b(self):
        pass

    @classmethod
    def tearDownClass(cls):
        raise RuntimeError("late")
'''


def short_path(path):
    """The 8.3 name of a path, or None when the volume has none."""
    import ctypes
    buffer = ctypes.create_unicode_buffer(1024)
    size = ctypes.windll.kernel32.GetShortPathNameW(str(path), buffer, 1024)
    if not size or size >= 1024:
        return None
    found = buffer.value
    return found if found.lower() != str(path).lower() else None


def junction(link, target):
    """A junction to `target`, which needs no privilege; removed by os.rmdir."""
    done = subprocess.run(["cmd", "/c", "mklink", "/J", str(link), str(target)],
                          capture_output=True, text=True, timeout=120)
    if done.returncode != 0:
        raise unittest.SkipTest("no junction: %s" % done.stderr.strip()[:120])
    return link


def git(directory, *argv, check=True):
    return subprocess.run(["git", "-C", str(directory)] + list(argv),
                          capture_output=True, text=True, timeout=300, check=check)


def tree(files, repo=True):
    base = Path(tempfile.mkdtemp(prefix="run-report-"))
    for name, text in files.items():
        path = base / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    if repo:
        subprocess.run(["git", "init", "-q", str(base)], check=True, capture_output=True)
        git(base, *GIT, "add", "-A")
        git(base, *GIT, "commit", "-qm", "fixture")
    return base


def program(argv, cwd, console=None, extra=None):
    env = dict(os.environ)
    env.pop("PYTHONIOENCODING", None)
    if console:
        env["PYTHONIOENCODING"] = console
    if extra:
        env.update(extra)
    return subprocess.run([sys.executable, str(SCRIPT)] + [str(a) for a in argv],
                          cwd=str(cwd), capture_output=True, text=True,
                          encoding="utf-8", errors="replace", env=env, timeout=600)


def plain(argv, cwd, console=None):
    env = dict(os.environ)
    env.pop("PYTHONIOENCODING", None)
    if console:
        env["PYTHONIOENCODING"] = console
    return subprocess.run([sys.executable] + [str(a) for a in argv], cwd=str(cwd),
                          capture_output=True, text=True, encoding="utf-8",
                          errors="replace", env=env, timeout=600)


def untimed(text):
    return re.sub(r"(Ran \d+ tests? in )[\d.]+s", r"\1T s", text)


def report(path):
    return json.loads(Path(path).read_text(encoding="utf-8"))


def awaited_report(path, tries=200):
    """A report that is being replaced as it is read is read again, not guessed at."""
    for attempt in range(tries):
        try:
            return json.loads(Path(path).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            if attempt == tries - 1:
                raise
            time.sleep(0.05)


def results(document):
    return {name: row["result"] for name, row in document["tests"].items()}


def load_module():
    spec = importlib.util.spec_from_file_location("run_report_under_test", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class SameAsUnittest(unittest.TestCase):
    def test_the_totals_the_text_and_the_exit_code_are_unittest_own(self):
        base = tree({"tests/test_kinds.py": KINDS})
        ours = program(["run", "--suite", "tests", "--out", "r.json"], base)
        theirs = plain(["-m", "unittest", "discover", "-s", "tests"], base)
        self.assertEqual(ours.returncode, theirs.returncode)
        self.assertEqual(untimed(ours.stderr), untimed(theirs.stderr))
        self.assertEqual(ours.stdout, theirs.stdout)
        self.assertIn("Ran 7 tests in ", ours.stderr)
        document = report(base / "r.json")
        self.assertEqual(document["status"], "complete")
        self.assertEqual(document["exit_code"], theirs.returncode)
        found = {name.rsplit(".", 1)[1]: row["result"]
                 for name, row in document["tests"].items()}
        self.assertEqual(found, KIND_RESULTS)
        for name, row in document["tests"].items():
            self.assertTrue(name.startswith("tests/test_kinds.py::Kinds."), name)
            self.assertIsInstance(row["seconds"], float)

    def test_a_module_that_will_not_load_and_a_failing_setUpModule_keep_their_rows(self):
        base = tree({"tests/test_broken.py": "import unittest\n\ndef oops(:\n    pass\n",
                     "tests/test_fine.py": SAME,
                     "tests/test_mod.py": SAME + "\n\ndef setUpModule():\n"
                                                  "    raise RuntimeError('no')\n"})
        ours = program(["run", "--suite", "tests", "--out", "r.json"], base)
        theirs = plain(["-m", "unittest", "discover", "-s", "tests"], base)
        self.assertEqual(ours.returncode, theirs.returncode)
        self.assertNotEqual(ours.returncode, 0)
        document = report(base / "r.json")
        rows = results(document)
        self.assertEqual(rows["tests/test_broken.py::test_broken"], "error")
        self.assertEqual(rows["tests/test_mod.py::test_mod.setUpModule"], "error")
        self.assertEqual(rows["tests/test_fine.py::Same.test_same"], "pass")
        self.assertEqual(document["exit_code"], theirs.returncode)


class SubTest(unittest.TestCase):
    def test_a_skip_inside_a_subtest_keeps_the_test_s_own_row(self):
        base = tree({"tests/test_x.py": '''import unittest


class A(unittest.TestCase):
    def test_subskip(self):
        with self.subTest(i=1):
            self.skipTest("x")

    def test_subskip_and_fail(self):
        with self.subTest(i=1):
            self.skipTest("x")
        with self.subTest(i=2):
            self.assertEqual(1, 2)

    def test_subtest_error(self):
        with self.subTest(i=1):
            1 / 0

    def test_subtest_fail_then_skip(self):
        with self.subTest(i=1):
            self.assertEqual(1, 2)
        with self.subTest(i=2):
            self.skipTest("x")

    def test_subtest_error_then_fail(self):
        with self.subTest(i=1):
            1 / 0
        with self.subTest(i=2):
            self.assertEqual(1, 2)
'''})
        program(["run", "--suite", "tests", "--out", "r.json"], base)
        rows = results(report(base / "r.json"))
        self.assertEqual(rows, {"tests/test_x.py::A.test_subskip": "skipped",
                                "tests/test_x.py::A.test_subskip_and_fail": "fail",
                                "tests/test_x.py::A.test_subtest_error": "error",
                                "tests/test_x.py::A.test_subtest_fail_then_skip": "fail",
                                "tests/test_x.py::A.test_subtest_error_then_fail": "error"})
        self.assertNotIn("_SubTest", " ".join(rows))


class SafetyNet(unittest.TestCase):
    def test_a_started_test_that_no_answer_named_is_an_error(self):
        module = load_module()
        result = module._Record(unittest.runner._WritelnDecorator(io.StringIO()), True, 1)
        result.paths = module._Paths(str(ROOT), "scripts/tests")
        result.rows = {}

        class Unreported(unittest.TestCase):
            def test_never_reported(self):
                pass

        result.startTest(Unreported("test_never_reported"))
        self.assertEqual(result.rows, {})
        result.finish()
        self.assertEqual(list(result.rows),
                         ["scripts/tests/test_run_report.py::Unreported.test_never_reported"])
        self.assertEqual(result.rows[list(result.rows)[0]]["result"], "error")

    def test_a_suite_outside_the_root_is_refused_by_name(self):
        elsewhere = tree({"test_away.py": SAME})
        base = tree({"tests/test_here.py": SAME})
        outcome = program(["run", "--root", str(base), "--suite", str(elsewhere),
                           "--out", str(base / "outside.json")], base)
        self.assertEqual(outcome.returncode, 2, outcome.stderr)
        self.assertEqual(json.loads(outcome.stdout)["refused"], "test_outside_root")


class Killed(unittest.TestCase):
    def test_the_incomplete_file_is_there_before_discovery_runs(self):
        base = tree({"tests/test_stuck.py": STUCK})
        process = subprocess.Popen(
            [sys.executable, str(SCRIPT), "run", "--suite", "tests", "--out", "r.json"],
            cwd=str(base), stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        try:
            document = awaited_report(base / "r.json")
            self.assertEqual(document["status"], "incomplete")
            self.assertEqual(document["tests"], {})
        finally:
            process.kill()
            process.wait(timeout=60)
        self.assertEqual(awaited_report(base / "r.json")["status"], "incomplete")

    def test_a_run_that_dies_leaves_incomplete_behind(self):
        base = tree({"tests/test_slow.py": SLOW})
        process = subprocess.Popen(
            [sys.executable, str(SCRIPT), "run", "--suite", "tests", "--out", "r.json"],
            cwd=str(base), stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        try:
            deadline = time.monotonic() + 60
            while time.monotonic() < deadline:
                if (base / "r.json").exists():
                    try:
                        if awaited_report(base / "r.json")["tests"]:
                            break
                    except (OSError, ValueError):
                        pass
                time.sleep(0.05)
            document = awaited_report(base / "r.json")
            self.assertEqual(document["status"], "incomplete")
            self.assertIn("tests/test_slow.py::Slow.test_a_quick", document["tests"])
        finally:
            process.kill()
            process.wait(timeout=60)
        self.assertEqual(awaited_report(base / "r.json")["status"], "incomplete")

    def test_a_test_that_leaves_the_process_is_never_complete(self):
        base = tree({"tests/test_exit.py": EXITING})
        program(["run", "--suite", "tests", "--out", "r.json"], base)
        self.assertEqual(report(base / "r.json")["status"], "incomplete")


class Crash(unittest.TestCase):
    def test_sys_exit_in_setUpClass_is_named_and_never_complete(self):
        base = tree({"tests/test_exit.py": SURRENDER})
        ours = program(["run", "--suite", "tests", "--out", "r.json"], base)
        theirs = plain(["-m", "unittest", "discover", "-s", "tests"], base)
        self.assertEqual(ours.returncode, theirs.returncode)
        self.assertEqual(ours.returncode, 3)
        document = report(base / "r.json")
        self.assertEqual(document["status"], "failed")
        self.assertEqual(document["exit_code"], 3)

    def test_a_suite_that_is_not_there_is_a_failed_report_and_exit_one(self):
        base = tree({"tests/test_a.py": SAME})
        ours = program(["run", "--suite", "nope", "--out", "r.json"], base)
        theirs = plain(["-m", "unittest", "discover", "-s", "nope"], base)
        self.assertEqual(ours.returncode, theirs.returncode)
        self.assertEqual(ours.returncode, 1)
        document = report(base / "r.json")
        self.assertEqual(document["status"], "failed")
        self.assertEqual(document["exit_code"], 1)

    def test_a_test_that_stops_the_run_leaves_the_rest_without_a_row(self):
        base = tree({"tests/test_stop.py": STOPPED})
        ours = program(["run", "--suite", "tests", "--out", "r.json"], base)
        self.assertEqual(ours.returncode, 0)          # unittest is happy: the tests ran
        document = report(base / "r.json")
        self.assertEqual(document["status"], "failed")
        self.assertEqual(len(document["tests"]), 1)
        self.assertIn("2 have no row", document["note"])

    def test_the_same_test_object_twice_is_one_row_and_two_planned(self):
        base = tree({"tests/test_double.py": DOUBLE})
        program(["run", "--suite", "tests", "--out", "r.json"], base)
        document = report(base / "r.json")
        self.assertEqual(document["status"], "failed")
        self.assertEqual(len(document["tests"]), 1)
        self.assertIn("1 ids are collected more than once", document["note"])

    def test_a_row_with_no_collected_test_is_failed(self):
        base = tree({"tests/test_ghost.py": GHOST})
        program(["run", "--suite", "tests", "--out", "r.json"], base)
        document = report(base / "r.json")
        self.assertEqual(document["status"], "failed")
        self.assertIn("name no collected test", document["note"])
        self.assertIn("Ghost.test_g", document["note"])

    def test_a_raw_tearDown_row_covers_nothing(self):
        base = tree({"tests/test_late.py": STOP_WITH_TEARDOWN})
        program(["run", "--suite", "tests", "--out", "r.json"], base)
        document = report(base / "r.json")
        self.assertEqual(document["status"], "failed")
        self.assertIn("1 have no row", document["note"])

    def test_a_hook_row_that_names_another_file_still_covers(self):
        base = tree({"tests/helper_mod.py": HELPER, "tests/test_uses.py": USES,
                     "tests/test_made.py": MADE})
        program(["run", "--suite", "tests", "--out", "r.json"], base)
        document = report(base / "r.json")
        self.assertEqual(document["status"], "complete", document.get("note"))
        rows = results(document)
        self.assertEqual(rows, {"tests/helper_mod.py::Shared.setUpClass": "skipped",
                                "tests/test_made.py::make.<locals>.Named.setUpClass":
                                    "error"})

    def test_a_helper_s_setUpModule_skip_covers_the_imported_class(self):
        base = tree({"tests/kit_module.py": KIT_MODULE, "tests/test_uses.py": KIT_USES})
        program(["run", "--suite", "tests", "--out", "r.json"], base)
        document = report(base / "r.json")
        self.assertEqual(document["status"], "complete", document.get("note"))
        self.assertEqual(results(document),
                         {"tests/kit_module.py::kit_module.setUpModule": "skipped"})

    def test_a_twins_plan_is_named_not_shared(self):
        base = tree({"tests/test_twins.py": TWINS})
        program(["run", "--suite", "tests", "--out", "r.json"], base)
        document = report(base / "r.json")
        self.assertEqual(document["status"], "failed")
        self.assertIn("collected more than once", document["note"])

    def test_a_ship_to_a_junction_and_a_short_root_is_the_same_tree(self):
        base = tree({"tests/test_a.py": SAME})
        link = Path(tempfile.mkdtemp(prefix="run-report-link-")) / "tree"
        junction(link, base)
        try:
            outcome = program(["run", "--root", str(link), "--suite", "tests",
                               "--out", str(base / "r.json")], base)
            self.assertEqual(outcome.returncode, 0, outcome.stderr)
            self.assertEqual(results(report(base / "r.json")),
                             {"tests/test_a.py::Same.test_same": "pass"})
        finally:
            os.rmdir(link)

    def test_a_root_in_an_8_3_short_name_is_the_same_tree(self):
        base = tree({"tests/test_a.py": SAME})
        short = short_path(base)
        if not short:
            self.skipTest("this volume has no 8.3 name for %s" % base)
        outcome = program(["run", "--root", short, "--suite", "tests",
                           "--out", str(base / "r.json")], base)
        self.assertEqual(outcome.returncode, 0, outcome.stderr)
        self.assertEqual(results(report(base / "r.json")),
                         {"tests/test_a.py::Same.test_same": "pass"})


    def test_a_last_write_that_fails_is_red_with_its_reason(self):
        base = tree({"tests/test_grab.py": GRABBED})
        ours = program(["run", "--suite", "tests", "--out", "r.json"], base)
        self.assertEqual(ours.returncode, 1)
        self.assertIn("could not be written", ours.stderr)
        self.assertIn("r.json", ours.stderr)

    def test_an_old_report_that_cannot_be_removed_is_red_before_the_run(self):
        base = tree({"tests/test_a.py": SAME, "r.json/.keep": ""})
        ours = program(["run", "--suite", "tests", "--out", "r.json"], base)
        self.assertEqual(ours.returncode, 1)
        self.assertIn("could not be removed", ours.stderr)
        self.assertNotIn("could not be written", ours.stderr)   # it stopped there
        self.assertIn("r.json", ours.stderr)


class Identity(unittest.TestCase):
    def test_an_inherited_test_names_its_concrete_class_and_its_file(self):
        base = tree({"tests/base_mod.py": EDGE["tests/base_mod.py"],
                     "tests/test_inh.py": EDGE["tests/test_inh.py"]})
        program(["run", "--suite", "tests", "--out", "r.json"], base)
        rows = results(report(base / "r.json"))
        self.assertEqual(rows["tests/test_inh.py::Child.test_inherited"], "pass")
        self.assertEqual(rows["tests/test_inh.py::Child.test_own"], "pass")

    def test_an_imported_case_is_a_row_per_file_and_a_double_is_named(self):
        base = tree(dict(EDGE))
        program(["run", "--suite", "tests", "--out", "r.json"], base)
        document = report(base / "r.json")
        self.assertEqual(sorted(document["tests"]), EDGE_IDS)
        self.assertEqual(document["status"], "complete")

    def test_a_tree_without_the_script_runs_from_outside(self):
        base = tree({"tests/test_shadow.py": (
            "import os, sys, unittest\n\n"
            "class Where(unittest.TestCase):\n"
            "    def test_the_tree_runs_and_its_own_scripts_do_not(self):\n"
            "        self.assertEqual(os.getcwd(), os.environ['BVH_ROOT'])\n"
            "        here = os.path.abspath(os.environ['BVH_SCRIPT_DIR'])\n"
            "        self.assertNotIn(here, [os.path.abspath(p) for p in sys.path if p])\n"),
            "tests/helper.py": "VALUE = 7\n",
            "tests/test_uses_helper.py": (
                "import unittest\nfrom helper import VALUE\n\n"
                "class Uses(unittest.TestCase):\n"
                "    def test_the_tree_s_own_module_is_imported(self):\n"
                "        self.assertEqual(VALUE, 7)\n")})
        outside = Path(tempfile.mkdtemp(prefix="run-report-cwd-"))
        env = {"BVH_ROOT": str(base), "BVH_SCRIPT_DIR": str(SCRIPT.parent)}
        outcome = program(["run", "--root", str(base), "--suite", "tests",
                           "--out", str(outside / "r.json")], outside, None, env)
        self.assertEqual(outcome.returncode, 0, outcome.stderr)
        rows = results(report(outside / "r.json"))
        self.assertEqual(sorted(rows), ["tests/test_shadow.py::Where."
                                        "test_the_tree_runs_and_its_own_scripts_do_not",
                                        "tests/test_uses_helper.py::Uses."
                                        "test_the_tree_s_own_module_is_imported"])


class Measured(unittest.TestCase):
    def test_the_report_names_the_commit_the_tree_and_the_dirty_flag(self):
        base = tree({"tests/test_a.py": SAME})
        program(["run", "--suite", "tests", "--out", "r.json"], base)
        document = report(base / "r.json")
        self.assertEqual(document["commit"], git(base, "rev-parse", "HEAD").stdout.strip())
        self.assertEqual(document["tree"],
                         git(base, "rev-parse", "HEAD^{tree}").stdout.strip())
        self.assertIs(document["dirty"], False)
        (base / "tests/test_a.py").write_text(SAME + "\n# changed\n", encoding="utf-8")
        program(["run", "--suite", "tests", "--out", "r2.json"], base)
        self.assertIs(report(base / "r2.json")["dirty"], True)

    def test_the_host_s_run_and_attempt_are_written(self):
        base = tree({"tests/test_a.py": SAME})
        program(["run", "--suite", "tests", "--out", "r.json"], base, None,
                {"GITHUB_RUN_ID": "4242", "GITHUB_RUN_ATTEMPT": "2"})
        document = report(base / "r.json")
        self.assertEqual((document["run_id"], document["attempt"]), ("4242", 2))

    def test_a_touched_file_is_not_dirty_and_an_untracked_test_is(self):
        base = tree({"tests/test_a.py": SAME})
        program(["run", "--suite", "tests", "--out", "r1.json"], base)
        self.assertIs(report(base / "r1.json")["dirty"], False)
        os.utime(base / "tests/test_a.py", None)       # a time stamp, not a change
        program(["run", "--suite", "tests", "--out", "r2.json"], base)
        self.assertIs(report(base / "r2.json")["dirty"], False)
        (base / "tests/__pycache__").mkdir(exist_ok=True)   # what a run itself leaves
        (base / "tests/__pycache__/test_a.cpython-310.pyc").write_bytes(b"x")
        program(["run", "--suite", "tests", "--out", "r3.json"], base)
        self.assertIs(report(base / "r3.json")["dirty"], False)
        (base / "tests/test_new.py").write_text(SAME, encoding="utf-8")
        program(["run", "--suite", "tests", "--out", "r4.json"], base)
        self.assertIs(report(base / "r4.json")["dirty"], True)

    def test_a_tracked_change_outside_the_suite_is_dirty(self):
        base = tree({"tests/test_a.py": SAME, "core/ledger.py": "VALUE = 1\n"})
        program(["run", "--suite", "tests", "--out", "r1.json"], base)
        self.assertIs(report(base / "r1.json")["dirty"], False)
        (base / "core/ledger.py").write_text("VALUE = 2\n", encoding="utf-8")
        program(["run", "--suite", "tests", "--out", "r2.json"], base)
        self.assertIs(report(base / "r2.json")["dirty"], True)

    def test_a_staged_change_is_dirty(self):
        base = tree({"tests/test_a.py": SAME, "core/ledger.py": "VALUE = 1\n"})
        (base / "core/ledger.py").write_text("VALUE = 3\n", encoding="utf-8")
        git(base, *GIT, "add", "core/ledger.py")
        program(["run", "--suite", "tests", "--out", "r1.json"], base)
        self.assertIs(report(base / "r1.json")["dirty"], True)

    def test_a_git_that_cannot_read_the_index_is_refused_by_name(self):
        base = tree({"tests/test_a.py": SAME})
        (base / ".git/index").write_bytes(b"not an index")
        outcome = program(["run", "--suite", "tests", "--out", "r.json"], base)
        self.assertEqual(outcome.returncode, 2, outcome.stderr)
        self.assertEqual(json.loads(outcome.stdout)["refused"], "git_failed")

    def test_a_tree_that_is_no_repository_is_refused(self):
        base = tree({"tests/test_a.py": SAME}, repo=False)
        outcome = program(["run", "--suite", "tests", "--out", "r.json"], base)
        self.assertEqual(outcome.returncode, 2, outcome.stderr)
        self.assertEqual(json.loads(outcome.stdout)["refused"], "not_a_repository")


class Console(unittest.TestCase):
    def test_non_ascii_survives_a_console_without_utf8(self):
        base = tree({"tests/test_uni.py": NON_ASCII})
        ours = program(["run", "--suite", "tests", "--out", "r.json"], base, "cp1252")
        theirs = plain(["-m", "unittest", "discover", "-s", "tests"], base, "cp1252")
        self.assertEqual(ours.returncode, theirs.returncode)
        self.assertNotEqual(ours.returncode, 0)
        rows = results(report(base / "r.json"))
        self.assertEqual(rows, {"tests/test_uni.py::\u00dcn\u00efcode.test_ok": "pass",
                                "tests/test_uni.py::\u00dcn\u00efcode.test_r\u00e9sum\u00e9":
                                    "fail"})

    def test_a_lone_surrogate_in_a_name_is_escaped(self):
        base = tree({"tests/test_odd.py": SAME + "\nsetattr(Same, 'test_\\udc80', "
                                                  "lambda self: None)\n"})
        outcome = program(["run", "--suite", "tests", "--out", "r.json"], base)
        self.assertEqual(outcome.returncode, 0, outcome.stderr)
        rows = results(report(base / "r.json"))
        self.assertEqual(sorted(rows), ["tests/test_odd.py::Same.test_same",
                                        "tests/test_odd.py::Same.test_\udc80"])


class StartedAt(unittest.TestCase):
    """The one time a report names: when its suite run began, and the earliest of them."""

    def test_a_suite_report_names_its_start_and_join_keeps_the_earliest(self):
        base = tree({"a/tests/test_same.py": SAME, "b/tests/test_same.py": SAME,
                     "m.json": json.dumps({"schema": "bvh.ab.manifest/1",
                                           "suites": ["a/tests", "b/tests"],
                                           "outputs": ["r.json"]})})
        reports = Path(tempfile.mkdtemp(prefix="run-report-out-"))
        seen = {}
        for suite in ("a/tests", "b/tests"):
            out = reports / (suite.replace("/", "__") + ".json")
            outcome = program(["run", "--suite", suite, "--out", str(out)], base,
                              None, {"GITHUB_RUN_ID": "7", "GITHUB_RUN_ATTEMPT": "1"})
            self.assertEqual(outcome.returncode, 0, outcome.stderr)
            seen[suite] = report(out)["started_at"]
            self.assertRegex(seen[suite], r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ$")
        arm = reports / "arm.json"
        outcome = program(["join", "--manifest", "m.json", "--suites", str(reports),
                           "--outputs", ".", "--run-id", "7", "--attempt", "1",
                           "--sha", "HEAD", "--out", str(arm)], base)
        self.assertEqual(outcome.returncode, 0, outcome.stdout + outcome.stderr)
        self.assertEqual(report(arm)["started_at"], min(seen.values()))

    def test_a_suite_report_without_a_start_leaves_the_arm_without_one(self):
        base = tree({"tests/test_a.py": SAME,
                     "m.json": json.dumps({"schema": "bvh.ab.manifest/1",
                                           "suites": ["tests"], "outputs": ["r.json"]})})
        reports = Path(tempfile.mkdtemp(prefix="run-report-old-"))
        out = reports / "tests.json"
        outcome = program(["run", "--suite", "tests", "--out", str(out)], base,
                          None, {"GITHUB_RUN_ID": "7", "GITHUB_RUN_ATTEMPT": "1"})
        self.assertEqual(outcome.returncode, 0, outcome.stderr)
        old = report(out)                       # a report of an older tool
        old.pop("started_at")
        out.write_text(json.dumps(old), encoding="utf-8")
        arm = reports / "arm.json"
        outcome = program(["join", "--manifest", "m.json", "--suites", str(reports),
                           "--outputs", ".", "--run-id", "7", "--attempt", "1",
                           "--sha", "HEAD", "--out", str(arm)], base)
        self.assertEqual(outcome.returncode, 0, outcome.stdout + outcome.stderr)
        self.assertNotIn("started_at", report(arm))


class EqualClassNames(unittest.TestCase):
    def test_two_suites_with_one_class_name_keep_their_own_ids(self):
        base = tree({"a/tests/test_same.py": SAME, "b/tests/test_same.py": SAME,
                     "m.json": json.dumps({"schema": "bvh.ab.manifest/1",
                                           "suites": ["a/tests", "b/tests"],
                                           "outputs": ["r.json"]})})
        (base / "reports").mkdir()
        (base / "out").mkdir()
        for suite in ("a/tests", "b/tests"):
            outcome = program(["run", "--suite", suite, "--out",
                               "reports/%s.json" % suite.replace("/", "__")], base,
                              None, {"GITHUB_RUN_ID": "7", "GITHUB_RUN_ATTEMPT": "1"})
            self.assertEqual(outcome.returncode, 0, outcome.stderr)
        outcome = program(["join", "--manifest", "m.json", "--suites", "reports",
                           "--outputs", "out", "--run-id", "7", "--attempt", "1",
                           "--sha", "HEAD", "--out", "rep.json"], base)
        self.assertEqual(outcome.returncode, 0, outcome.stdout + outcome.stderr)
        document = report(base / "rep.json")
        self.assertEqual(document["status"], "complete")
        self.assertEqual(sorted(document["tests"]),
                         ["a/tests/test_same.py::Same.test_same",
                          "b/tests/test_same.py::Same.test_same"])


class Join(unittest.TestCase):
    """One repository, one finished report, and every way a join is refused."""

    case = None

    @classmethod
    def setUpClass(cls):
        cls.case = tree({"tests/test_a.py": SAME,
                         "out/.keep": "",
                         "docs/ab/m.json": json.dumps(
                             {"schema": "bvh.ab.manifest/1", "suites": ["tests"],
                              "outputs": ["r.json"]}),
                         "docs/ab/gone.json": json.dumps(
                             {"schema": "bvh.ab.manifest/1",
                              "suites": ["tests", "gone/tests"], "outputs": ["r.json"]}),
                         "docs/ab/unfinished.json": json.dumps(
                             {"schema": "bvh.ab.manifest/1",
                              "suites": ["tests", "extra/tests"], "outputs": ["r.json"]}),
                         "docs/ab/bad.json": "{}",
                         "docs/ab/two.json": json.dumps(
                             {"schema": "bvh.ab.manifest/1",
                              "suites": ["tests", "extra/tests"],
                              "outputs": ["r.json"]}),
                         "docs/ab/case.json": json.dumps(
                             {"schema": "bvh.ab.manifest/1", "suites": ["Tests"],
                              "outputs": ["r.json"]}),
                         "extra/tests/test_e.py": SAME})
        cls.reports = cls.case / "reports"
        cls.reports.mkdir()
        cls.good = cls.reports / "tests.json"
        outcome = program(["run", "--suite", "tests", "--out", str(cls.good)],
                          cls.case, None,
                          {"GITHUB_RUN_ID": "9", "GITHUB_RUN_ATTEMPT": "1"})
        assert outcome.returncode == 0, outcome.stderr
        cls.sha = git(cls.case, "rev-parse", "HEAD").stdout.strip()
        cls.tree_sha = git(cls.case, "rev-parse", "HEAD^{tree}").stdout.strip()
        cls.module = load_module()

    def answer(self, *argv):
        out = io.StringIO()
        previous = os.getcwd()
        os.chdir(self.case)
        try:
            with contextlib.redirect_stdout(out):
                code = self.module.main(["join", "--manifest", "docs/ab/m.json",
                                         "--suites", "reports", "--outputs", "out",
                                         "--run-id", "9", "--attempt", "1",
                                         "--sha", "HEAD", "--root", str(self.case)]
                                        + list(argv))
        finally:
            os.chdir(previous)
        return code, json.loads(out.getvalue())

    def variant(self, **changes):
        folder = Path(tempfile.mkdtemp(prefix="run-report-join-"))
        data = json.loads(self.good.read_text(encoding="utf-8"))
        data.update(changes)
        (folder / "tests.json").write_text(json.dumps(data), encoding="utf-8")
        return folder

    def refusal(self, code, *argv, reports="reports"):
        status, document = self.answer("--suites", reports, *argv)
        self.assertEqual(status, 2, document)
        self.assertEqual(document["refused"], code)
        self.assertEqual(document["code"], code)

    def test_a_root_through_a_junction_and_a_short_name_is_the_same_tree(self):
        link = Path(tempfile.mkdtemp(prefix="run-report-join-link-")) / "tree"
        junction(link, self.case)
        try:
            for root in (str(link), short_path(self.case)):
                if not root:
                    continue
                outcome = program(["join", "--root", root, "--manifest",
                                   "docs/ab/m.json", "--suites", "reports",
                                   "--outputs", "out", "--run-id", "9",
                                   "--attempt", "1", "--sha", "HEAD",
                                   "--out", "via.json"], self.case)
                self.assertEqual(outcome.returncode, 0, outcome.stdout + outcome.stderr)
                self.assertEqual(report(self.case / "via.json")["tree_sha"], self.tree_sha)
        finally:
            os.rmdir(link)

    def test_the_report_has_the_page_s_fields_and_computed_hashes(self):
        status, _ = self.answer("--out", "rep.json")
        self.assertEqual(status, 0)
        document = report(self.case / "rep.json")
        self.assertEqual(list(document), ["run_id", "attempt", "sha", "tree_sha",
                                          "manifest_sha256", "status", "tests",
                                          "absent", "outputs", "started_at"])
        self.assertRegex(document["started_at"],
                         r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ$")
        self.assertEqual(document["tests"], {"tests/test_a.py::Same.test_same": "pass"})
        self.assertEqual(document["tree_sha"], self.tree_sha)
        self.assertEqual(document["sha"], self.sha)
        self.assertTrue(os.path.isabs(document["outputs"]), document["outputs"])
        working = self.case / "docs/ab/m.json"
        original = working.read_bytes()
        before = hashlib.sha256(original).hexdigest()
        working.write_text("{}", encoding="utf-8")      # the working file is not read
        try:
            status, _ = self.answer("--out", "rep2.json")
            self.assertEqual(status, 0)
            again = report(self.case / "rep2.json")
        finally:
            working.write_bytes(original)               # the fixture stays clean
        self.assertEqual(again["manifest_sha256"], document["manifest_sha256"])
        self.assertEqual(again["manifest_sha256"], before)
        self.assertEqual(again["tests"], document["tests"])

    def test_a_suite_that_is_not_in_the_tree_is_absent_not_unfinished(self):
        status, answer = self.answer("--manifest", "docs/ab/gone.json", "--out", "g.json")
        self.assertEqual(status, 0, answer)
        document = report(self.case / "g.json")
        self.assertEqual(document["status"], "complete")
        self.assertEqual(document["absent"], ["gone/tests"])

    def test_a_suite_in_the_tree_without_a_finished_report_is_incomplete(self):
        status, answer = self.answer("--manifest", "docs/ab/unfinished.json",
                                     "--out", "u.json")
        self.assertEqual(status, 1)
        self.assertEqual(answer["status"], "incomplete")
        self.assertEqual(report(self.case / "u.json")["status"], "incomplete")

    def test_a_failed_suite_report_is_not_finished(self):
        status, _ = self.answer("--suites", str(self.variant(status="failed")),
                                "--out", "f.json")
        self.assertEqual(status, 1)
        self.assertEqual(report(self.case / "f.json")["status"], "incomplete")

    def test_an_absent_manifest_is_refused(self):
        self.refusal("manifest_missing", "--manifest", "docs/ab/nope.json",
                     "--out", "r.json")

    def test_a_manifest_that_is_not_one_is_refused(self):
        self.refusal("manifest_invalid", "--manifest", "docs/ab/bad.json",
                     "--out", "r.json")

    def test_a_report_that_is_not_one_is_refused(self):
        folder = self.variant(tests={"tests/test_a.py::Same.test_same": "maybe"})
        self.refusal("report_invalid", "--suites", str(folder), "--out", "r.json")

    def test_a_report_of_another_suite_is_refused(self):
        folder = self.variant(suite="other/tests")
        self.refusal("report_suite_differs", "--suites", str(folder), "--out", "r.json")

    def test_a_report_of_another_tree_is_refused(self):
        folder = self.variant(tree="0" * 40)
        self.refusal("run_elsewhere", "--suites", str(folder), "--out", "r.json")

    def test_a_dirty_run_is_refused(self):
        folder = self.variant(dirty=True)
        self.refusal("run_dirty", "--suites", str(folder), "--out", "r.json")

    def test_another_run_id_is_refused(self):
        folder = self.variant(run_id="8")
        self.refusal("run_id_differs", "--suites", str(folder), "--out", "r.json")

    def test_another_attempt_is_refused(self):
        folder = self.variant(attempt=2)
        self.refusal("attempt_differs", "--suites", str(folder), "--out", "r.json")

    def test_an_outputs_folder_that_is_not_there_is_refused(self):
        self.refusal("outputs_missing", "--outputs", "nowhere", "--out", "r.json")

    def test_a_commit_that_this_tree_does_not_have_is_refused(self):
        self.refusal("sha_invalid", "--sha", "0" * 40, "--out", "r.json")

    def test_an_attempt_that_is_not_a_count_is_refused(self):
        self.refusal("argument_invalid", "--attempt", "0", "--out", "r.json")

    def test_a_root_that_is_no_repository_is_refused(self):
        folder = Path(tempfile.mkdtemp(prefix="run-report-norepo-"))
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = self.module.main(["join", "--root", str(folder), "--manifest",
                                     "docs/ab/m.json", "--suites", "reports",
                                     "--outputs", "out", "--run-id", "9",
                                     "--attempt", "1", "--sha", "HEAD",
                                     "--out", "r.json"])
        self.assertEqual(code, 2)
        self.assertEqual(json.loads(out.getvalue())["refused"], "not_a_repository")

    def test_a_root_that_is_not_the_top_of_its_tree_is_refused(self):
        self.refusal("root_not_top", "--root", str(self.case / "tests"), "--out", "r.json")

    def test_a_manifest_outside_the_root_is_refused(self):
        outside = Path(tempfile.mkdtemp(prefix="run-report-manifest-")) / "m.json"
        outside.write_text((self.case / "docs/ab/m.json").read_text(encoding="utf-8"),
                           encoding="utf-8")
        self.refusal("manifest_outside_root", "--manifest", str(outside),
                     "--out", "r.json")

    def test_a_suite_named_in_another_case_is_refused(self):
        self.refusal("suite_case_differs", "--manifest", "docs/ab/case.json",
                     "--out", "r.json")

    def test_a_report_with_an_id_outside_its_suite_is_refused(self):
        folder = self.variant(tests={"other/tests/test_x.py::Same.test_same": "pass"})
        self.refusal("report_id_outside_suite", "--suites", str(folder),
                     "--out", "r.json")

    def test_an_empty_complete_report_of_a_suite_with_tests_is_refused(self):
        folder = self.variant(tests={})
        self.refusal("report_empty_suite", "--suites", str(folder), "--out", "r.json")

    def test_a_dirty_that_is_not_a_flag_is_refused(self):
        folder = self.variant(dirty="no")
        self.refusal("report_invalid", "--suites", str(folder), "--out", "r.json")

    def test_two_runs_in_one_folder_are_refused(self):
        (self.case / "mixed").mkdir(exist_ok=True)
        (self.case / "mixed/tests.json").write_bytes(self.good.read_bytes())
        outcome = program(["run", "--suite", "extra/tests",
                           "--out", str(self.case / "mixed/extra__tests.json")],
                          self.case, None,
                          {"GITHUB_RUN_ID": "8", "GITHUB_RUN_ATTEMPT": "1"})
        self.assertEqual(outcome.returncode, 0, outcome.stderr)
        self.refusal("run_mixed", "--suites", "mixed", "--manifest", "docs/ab/two.json",
                     "--out", "r.json")

    def test_the_manifest_at_commit_decides_the_hash(self):
        base = tree({"tests/test_a.py": SAME, "out/.keep": "",
                     "docs/ab/m.json": json.dumps(
                         {"schema": "bvh.ab.manifest/1", "suites": ["tests"],
                          "outputs": ["r.json"]})})
        first = git(base, "rev-parse", "HEAD").stdout.strip()
        first_blob = subprocess.run(["git", "-C", str(base), "cat-file", "blob",
                                     "HEAD:docs/ab/m.json"],
                                    capture_output=True, timeout=120).stdout
        (base / "docs/ab/m.json").write_text(json.dumps(
            {"schema": "bvh.ab.manifest/1", "suites": ["tests"],
             "outputs": ["r.json"], "note": "second"}), encoding="utf-8")
        git(base, *GIT, "commit", "-qam", "second")
        outcome = program(["run", "--suite", "tests", "--out", "reports/tests.json"],
                          base, None, {"GITHUB_RUN_ID": "9", "GITHUB_RUN_ATTEMPT": "1"})
        self.assertEqual(outcome.returncode, 0, outcome.stderr)
        for extra, expect in ((["--manifest-at", first], first_blob),
                              ([], None)):
            out = "at.json" if expect else "head.json"
            done = program(["join", "--manifest", "docs/ab/m.json", "--suites", "reports",
                            "--outputs", "out", "--run-id", "9", "--attempt", "1",
                            "--sha", "HEAD", "--out", out] + extra, base)
            self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
            digest = report(base / out)["manifest_sha256"]
            if expect is None:
                self.assertNotEqual(digest, hashlib.sha256(first_blob).hexdigest())
            else:
                self.assertEqual(digest, hashlib.sha256(expect).hexdigest())


class Shortfall(unittest.TestCase):
    """The five shapes a plan can take, as the reviewer's dup.py puts them."""

    def test_the_five_shapes(self):
        module = load_module()

        class Named(unittest.TestCase):
            def test_x(self):
                pass

            def test_y(self):
                pass

        Twin = type("Named", (unittest.TestCase,), {"test_x": lambda s: None,
                                                    "test_y": lambda s: None})
        here = sys.modules[__name__]
        ids = ["%s.Named.test_x" % __name__, "%s.Named.test_y" % __name__]

        class Rows:
            shouldStop = False

            def __init__(self, rows, hooks=()):
                self._rows, self.hooks = rows, list(hooks)

            def case_rows(self):
                return self._rows

        def plan(*classes):
            return [(key, klass, here) for klass in classes for key in ids]

        twice = module._shortfall(Rows(ids), plan(Named, Twin))
        self.assertIn("2 ids are collected more than once", twice)
        self.assertIn("test_x", twice)
        self.assertIn("collected more than once", module._shortfall(Rows(ids), plan(Named, Named)))
        self.assertIn("collected more than once", module._shortfall(Rows(ids + ids),
                                                                    plan(Named, Twin)))
        self.assertIsNone(module._shortfall(Rows(ids), plan(Named)))
        lost = module._shortfall(Rows(ids[:1]), plan(Named))
        self.assertIn("2 tests collected, 1 have no row", lost)
        self.assertIn("%s.Named.test_y" % __name__, lost)


class RealTree(unittest.TestCase):
    def test_the_ids_are_the_tests_the_loader_counts(self):
        sys.path.insert(0, str(ROOT / "scripts"))
        import count_tests as counter
        suite = "harnesses/kimi-code/wirewatch/tests"
        expected = counter.Reader(ROOT).suite(suite)
        out = Path(tempfile.mkdtemp(prefix="run-report-real-")) / "r.json"
        outcome = program(["run", "--root", str(ROOT), "--suite", suite,
                           "--out", str(out)], ROOT)
        document = report(out)
        ids = sorted(name for name in document["tests"]
                     if Path(name.split("::", 1)[0]).name.startswith("test"))
        if len(ids) != expected:
            self.fail("%s: the loader counts %d tests, the run reported %d; "
                      "the run's ids are %s" % (suite, expected, len(ids), ids))
        self.assertEqual(document["status"], "complete")
        self.assertFalse(outcome.returncode, outcome.stderr)


class Ci(unittest.TestCase):
    def test_the_suite_step_writes_a_report_and_the_job_keeps_it(self):
        text = (ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")
        self.assertIn("python scripts/run_report.py run --suite $s --out $report", text)
        self.assertNotIn("python -m unittest discover", text)
        self.assertIn("test-reports-${{ github.run_id }}-${{ github.run_attempt }}", text)
        ignore = (ROOT / ".gitignore").read_text(encoding="utf-8")
        self.assertIn("test-reports/", ignore)
        lines = [line.rstrip() for line in text.splitlines()]
        upload = [index for index, line in enumerate(lines)
                  if "actions/upload-artifact@" in line
                  and "test-reports-" in "".join(lines[index:index + 3])]
        self.assertEqual(len(upload), 1, upload)
        step = lines[:upload[0] + 1]
        start = max(index for index, line in enumerate(step) if line.lstrip().startswith("- "))
        block = lines[start:upload[0] + 1]
        self.assertRegex(block[-1], r"^        uses: actions/upload-artifact@[0-9a-f]{40} # v4\.")
        self.assertIn("        if: always()", block)
        # The suites job alone: another job may follow it (the smoke job does),
        # and its steps are its own. The upload is the last step of THIS job.
        rest, job_done = [], False
        for line in lines[upload[0] + 1:]:
            if not job_done and re.match(r"^  [A-Za-z0-9_-]+:\s*$", line):
                job_done = True
                continue
            if job_done:
                break
            rest.append(line)
        self.assertFalse([line for line in rest if line.lstrip().startswith("- ")],
                         "the upload is the last step of the suites job")
        sys.path.insert(0, str(ROOT / "core"))
        import rule_register
        _values, problems = rule_register.evaluate_ci(rule_register.parse_ci(text))
        self.assertEqual(problems, [])


if __name__ == "__main__":
    unittest.main()
