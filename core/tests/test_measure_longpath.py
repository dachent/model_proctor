"""TEMPORARY measurement for the long-path view (round 7). Fails on purpose."""
import json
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


def git(*args, cwd=None):
    return base.git(*args, cwd=cwd)


class Measure(unittest.TestCase):
    """Print what four ways of pointing git at long objects do, then fail."""

    def test_measure(self):
        import _winapi
        try:
            import winreg
            key = winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE,
                                 r"SYSTEM\CurrentControlSet\Control\FileSystem")
            long_paths = winreg.QueryValueEx(key, "LongPathsEnabled")[0]
        except OSError:
            long_paths = "unreadable"
        version = subprocess.run(["git", "--version"], capture_output=True,
                                 text=True).stdout.strip()
        temp = tempfile.gettempdir()
        print(f"MEASURE git={version} LongPathsEnabled={long_paths} "
              f"len(TEMP)={len(temp)} TEMP={temp}")
        shared = Path(tempfile.mkdtemp(prefix="measure-"))
        self.addCleanup(shutil.rmtree, str(shared), True)
        bare = shared / "bare.git"
        git("init", "-q", "--bare", "-b", "main", str(bare), cwd=shared)
        seed = shared / "seed"
        git("clone", "-q", str(bare), str(seed), cwd=shared)
        (seed / "f.txt").write_text("one\n", encoding="utf-8")
        git("checkout", "-qb", "main", cwd=seed)
        git("add", ".", cwd=seed)
        git("commit", "-qm", "one", cwd=seed)
        git("push", "-q", "-u", "origin", "main", cwd=seed)

        for target in (252, 300):
            part = shared / ("deep%d" % target)
            while len(str(part / "repo" / ".git")) < target - 32:
                part = part / ("z" * 30)
            gap = target - len(str(part / "repo" / ".git")) - 1
            if gap > 0:
                part = part / ("q" * gap)
            os.makedirs(sweeper.extended_path(part), exist_ok=True)
            tree = part / "repo"
            short = shared / ("short%d" % target)
            git("clone", "-q", str(bare), str(short))
            shutil.move(sweeper.extended_path(short), sweeper.extended_path(tree))
            gitdir = tree / ".git"
            plain = str(gitdir)
            print(f"MEASURE target={target} len(git)={len(plain)} "
                  f"len(objects)={len(plain + chr(92) + 'objects')}")

            def probe(label, viewdir, extra=(), env_extra=None):
                env = lease_store._view_env(viewdir, tree)
                env.update(env_extra or {})
                answer = lease_store._g(lease_store._git_exe(), viewdir, env,
                                        *extra, "ls-tree", "-r", "HEAD")
                if answer is None:
                    print(f"MEASURE {label}: no answer")
                    return
                lines = len([one for one in answer.stdout.splitlines() if one])
                print(f"MEASURE {label}: rc={answer.returncode} "
                      f"lines={lines} stderr={(answer.stderr or '')[:200]!r}")

            base_dir = shared / ("views%d" % target)
            base_dir.mkdir()

            def fresh(tag):
                view = Path(tempfile.mkdtemp(prefix=tag, dir=str(base_dir)))
                for part_name in ("refs", "info"):
                    (view / part_name).mkdir(parents=True, exist_ok=True)
                (view / "config").write_text(lease_store.GIT_CONFIG,
                                             encoding="utf-8", newline="\n")
                for name in ("HEAD", "packed-refs"):
                    source = gitdir / name
                    if os.path.exists(sweeper.extended_path(source)):
                        shutil.copyfile(sweeper.extended_path(source),
                                        str(view / name))
                shutil.copytree(sweeper.extended_path(gitdir / "refs"),
                                str(view / "refs"), dirs_exist_ok=True)
                return view

            # a: as now
            view = fresh("a-")
            (view / "objects" / "info").mkdir(parents=True)
            (view / "objects" / "info" / "alternates").write_text(
                (Path(plain) / "objects").as_posix() + "\n", encoding="utf-8",
                newline="\n")
            probe("a-current", view)
            # b: -c core.longpaths=true on the command line
            view = fresh("b-")
            (view / "objects" / "info").mkdir(parents=True)
            (view / "objects" / "info" / "alternates").write_text(
                (Path(plain) / "objects").as_posix() + "\n", encoding="utf-8",
                newline="\n")
            probe("b-longpaths-flag", view, extra=("-c", "core.longpaths=true"))
            # c: the //?/ prefix in alternates
            view = fresh("c-")
            (view / "objects" / "info").mkdir(parents=True)
            extended = str(gitdir / "objects")
            funny = extended.replace("\\\\?\\", "//?/").replace("\\", "/")
            (view / "objects" / "info" / "alternates").write_text(
                funny + "\n", encoding="utf-8", newline="\n")
            probe("c-slash-prefix", view)
            # d: a junction to the objects, alternates the short view path
            view = fresh("d-")
            (view / "alt").mkdir()
            os.rmdir(str(view / "alt"))
            try:
                _winapi.CreateJunction(sweeper.extended_path(gitdir / "objects"),
                                      str(view / "alt"))
                (view / "objects" / "info").mkdir(parents=True)
                (view / "objects" / "info" / "alternates").write_text(
                    str(view / "alt") + "\n", encoding="utf-8", newline="\n")
                probe("d-junction", view)
            except OSError as exc:
                print(f"MEASURE d-junction: junction failed {exc}")
        self.fail("measurement done; see the log above")
