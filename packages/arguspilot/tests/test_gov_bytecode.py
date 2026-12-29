#!/usr/bin/env python3
"""STO-1[4]: the governor never imports bytecode planted beside its sources.

The plan's sentence is about the *process*: a `__pycache__` entry beside a module
the governor imports — its header forged to look current (the interpreter's magic,
the source's own mtime and size), its body a payload — must not run. `-B` is not
this rule: it stops the interpreter *writing* bytecode, and a pyc that matches its
source is still read. The shipped start (`install_release.task_definition`) names
a pycache prefix nothing has written, so every import compiles from the source the
release manifest hashed.

The bed is the S7b smoke's own release (`smoke_s7b2.Case`): the code copied from
this tree, the release's interpreter and standard library, the definition's argv,
and a real tick as its own process. The module planted on is `gov/clock.py`,
imported at the top of `tick.py`; the payload writes a marker and raises, so a
governor that read it would die at import with the marker on disk.

Red without the repair: drop `-X pycache_prefix=...` from the definition's argv
and this test errors — the marker is written and the tick prints no report.
"""
import importlib.util
import marshal
import shutil
import struct
import sys
import tempfile
import unittest
from pathlib import Path

_HERE = Path(__file__).resolve().parent
_REPO = _HERE.parents[2]
if str(_HERE) not in sys.path:
    sys.path.insert(0, str(_HERE))
if str(_HERE / "smoke") not in sys.path:
    sys.path.insert(0, str(_HERE / "smoke"))

import smoke_s7b2  # noqa: E402



def payload_for(module, marker):
    """The code object a planted pyc carries: mark, then die at import."""
    source = ("open(%r, 'w').write('planted bytecode ran')\n"
              "raise RuntimeError('planted bytecode was imported')\n"
              % str(marker))
    return compile(source, str(module), "exec")


def planted_pyc(module, marker, *, tag=None):
    """The pyc path and bytes: a current header over a payload, not the source."""
    stat = module.stat()
    code = payload_for(module, marker)
    tag = tag or "cpython-%d%d" % sys.version_info[:2]
    header = (importlib.util.MAGIC_NUMBER + struct.pack("<I", 0)
              + struct.pack("<I", int(stat.st_mtime))
              + struct.pack("<I", stat.st_size))
    return (module.parent / "__pycache__"
            / ("%s.%s.pyc" % (module.stem, tag)), header + marshal.dumps(code))


class Planted(unittest.TestCase):
    """One real release, one planted entry, the shipped command."""

    def setUp(self):
        root = Path(tempfile.mkdtemp(prefix="gov-bytecode-"))
        self.case = smoke_s7b2.Case(root, "bytecode",
                                    targets=smoke_s7b2._targets(["lane-a"]),
                                    machine=True)
        self.addCleanup(self.case.close)
        self.addCleanup(shutil.rmtree, root, ignore_errors=True)

    def test_the_interpreter_is_told_to_read_no_planted_bytecode(self):
        definition = self.case.definition
        self.assertTrue(definition["bytecode_off"], definition)
        argv = list(definition["argv"])
        prefixes = [one for one in argv if one.startswith("pycache_prefix=")]
        self.assertEqual(len(prefixes), 1, argv)
        self.assertIn("-X", argv, argv)
        self.assertIsNone(definition["environment"].get("PYTHONPYCACHEPREFIX"),
                          definition["environment"])

    def test_a_planted_pyc_is_never_imported_and_the_manifest_stands(self):
        module = self.case.release / "packages" / "arguspilot" / "gov" / "clock.py"
        self.assertTrue(module.is_file(), module)
        marker = self.case.root / "planted.txt"
        path, text = planted_pyc(module, marker)
        # the release's files are hard links to the tree's, so a pyc that outlives
        # its own case is a poisoned `__pycache__` for every later child of this
        # checkout: it is removed, and the tree's own cache is checked empty of it
        self.assertTrue(str(path).startswith(str(self.case.root)), path)
        # the release's files are **hard links** to the tree's (`_export`): a pyc
        # planted beside a linked module can outlive the case in the tree's own
        # `__pycache__`. The module is made the release's own file first -- same
        # bytes, a new inode -- so the plant lives in the export and nowhere else.
        tree_module = _REPO / "packages" / "arguspilot" / "gov" / "clock.py"
        tree_body = tree_module.read_bytes()
        body = module.read_bytes()
        module.unlink()
        module.write_bytes(body)
        self.assertNotEqual(module.stat().st_ino, tree_module.stat().st_ino,
                            "the release's module is still the tree's inode")
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(text)
            manifest = self.case.release / "release-manifest.json"
            before = manifest.read_bytes()
            entry = self.case.tick()
            self.assertFalse(marker.exists(),
                             "the governor imported the planted bytecode")
            self.assertEqual(entry["rc"], 0, entry)
            self.assertIsNotNone(entry["report"], entry)
            self.assertEqual(manifest.read_bytes(), before,
                             "the release manifest changed")
            self.assertEqual(tree_module.read_bytes(), tree_body,
                             "the tree's own module changed")
        finally:
            if path.is_file():
                path.unlink()
            for folder in (_REPO / "packages" / "arguspilot" / "gov" / "__pycache__",
                           _REPO / "core" / "__pycache__"):
                if not folder.is_dir():
                    continue
                for one in folder.glob("*.pyc"):
                    if b"planted bytecode ran" in one.read_bytes():
                        one.unlink()


if __name__ == "__main__":
    unittest.main()
