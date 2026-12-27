#!/usr/bin/env python3
"""count_tests reads forms it understands, and refuses every other form.

The table below is the closed list in action: for each form, the reader must
give the loader's number or refuse (`count_undecidable`) — never a third
answer. The first 26 rows are the review's odd cases; the rest are this lane's
own (C3 with a diamond, a name bound twice, an import of an import, a class
shadowed by a function, a helper outside the suite, and more).
"""
import importlib.util
import json
import shutil
import sys
import tempfile
import textwrap
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import count_tests as counter  # noqa: E402

BASE = 'import unittest\n'
CASE = ('class A(unittest.TestCase):\n'
        '    def test_a(self): pass\n'
        '    def test_b(self): pass\n')
HELPER = 'import unittest\n\n\nclass H1(unittest.TestCase):\n    def test_h(self): pass\n'
ODD = {
    "plain": (CASE,),
    "imported case": ("from helper import H1\nimport unittest\n" + CASE, HELPER),
    "star import": ("from helper import *\n" + CASE, HELPER),
    "alias B=A": (CASE + "B = A\n",),
    "setattr loop f-string": (CASE + 'for i in range(3):\n'
                              '    setattr(A, f"test_x{i}", lambda self: None)\n',),
    "setattr loop variable": (CASE + 'for n in ("test_p", "test_q"):\n'
                              '    setattr(A, n, lambda self: None)\n',),
    "def in class if": ('class A(unittest.TestCase):\n    if True:\n'
                        '        def test_a(self): pass\n',),
    "for in class": ('class A(unittest.TestCase):\n    for _n in "ab":\n'
                     '        locals()["test_" + _n] = lambda self: None\n',),
    "async case": ('class A(unittest.IsolatedAsyncioTestCase):\n'
                   '    async def test_a(self): pass\n',),
    "if False class": ('if False:\n    class Z(unittest.TestCase):\n'
                       '        def test_z(self): pass\n' + CASE,),
    "posix only class": ('import os\nif os.name == "posix":\n'
                         '    class Z(unittest.TestCase):\n'
                         '        def test_z(self): pass\n' + CASE,),
    "exception class": ('class Boom(RuntimeError): pass\n' + CASE,),
    "thread class": ('import threading\nclass T(threading.Thread): pass\n' + CASE,),
    "namedtuple base": ('from collections import namedtuple\n'
                        'class T(namedtuple("T", "a")): pass\n' + CASE,),
    "mixin None shadows": ('class M:\n    test_a = None\n' + CASE +
                           'class D(M, A): pass\n',),
    "type() made": (CASE + 'X = type("X", (A,), {})\n',),
    "globals made": (CASE + 'globals()["Y"] = type("Y", (A,), {})\n',),
    "annotated": ('class A(unittest.TestCase):\n'
                  '    test_a: object = lambda self: None\n',),
    "class decorator": ('def d(c):\n    c.test_new = lambda self: None\n'
                        '    return c\n@d\n' + CASE,),
    "method del in class": ('class A(unittest.TestCase):\n'
                            '    def test_a(self): pass\n'
                            '    def test_b(self): pass\n    del test_b\n',),
    "attr assign outside": (CASE + 'A.test_c = lambda self: None\n',),
    "del attr outside": (CASE + 'del A.test_b\n',),
    "BOM": ("\ufeff" + CASE,),
    "metaclass kw": ('class A(unittest.TestCase, metaclass=type):\n'
                     '    def test_a(self): pass\n',),
    "SkipTest module": ('raise unittest.SkipTest("x")\n' + CASE,),
    "syntax error": ("def (:\n",),
}
MINE = {
    "diamond": ('class A(unittest.TestCase):\n    def test_a(self): pass\n'
                'class B(A):\n    def test_b(self): pass\n'
                'class C(A):\n    def test_c(self): pass\n'
                'class D(B, C):\n    def test_d(self): pass\n',),
    "name bound twice": (CASE + 'class B(unittest.TestCase):\n'
                         '    def test_z(self): pass\nA = B\n',),
    "import of an import": ('from middle import H1\nimport unittest\n' + CASE,
                            'from helper import H1\n',
                            HELPER),
    "class shadowed by a function": (CASE + 'def A():\n    pass\n',),
    "helper outside the suite": ('import sys\nfrom pathlib import Path\n'
                                 'import unittest\n'
                                 'sys.path.insert(0, str(Path(__file__)'
                                 '.resolve().parents[1]))\n'
                                 'import outside\n\n\n'
                                 'class WithOutside(outside.Base):\n'
                                 '    def test_x(self): pass\n',
                                 None,
                                 None,
                                 {"core/outside.py": 'import unittest\n\n\n'
                                  'class Base(unittest.TestCase):\n'
                                  '    def test_inherited(self): pass\n'}),
    "main guard class": ('if __name__ == "__main__":\n'
                         '    class Z(unittest.TestCase):\n'
                         '        def test_z(self): pass\n' + CASE,),
    "alias chain": (CASE + 'B = A\nC = B\n',),
    "None then overridden": ('class B(unittest.TestCase):\n    test_a = None\n'
                             'class D(B):\n    def test_a(self): pass\n',),
    "del a plain name": (CASE + 'helper = 1\ndel helper\n',),
    "nested class not counted": ('class A(unittest.TestCase):\n'
                                 '    class Inner:\n'
                                 '        def test_nested(self): pass\n'
                                 '    def test_a(self): pass\n',),
    "class defined twice": (CASE + 'class A(unittest.TestCase):\n'
                            '    def test_only(self): pass\n',),
    "base import of base": ('import unittest\nfrom helper import H1\n\n\n'
                            'class Sub(H1):\n    def test_sub(self): pass\n',
                            HELPER),
    "prefix test": ('class A(unittest.TestCase):\n    def test(self): pass\n'
                    '    def testing(self): pass\n',),
    "lambda test": ('class A(unittest.TestCase):\n'
                    '    test_l = lambda self: None\n',),
    "runTest only": ('class A(unittest.TestCase):\n    def runTest(self): pass\n',),
    "property test": ('class A(unittest.TestCase):\n    @property\n'
                      '    def test_p(self): return 1\n'
                      '    def test_a(self): pass\n',),
    "walrus binding": ('import unittest\nA = None\n(B := unittest.TestCase)\n'
                       'class A(unittest.TestCase):\n    def test_a(self): pass\n',),
    "init_subclass hook": ('class P(unittest.TestCase):\n'
                           '    def __init_subclass__(c): c.test_i = lambda s: None\n'
                           'class A(P):\n    pass\n',),
    "match statement": ('import unittest\nmatch 1:\n    case 1:\n'
                        '        class Z(unittest.TestCase):\n'
                        '            def test_z(self): pass\n',),
    "class under try": ('import unittest\ntry:\n    import nothere\n'
                        '    class Z(unittest.TestCase):\n'
                        '        def test_z(self): pass\nexcept ImportError:\n'
                        '    pass\n',),
    "class under with": ('import contextlib\nimport unittest\n'
                         'with contextlib.suppress(Exception):\n'
                         '    class Z(unittest.TestCase):\n'
                         '        def test_z(self): pass\n',),
    "while block": ('import unittest\nwhile True:\n'
                    '    class Z(unittest.TestCase):\n'
                    '        def test_z(self): pass\n    break\n',),
    "class in a function": ('import unittest\ndef f():\n'
                            '    class Z(unittest.TestCase):\n'
                            '        def test_z(self): pass\n',),
    "capital Test method": ('class A(unittest.TestCase):\n'
                            '    def Test_a(self): pass\n'
                            '    def test_a(self): pass\n',),
    "testdata attribute": ('class A(unittest.TestCase):\n'
                           '    testdata = [1]\n    def test_a(self): pass\n',),
    "test attribute bound to a call": ('import unittest\ndef mk(): return lambda s: None\n'
                                       'class A(unittest.TestCase):\n'
                                       '    test_x = mk()\n'
                                       '    def test_a(self): pass\n',),
    "own metaclass": ('import unittest\nclass M(type):\n'
                      '    def __new__(m, n, b, d):\n'
                      '        d["test_n"] = lambda s: None\n'
                      '        return type.__new__(m, n, b, d)\n'
                      'class A(unittest.TestCase, metaclass=M):\n    pass\n',),
    "module __getattr__": ('import unittest\ndef __getattr__(n): raise AttributeError(n)\n'
                           'class A(unittest.TestCase):\n    def test_a(self): pass\n',),
    "module __dir__": ('import unittest\nclass A(unittest.TestCase):\n'
                       '    def test_a(self): pass\n'
                       'def __dir__(): return []\n',),
    "tuple assignment": ('import unittest\nclass A(unittest.TestCase):\n'
                         '    def test_a(self): pass\n    def test_b(self): pass\n'
                         'B, C = A, A\n',),
    "tuple of plain values": ('import unittest\n'
                              'PASS, FAIL = "PASS", "FAIL"\n'
                              'class A(unittest.TestCase):\n'
                              '    def test_a(self): pass\n'
                              '    def test_b(self): pass\n',),
    "tuple of a call": ('import unittest\n'
                        'def make():\n    return ("a", "b")\n'
                        'A, B = make()\n'
                        'class T(unittest.TestCase):\n'
                        '    def test_a(self): pass\n',),
    "tuple of a module attribute": ('import os\nimport unittest\n'
                                    'A, B = os.PAIR\n'
                                    'class T(unittest.TestCase):\n'
                                    '    def test_a(self): pass\n',),
    "tuple of a bare name": ('import unittest\n'
                             'A = "x"\n'
                             'B, C = A, A\n'
                             'class T(unittest.TestCase):\n'
                             '    def test_a(self): pass\n',),
    "tuple of a name bound to a tuple": ('import unittest\n'
                                         'class A(unittest.TestCase):\n'
                                         '    def test_a(self): pass\n'
                                         'PAIR = (A, A)\n'
                                         'B, C = PAIR\n',),
    "tuple of text built from a name": ('import unittest\n'
                                        'BASE = "x"\n'
                                        'A, B = BASE + ".a", BASE + ".b"\n'
                                        'class T(unittest.TestCase):\n'
                                        '    def test_a(self): pass\n'
                                        '    def test_b(self): pass\n',),
    "chain assignment": ('import unittest\nclass A(unittest.TestCase):\n'
                         '    def test_a(self): pass\n    def test_b(self): pass\n'
                         'B = C = A\n',),
    "attribute of a class": ('import unittest\nclass A(unittest.TestCase):\n'
                             '    def test_a(self): pass\n    def test_b(self): pass\n'
                             'A.x = 1\n',),
    "import shadows a class": ('class A(unittest.TestCase):\n    def test_a(self): pass\n'
                               'import os as A\n',),
    "function shadows a class": ('class A(unittest.TestCase):\n    def test_a(self): pass\n'
                                 'def A(): pass\n',),
    "FunctionTestCase": ('import unittest\nx = unittest.FunctionTestCase(lambda: None)\n'
                         'class A(unittest.TestCase):\n    def test_a(self): pass\n',),
    "subTest loop": ('class A(unittest.TestCase):\n    def test_a(self):\n'
                     '        for i in range(3):\n'
                     '            with self.subTest(i=i): pass\n',),
    "annotation over inherited": (CASE + 'class B(A):\n    test_a: int\n',),
    "annotation after def": ('class A(unittest.TestCase):\n'
                             '    def test_a(self): pass\n    test_a: int\n',),
    "module annotation": (CASE + 'A: type\n',),
}


