"""TEMPORARY: does the 8.3 short alternates path reach objects at 260? Fails on purpose."""
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

HERE = Path(__file__).resolve()
ROOT = HERE.parents[2]
sys.path.insert(0, str(ROOT / "core"))
sys.path.insert(0, str(HERE.parent))

import lease_store  # noqa: E402
import sweeper  # noqa: E402
import test_lease_close as base  # noqa: E402


class Measure(unittest.TestCase):
    def test_measure(self):
        version = subprocess.run(["git", "--version"], capture_output=True,
                                 text=True).stdout.strip()
        print(f"MEASURE git={version} len(TEMP)={len(tempfile.gettempdir())}")
        shared = Path(tempfile.mkdtemp(prefix="m3-"))
        self.addCleanup(shutil.rmtree, str(shared), True)
        bare = shared / "bare.git"
        base.git("init", "-q", "--bare", "-b", "main", str(bare), cwd=shared)
        seed = shared / "seed"
        base.git("clone", "-q", str(bare), str(seed), cwd=shared)
        (seed / "f.txt").write_text("one\n", encoding="utf-8")
        base.git("checkout", "-qb", "main", cwd=seed)
        base.git("add", ".", cwd=seed)
        base.git("commit", "-qm", "one", cwd=seed)
        base.git("push", "-q", "-u", "origin", "main", cwd=seed)
        for target in (252, 300):
            part = shared / ("deep%d" % target)
            while len(str(part / "repo" / ".git")) < target - 32:
                part = part / ("z" * 30)
            gap = target - len(str(part / "repo" / ".git")) - 1
            part = part / ("q" * gap)
            os.makedirs(sweeper.extended_path(part), exist_ok=True)
            tree = part / "repo"
            short = shared / ("short%d" % target)
            base.git("clone", "-q", str(bare), str(short))
            shutil.move(sweeper.extended_path(short),
                        sweeper.extended_path(tree))
            objects = tree / ".git" / "objects"
            print(f"MEASURE target={target} len(git)={len(str(tree / '.git'))} "
                  f"short={lease_store._short_path(objects)!r}")
            view = lease_store._view(Path(sweeper.extended_path(tree / ".git")), shared)
            line = (view / "objects" / "info" / "alternates").read_text(
                encoding="utf-8").strip()
            print(f"MEASURE target={target} alternates={line!r} "
                  f"len={len(line)}")
            env = lease_store._view_env(view, tree)
            answer = lease_store._g(lease_store._git_exe(), view, env,
                                    "ls-tree", "-r", "HEAD")
            if answer is None:
                print(f"MEASURE target={target}: no answer")
            else:
                print(f"MEASURE target={target}: rc={answer.returncode} "
                      f"lines={len([o for o in answer.stdout.splitlines() if o])} "
                      f"stderr={(answer.stderr or '')[:220]!r}")
        self.fail("measurement done; see the log above")
