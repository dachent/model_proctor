#!/usr/bin/env python3
"""No two shipped modules share a file name.

Every folder here goes on `sys.path`, so a second `evaluator.py` is imported in
the first one's place as soon as both are used in one process: CI's one-process
suite showed it, a run of one file at a time cannot.
"""
import collections
import subprocess
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent


def shared(paths):
    seen = collections.defaultdict(list)
    for path in paths:
        name = path.rsplit("/", 1)[-1]
        if name.endswith(".py") and name != "__init__.py" \
                and "/tests/" not in "/" + path:
            seen[name.casefold()].append(path)
    return {name: found for name, found in seen.items() if len(found) > 1}


class Names(unittest.TestCase):
    def test_two_folders_with_one_name_are_found(self):
        self.assertEqual(shared(["a/x.py", "b/X.py", "a/__init__.py",
                                 "b/__init__.py", "c/tests/x.py"]),
                         {"x.py": ["a/x.py", "b/X.py"]})

    def test_no_shipped_module_shares_its_name(self):
        listed = subprocess.run(
            ["git", "-C", str(ROOT), "ls-files", "-z", "--cached", "--others",
             "--exclude-standard"], capture_output=True, timeout=120)
        self.assertEqual(listed.returncode, 0, listed.stderr)
        paths = listed.stdout.decode("utf-8").split("\0")
        self.assertGreater(len(paths), 100)
        self.assertEqual(shared(paths), {})


if __name__ == "__main__":
    unittest.main()