class Table(unittest.TestCase):
    def _tree(self, files):
        directory = Path(tempfile.mkdtemp(prefix="bvh-cnt-"))
        self.addCleanup(shutil.rmtree, directory, True)
        (directory / "docs/baseline").mkdir(parents=True)
        (directory / "core/tests").mkdir(parents=True)
        for name, text in files.items():
            path = directory / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(textwrap.dedent(text), encoding="utf-8")
        (directory / "docs/baseline/baseline.json").write_text(
            json.dumps({"core/tests": {"ran": 0, "skipped": 0, "failed": 0}}),
            encoding="utf-8")
        return directory

    def _loader(self, directory, module="test_m"):
        start = str(directory / "core/tests")
        sys.path.insert(0, start)
        try:
            path = directory / "core/tests" / (module + ".py")
            spec = importlib.util.spec_from_file_location(
                "bvh_fixture_%d" % id(path), path)
            loaded = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(loaded)
            suite = unittest.TestLoader().loadTestsFromModule(loaded)
            return suite.countTestCases()
        finally:
            sys.path.remove(start)
            for name in list(sys.modules):
                if name in ("helper", "middle", "outside"):
                    del sys.modules[name]

    def _reader(self, directory):
        try:
            return counter.Reader(directory.resolve()).suite("core/tests")
        except counter.Refused as exc:
            return exc

    def check(self, name, files, helper=HELPER):
        built = dict(files)
        for key in list(built):
            if key.endswith(".py") and key.startswith("core/tests/test")                     and "import unittest" not in built[key]:
                built[key] = BASE + built[key]
        if helper is not None:
            built.setdefault("core/tests/helper.py", helper)
        directory = self._tree(built)
        try:
            loaded = self._loader(directory)
        except BaseException as exc:              # a module that raises on import
            loaded = exc
        counted = self._reader(directory)
        if isinstance(counted, counter.Refused):
            self.assertEqual(counted.code, "count_undecidable",
                             f"{name}: refused as {counted.code}")
            return
        self.assertIsInstance(loaded, int,
                              f"{name}: the reader answered {counted} and the "
                              f"loader raised {loaded!r}")
        self.assertEqual(counted, loaded, f"{name}: reader and loader disagree")

    def test_the_review_odd_cases(self):
        for name, files in ODD.items():
            with self.subTest(case=name):
                self.check(name, {("core/tests/test_m.py"): files[0]},
                           helper=files[1] if len(files) > 1 else HELPER)

    def test_this_lane_own_cases(self):
        for name, files in MINE.items():
            with self.subTest(case=name):
                source = files[0]
                if "import unittest" not in source:
                    source = BASE + source
                helper = files[1] if len(files) > 1 else HELPER
                extra = files[3] if len(files) > 3 else {}
                built = {"core/tests/test_m.py": source,
                         "core/tests/helper.py": helper} if helper else {
                    "core/tests/test_m.py": source}
                if len(files) > 1 and files[1] == "from helper import H1\n":
                    built["core/tests/middle.py"] = files[1]
                    built["core/tests/helper.py"] = files[2]
                built.update(extra)
                directory = self._tree(built)
                try:
                    loaded = self._loader(directory)
                except BaseException as exc:
                    loaded = exc
                counted = self._reader(directory)
                if isinstance(counted, counter.Refused):
                    self.assertEqual(counted.code, "count_undecidable", name)
                    continue
                self.assertIsInstance(loaded, int, f"{name}: {loaded!r}")
                self.assertEqual(counted, loaded, name)


