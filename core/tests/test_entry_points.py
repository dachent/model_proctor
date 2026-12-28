"""A shipped command that starts nothing is not a command (n57's finding).

S3-O18 r54 moved `sys.dont_write_bytecode` to the top of three core CLIs and
left `sys.exit(main())` dead inside `main()`: every command ran, printed
nothing and exited 0 — the worst kind of green. This file holds the rule:

* a shipped `.py` under `core/`, `packages/` or `scripts/` (tests aside) that
  starts a `main` — `sys.exit(main(`, `raise SystemExit(main(`, or a call of
  `main` under a `__main__` guard anywhere — must call `main` from a TOP-LEVEL
  `if __name__ == "__main__":` block of its own module body;
* and the three CLIs that were broken are started once for real: a bad argument
  exits non-zero and prints something.
"""
import ast
import subprocess
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
TREES = ("core", "packages", "scripts")
STARTS = ("sys.exit(main(", "raise SystemExit(main(")
CLIS = ("core/project_config.py", "core/settings_preflight.py",
        "core/conformance.py")


def shipped_files():
    """Every shipped module under the three trees; a test folder is not shipped."""
    for name in TREES:
        for path in sorted((ROOT / name).rglob("*.py")):
            parts = path.relative_to(ROOT).parts
            if "tests" in parts[:-1] or path.name.startswith("test_"):
                continue
            yield path


def mentions_main(text):
    if any(marker in text for marker in STARTS):
        return True
    tree = ast.parse(text)
    for node in ast.walk(tree):
        if not isinstance(node, ast.If):
            continue
        if "__main__" not in ast.dump(node.test):
            continue
        for body in node.body:
            for one in ast.walk(body):
                if (isinstance(one, ast.Call)
                        and getattr(one.func, "id", None) == "main"):
                    return True
    return False


def top_level_start(text):
    """True when the module body itself guards a call of `main`."""
    tree = ast.parse(text)
    for node in tree.body:
        if not isinstance(node, ast.If) or "__main__" not in ast.dump(node.test):
            continue
        for one in ast.walk(node):
            if (isinstance(one, ast.Call)
                    and getattr(one.func, "id", None) == "main"):
                return True
    return False


class Entries(unittest.TestCase):
    def test_a_shipped_command_starts_from_the_top_level_guard(self):
        broken = []
        for path in shipped_files():
            text = path.read_text(encoding="utf-8", errors="replace")
            rel = path.relative_to(ROOT).as_posix()
            try:
                wants = mentions_main(text)
                starts = top_level_start(text)
            except SyntaxError as exc:
                broken.append("%s does not parse: %s" % (rel, exc))
                continue
            if wants and not starts:
                broken.append(
                    "%s starts a main that no top-level `if __name__ == "
                    "\"__main__\":` block calls" % rel)
        self.assertEqual(broken, [], "\n".join(broken))

    def test_the_three_core_clis_run_and_refuse_a_bad_argument(self):
        for rel in CLIS:
            with self.subTest(cli=rel):
                done = subprocess.run(
                    [sys.executable, "-B", str(ROOT / rel), "--no-such-argument"],
                    capture_output=True, text=True, timeout=120,
                    cwd=str(ROOT))
                self.assertNotEqual(done.returncode, 0,
                                    "%s accepted a bad argument silently" % rel)
                self.assertTrue((done.stdout + done.stderr).strip(),
                                "%s printed nothing" % rel)


if __name__ == "__main__":
    unittest.main()