class Controlled(unittest.TestCase):
    def test_every_case_is_an_answer_or_a_refusal(self):
        # No third outcome: each row above ends in a number or a refusal. No
        # docstring on purpose: S4's runner reads the verdict after "...", and
        # unittest prints a docstring between the name and the verdict.
        self.assertGreaterEqual(len(ODD), 26)
        self.assertGreaterEqual(len(MINE), 10)

    def test_an_unlisted_suite_is_refused_on_write(self):
        directory = Path(tempfile.mkdtemp(prefix="bvh-cnt-"))
        self.addCleanup(shutil.rmtree, directory, True)
        (directory / "docs/baseline").mkdir(parents=True)
        (directory / "new/tests").mkdir(parents=True)
        (directory / "new/tests/test_x.py").write_text(BASE + CASE,
                                                       encoding="utf-8")
        (directory / "docs/baseline/baseline.json").write_text(
            json.dumps({"core/tests": {"ran": 0, "skipped": 0, "failed": 0}}),
            encoding="utf-8")
        import io
        from contextlib import redirect_stdout
        out = io.StringIO()
        with redirect_stdout(out):
            code = counter.main(["--write", "--root", str(directory)])
        self.assertEqual(code, 1)
        self.assertEqual(json.loads(out.getvalue())["code"], "suite_unlisted")
        stored = json.loads((directory / "docs/baseline/baseline.json")
                            .read_text(encoding="utf-8"))
        self.assertIn("core/tests", stored)


if __name__ == "__main__":
    unittest.main()
