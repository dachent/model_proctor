#!/usr/bin/env python3
"""core/lease_store.py's worktree close: the ruling (N4), the order (N3), the
kill matrix (N5) and the trash (SF1, SF2).

Every fixture is a git repository this test creates under its own temporary
root; nothing here touches a real checkout. The module's other tests live in
`test_lease_store.py`; this file runs in well under 40 s.
"""
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

HERE = Path(__file__).resolve()
ROOT = HERE.parents[2]
sys.path.insert(0, str(ROOT / "core"))
sys.path.insert(0, str(HERE.parent))

import interfaces as ifc  # noqa: E402
import lease_store  # noqa: E402
import state_schema  # noqa: E402
import sweeper  # noqa: E402
import test_lease_store as base  # noqa: E402

GIT = __import__("shutil").which("git")


def junction(link, target):
    """A real NTFS junction: no privilege needed, and islink() says False."""
    import _winapi
    _winapi.CreateJunction(str(target), str(link))


def make_writable(*paths):
    for path in paths:
        try:
            if os.path.exists(str(path)):
                os.chmod(str(path), 0o666)
        except OSError:
            pass


def git(*args, cwd=None):
    return subprocess.run(
        [GIT or "git", "-c", "user.name=t", "-c", "user.email=t@t",
         "-c", "core.hooksPath=" + os.devnull, "-c", "commit.gpgsign=false",
         "-c", "core.autocrlf=false",
         *args], cwd=str(cwd) if cwd else None, capture_output=True, text=True,
        encoding="utf-8", errors="replace", timeout=180)


class CloseCase(base.LeaseCase):
    """A lease case with one seed repository per class and a copy per test.

    `git clone` costs seconds on a loaded machine, so the class builds one seed
    and each test copies it (the copy keeps the remote and the tracking refs,
    which is what the ruling reads). The two fixtures that must be real git
    operations — a linked worktree and a separate git dir — use them.
    """

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        if GIT is None:
            raise unittest.SkipTest("git is not on PATH")
        cls.shared = Path(tempfile.mkdtemp(prefix="close-seed-"))
        cls.bare = cls.shared / "bare.git"
        git("init", "-q", "--bare", "-b", "main", str(cls.bare), cwd=cls.shared)
        seed = cls.shared / "seed"
        git("clone", "-q", str(cls.bare), str(seed), cwd=cls.shared)
        (seed / "f.txt").write_text("one", encoding="utf-8")
        (seed / ".gitignore").write_text("ign/\n.env\nbuild/\n",
                                         encoding="utf-8")
        git("checkout", "-qb", "main", cwd=seed)
        git("add", ".", cwd=seed)
        git("commit", "-qm", "one", cwd=seed)
        git("push", "-q", "-u", "origin", "main", cwd=seed)
        cls.seed_source = seed

    @classmethod
    def tearDownClass(cls):
        import shutil as sh
        sh.rmtree(str(cls.shared), ignore_errors=True)
        super().tearDownClass()

    def setUp(self):
        super().setUp()
        if GIT is None:
            self.fail("git is required for the close's tests and is not on PATH")
        self.seed = self.tmp / "seed"
        __import__("shutil").copytree(str(self.seed_source), str(self.seed))

    def clone(self, name):
        """A clone of the seed: the same repository, copied (cheap)."""
        path = self.wt / name
        __import__("shutil").copytree(str(self.seed), str(path))
        return path

    def linked(self, name):
        path = self.wt / name
        self.assertEqual(git("worktree", "add", "-q", "-b", name, str(path),
                             cwd=self.seed).returncode, 0)
        return path

    def separate(self, name):
        """The workstation's own shape: a working tree whose .git is a file
        pointing at a git dir outside it (cheap: a copy and a move)."""
        path = self.wt / name
        __import__("shutil").copytree(str(self.seed), str(path))
        gitdir = self.tmp / (name + ".git")
        __import__("shutil").move(str(path / ".git"), str(gitdir))
        (path / ".git").write_text("gitdir: " + str(gitdir) + "\n",
                                   encoding="utf-8")
        git("config", "core.worktree", str(path), cwd=path)
        return path

    def commit(self, repo, text="c"):
        (repo / "f.txt").write_text(text, encoding="utf-8")
        return git("commit", "-qam", text, cwd=repo).returncode

    def close_of(self, tree, name, **kwargs):
        lease = self.store.acquire("worktree", name, "A", (), 300, str(tree))
        return self.store.close_worktree(lease.lease_id, "A", **kwargs)


class Discovery(CloseCase):
    """Step 1: repository discovery and the unsaved rule on plain clones."""

    def test_a_clean_clone_closes(self):
        clone = self.clone("clean")
        self.assertEqual(self.close_of(clone, "clean").state, "released")
        self.assertFalse(clone.exists())

    def test_a_dirty_clone_is_refused_and_named(self):
        clone = self.clone("dirty")
        (clone / "f.txt").write_text("uncommitted", encoding="utf-8")
        (clone / "new.txt").write_text("untracked", encoding="utf-8")
        error = self.refuse(ifc.LEASE_UNSAVED, self.close_of, clone, "dirty")
        self.assertIn("unsaved work", error.detail)
        self.assertIn("new.txt", error.detail)
        self.assertTrue((clone / "new.txt").is_file())
        self.assertEqual(self.held("dirty"), [error.args[0] and
                                               self.held("dirty")[0]])

    def test_ignored_files_are_named_and_do_not_refuse(self):
        clone = self.clone("ignored")
        (clone / "build").mkdir()
        (clone / "build" / "out").write_text("o", encoding="utf-8")
        (clone / ".env").write_text("SECRET", encoding="utf-8")
        closed = self.close_of(clone, "ignored")
        self.assertEqual(closed.state, "released")
        self.assertIn("ignored entries removed", closed.note or "")
        self.assertFalse(clone.exists())

    def test_a_stash_refuses(self):
        clone = self.clone("stash")
        (clone / "f.txt").write_text("precious", encoding="utf-8")
        git("stash", cwd=clone)
        self.refuse(ifc.LEASE_UNSAVED, self.close_of, clone, "stash")

    def test_a_second_unpushed_branch_refuses(self):
        clone = self.clone("branch2")
        git("checkout", "-qb", "work", cwd=clone)
        self.assertEqual(self.commit(clone, "w"), 0)
        git("checkout", "-q", "main", cwd=clone)
        self.refuse(ifc.LEASE_UNSAVED, self.close_of, clone, "branch2")

    def test_a_tag_only_commit_refuses(self):
        clone = self.clone("tagged")
        git("checkout", "-q", "--detach", cwd=clone)
        self.assertEqual(self.commit(clone, "tagged"), 0)
        git("tag", "keep", cwd=clone)
        git("checkout", "-q", "main", cwd=clone)
        self.refuse(ifc.LEASE_UNSAVED, self.close_of, clone, "tagged")

    def test_a_detached_head_inside_refuses(self):
        clone = self.clone("detached")
        git("checkout", "-q", "--detach", cwd=clone)
        self.assertEqual(self.commit(clone, "det"), 0)
        self.refuse(ifc.LEASE_UNSAVED, self.close_of, clone, "detached")

    def test_an_unborn_head_with_no_files_is_clean(self):
        tree = self.wt / "unborn"
        tree.mkdir()
        git("init", "-q", str(tree), cwd=tree)
        self.assertEqual(self.close_of(tree, "unborn").state, "released")

    def test_a_rebase_in_progress_refuses(self):
        clone = self.clone("rebase")
        git("checkout", "-qb", "w", cwd=clone)
        self.assertEqual(self.commit(clone, "w1"), 0)
        self.assertEqual(self.commit(clone, "w2"), 0)
        subprocess.run([GIT, "-c", "user.name=t", "-c", "user.email=t@t",
                        "-c", "sequence.editor=true", "rebase", "-i", "HEAD~2"],
                       cwd=clone, capture_output=True, text=True)
        self.refuse(ifc.LEASE_UNSAVED, self.close_of, clone, "rebase")

    def test_an_untracked_nested_repository_refuses(self):
        clone = self.clone("nested")
        plain = clone / "n"
        git("init", "-q", str(plain), cwd=clone)
        (plain / "z").write_text("z", encoding="utf-8")
        error = self.refuse(ifc.LEASE_UNSAVED, self.close_of, clone, "nested")
        self.assertIn("n", error.detail)

    def test_a_repository_in_a_subfolder_with_work_refuses(self):
        lane = self.wt / "subrepo"
        lane.mkdir()
        git("clone", "-q", str(self.bare), str(lane / "repo"), cwd=self.tmp)
        (lane / "repo" / "f.txt").write_text("uncommitted", encoding="utf-8")
        self.refuse(ifc.LEASE_UNSAVED, self.close_of, lane, "subrepo")

    def test_a_no_remote_committed_tree_refuses_and_a_discard_works(self):
        tree = self.wt / "noremote"
        tree.mkdir()
        git("init", "-q", str(tree), cwd=tree)
        (tree / "f").write_text("1", encoding="utf-8")
        git("add", ".", cwd=tree)
        lease = self.store.acquire("worktree", "noremote", "A", (), 300,
                                   str(tree))
        self.refuse(ifc.LEASE_UNSAVED, self.store.close_worktree,
                    lease.lease_id, "A")
        closed = self.store.close_worktree(lease.lease_id, "A",
                                           reason="the fixture is rebuilt",
                                           discard_unsaved=True)
        self.assertEqual(closed.state, "released")
        self.assertIn("discarded unsaved work", closed.release_reason)
        self.assertFalse(tree.exists())

    def test_a_git_that_cannot_answer_refuses(self):
        clone = self.clone("unknown")
        blind = lease_store.LeaseStore(self.db,
                                       git_exe=str(self.tmp / "no-git.exe"))
        self.addCleanup(blind.close)
        lease = blind.acquire("worktree", "unknown", "A", (), 300, str(clone))
        error = self.refuse(ifc.LEASE_INVALID, blind.close_worktree,
                            lease.lease_id, "A")
        self.assertIn("cannot answer", error.detail)
        self.assertTrue((clone / "f.txt").is_file())

    def test_nothing_the_repository_configures_runs(self):
        clone = self.clone("hooks")
        mark = self.tmp / "hook-ran"
        hook = clone / ".git" / "hooks" / "post-index-change"
        hook.write_text(f"#!/bin/sh\necho x > '{mark.as_posix()}'\n",
                        encoding="utf-8")
        git("config", "core.fsmonitor", "touch " + (self.tmp / "fsm").as_posix(),
            cwd=clone)
        git("config", "filter.x.clean", "touch '" + (self.tmp / "flt").as_posix()
            + "'; cat", cwd=clone)
        (clone / ".git" / "info" / "attributes").write_text("* filter=x\n",
                                                            encoding="utf-8")
        os.utime(clone / "f.txt", (1, 1))
        self.assertEqual(self.close_of(clone, "hooks").state, "released")
        self.assertFalse(mark.exists(), "a hook ran")
        self.assertFalse((self.tmp / "fsm").exists(), "fsmonitor ran")
        self.assertFalse((self.tmp / "flt").exists(), "a clean filter ran")

    def test_an_inherited_git_dir_is_ignored(self):
        clone = self.clone("env")
        (clone / "f.txt").write_text("dirty", encoding="utf-8")
        clean = self.clone("env-clean")
        saved = {key: os.environ.get(key) for key in ("GIT_DIR", "GIT_WORK_TREE")}
        os.environ["GIT_DIR"] = str(clean / ".git")
        os.environ["GIT_WORK_TREE"] = str(clean)
        self.addCleanup(lambda: [os.environ.pop(key, None) if saved[key] is None
                                 else os.environ.__setitem__(key, saved[key])
                                 for key in saved])
        self.refuse(ifc.LEASE_UNSAVED, self.close_of, clone, "env")

    def test_a_non_ascii_name_is_handled(self):
        name = "\u0141\u0401\u00c1-\u00e9.txt"
        clone = self.clone("utf8")
        (clone / name).write_text("x", encoding="utf-8")
        git("add", ".", cwd=clone)
        self.assertEqual(self.commit(clone, "utf8"), 0)
        self.assertEqual(git("push", "-q", "origin", "main",
                             cwd=clone).returncode, 0)
        self.assertEqual(self.close_of(clone, "utf8").state, "released")
        self.assertFalse(clone.exists())


class Outside(CloseCase):
    """Step 2: repositories whose git data lives outside the tree."""

    def test_a_separate_git_dir_keeps_its_commits(self):
        tree = self.separate("sep")
        self.assertEqual(self.commit(tree, "local only"), 0)
        self.assertEqual(self.close_of(tree, "sep").state, "released")
        self.assertFalse(tree.exists())

    def test_a_linked_worktree_keeps_its_commits(self):
        tree = self.linked("linked")
        self.assertEqual(self.commit(tree, "local"), 0)
        self.assertEqual(self.close_of(tree, "linked").state, "released")

    def test_a_detached_head_outside_refuses(self):
        tree = self.separate("sep-detached")
        git("checkout", "-q", "--detach", cwd=tree)
        self.assertEqual(self.commit(tree, "det"), 0)
        error = self.refuse(ifc.LEASE_UNSAVED, self.close_of, tree,
                            "sep-detached")
        self.assertIn("detached", error.detail.lower())

    def test_a_clean_linked_worktree_closes_and_frees_its_branch(self):
        tree = self.linked("free")
        self.assertEqual(self.close_of(tree, "free").state, "released")
        self.assertFalse(tree.exists())
        listing = git("worktree", "list", cwd=self.seed).stdout
        self.assertNotIn(str(tree).replace("\\", "/"), listing.replace("\\", "/"))
        self.assertEqual(git("branch", "-D", "free", cwd=self.seed).returncode, 0)

    def test_a_locked_linked_worktree_refuses(self):
        tree = self.linked("locked")
        git("worktree", "lock", str(tree), cwd=self.seed)
        self.addCleanup(git, "worktree", "unlock", str(tree), cwd=self.seed)
        error = self.refuse(ifc.LEASE_INVALID, self.close_of, tree, "locked")
        self.assertIn("locked", error.detail)
        self.assertTrue(tree.exists())


class Order(CloseCase):
    """Step 3: the short closing transaction and the rename (N3)."""

    def test_a_leftover_worktree_fails_close_and_destroys_nothing(self):
        tree = self.tree("leftover", files=("a.txt", "b.txt", "deep/y.txt"))
        lease = self.store.acquire("worktree", "leftover", "A", (), 300,
                                   str(tree))
        handle = open(str(tree / "a.txt"), "rb")
        try:
            error = self.refuse(ifc.LEASE_NOT_HELD, self.store.close_worktree,
                                lease.lease_id, "A")
            self.assertIn("moved", (error.detail or "").lower())
        finally:
            handle.close()
        for relative in ("a.txt", "b.txt", "deep/y.txt"):
            self.assertTrue((tree / relative).exists(), relative)
        self.assertEqual(self.held("leftover"), [lease.lease_id])
        self.assertEqual(self.store.close_worktree(lease.lease_id,
                                                   "A").state, "released")
        self.assertFalse(tree.exists())

    def test_a_folder_held_as_a_cwd_fails_close(self):
        tree = self.tree("cwd", files=("only.txt",))
        child = subprocess.Popen([sys.executable, "-c", base.SLEEPER],
                                 cwd=str(tree))
        self.addCleanup(base.LeaseCase.reap, child)
        lease = self.store.acquire("worktree", "cwd", "A", (), 300, str(tree))
        self.refuse(ifc.LEASE_NOT_HELD, self.store.close_worktree,
                    lease.lease_id, "A")
        self.assertTrue(tree.exists())
        child.kill()
        child.wait(timeout=120)
        self.assertEqual(self.store.close_worktree(lease.lease_id,
                                                   "A").state, "released")

    def test_a_stale_close_does_not_delete_the_next_holders_tree(self):
        tree = self.tree("stale", files=("mine.txt",))
        first = self.store.acquire("worktree", "stale", "A", (), 0, str(tree))
        real = lease_store._unsaved
        done = []

        def watcher(source, exe=None):
            if not done:
                done.append(True)
                self.store.release_overdue(first.lease_id, "lead-1", "expired",
                                           ())
                self.store.acquire("worktree", "stale", "B", (), 300, str(tree))
            return real(source, exe)

        lease_store._unsaved = watcher
        self.addCleanup(setattr, lease_store, "_unsaved", real)
        self.refuse(ifc.LEASE_NOT_HELD, self.store.close_worktree,
                    first.lease_id, "A")
        self.assertTrue((tree / "mine.txt").is_file())
        self.assertEqual(len(self.held("stale")), 1)

    def test_a_non_owner_and_a_recorded_child_refuse(self):
        tree = self.tree("guarded", files=("a.txt",))
        child, live = self.spawn()
        lease = self.store.acquire("worktree", "guarded", "A", (live,), 300,
                                   str(tree))
        self.refuse(ifc.LEASE_NOT_HELD, self.store.close_worktree,
                    lease.lease_id, "B")
        self.refuse(ifc.LEASE_CHILD_ALIVE, self.store.close_worktree,
                    lease.lease_id, "A")
        child.kill()
        child.wait(timeout=120)
        self.assertEqual(self.store.close_worktree(lease.lease_id,
                                                   "A").state, "released")

    def test_a_link_in_a_middle_component_refuses(self):
        victim = self.tree("victim", files=("sub/keep.txt",))
        holder = self.wt / "holder"
        holder.mkdir()
        junction(holder / "j", victim)
        self.refuse(ifc.LEASE_INVALID, self.store.acquire,
                    "worktree", "middle", "A", (), 300,
                    str(holder / "j" / "sub"))
        self.assertTrue((victim / "sub" / "keep.txt").is_file())

    def test_read_only_files_are_deleted(self):
        tree = self.tree("readonly", files=("a.txt", "objects/pack.pack"))
        os.chmod(str(tree / "a.txt"), 0o444)
        os.chmod(str(tree / "objects" / "pack.pack"), 0o444)
        self.addCleanup(make_writable, tree / "a.txt",
                        tree / "objects" / "pack.pack")
        lease = self.store.acquire("worktree", "readonly", "A", (), 300,
                                   str(tree))
        self.assertEqual(self.store.close_worktree(lease.lease_id,
                                                   "A").state, "released")
        self.assertFalse(tree.exists())


class Killed(BaseException):
    """What a stop in the middle of a close raises."""


class Kill(CloseCase):
    """Step 4 (N5): a stop at any step is repeatable without a discard."""

    POINTS = ("before_rename", "after_rename", "after_prune", "mid_delete",
              "before_release")

    def build(self, kind, name):
        if kind == "clone":
            return self.clone(name)
        if kind == "linked":
            return self.linked(name)
        return self.separate(name)

    def stop_at(self, point):
        """Patch one step so the close dies there; returns the restore."""
        saved = {"apply": sweeper.apply, "prune": lease_store.LeaseStore
                 ._prune_registration, "finish": lease_store.LeaseStore
                 ._finish_close, "writable": lease_store._make_writable,
                 "rename": lease_store.os.rename}

        def boom(*args, **kwargs):
            raise Killed()

        if point == "before_rename":
            lease_store.os.rename = boom
        elif point == "after_rename":
            lease_store.LeaseStore._prune_registration = boom
        elif point == "after_prune":
            lease_store._make_writable = boom
        elif point == "mid_delete":
            def half(plan):
                target = plan["removed"][0]["path"]
                for child in os.listdir(target)[:1]:
                    child_path = os.path.join(target, child)
                    if os.path.isfile(child_path):
                        os.unlink(child_path)
                boom()
            lease_store.sweeper.apply = half
        elif point == "before_release":
            lease_store.LeaseStore._finish_close = boom
        return saved

    @staticmethod
    def restore(saved):
        lease_store.sweeper.apply = saved["apply"]
        lease_store.LeaseStore._prune_registration = saved["prune"]
        lease_store.LeaseStore._finish_close = saved["finish"]
        lease_store._make_writable = saved["writable"]
        lease_store.os.rename = saved["rename"]

    def test_a_stop_at_every_step_is_repeatable(self):
        for kind in ("clone", "linked", "sep"):
            for point in self.POINTS:
                with self.subTest(kind=kind, point=point):
                    name = f"{kind}-{point}"
                    tree = self.build(kind, name)
                    lease = self.store.acquire("worktree", name, "A", (), 0,
                                               str(tree))
                    saved = self.stop_at(point)
                    try:
                        with self.assertRaises((Killed, ifc.InterfaceRefused)):
                            self.store.close_worktree(lease.lease_id, "A")
                    finally:
                        self.restore(saved)
                    if self.store.held(name):
                        closed = self.store.close_worktree(lease.lease_id, "A")
                        self.assertEqual(closed.state, "released",
                                         f"{kind} stopped at {point}: the "
                                         f"repeat needed a discard")
                    self.assertFalse(tree.exists(), f"{kind} at {point}")

    def test_a_real_kill_after_the_rename_is_repeatable(self):
        """Two of the steps are proved with a real process kill."""
        tree = self.clone("real-kill")
        lease = self.store.acquire("worktree", "real-kill", "A", (), 0,
                                   str(tree))
        script = self.tmp / "closer.py"
        script.write_text(
            "import os, sys, time\n"
            f"sys.path.insert(0, r'{ROOT / 'core'}')\n"
            "import lease_store, interfaces as ifc\n"
            f"os.environ['BVH_PATH_WT'] = r'{self.wt}'\n"
            f"os.environ['BVH_ROOT'] = r'{self.root}'\n"
            f"os.environ['BVH_PATH_HARNESS_ROOT'] = r'{self.root}'\n"
            "real = lease_store.LeaseStore._prune_registration\n"
            "def hang(self, tree):\n"
            "    print('moved', flush=True)\n"
            "    time.sleep(120)\n"
            "lease_store.LeaseStore._prune_registration = hang\n"
            f"store = lease_store.LeaseStore(r'{self.db}')\n"
            f"store.close_worktree('{lease.lease_id}', 'A')\n",
            encoding="utf-8")
        child = subprocess.Popen([sys.executable, str(script)],
                                 stdout=subprocess.PIPE, text=True)
        self.addCleanup(base.LeaseCase.reap, child)
        self.assertEqual(child.stdout.readline().strip(), "moved")
        child.kill()
        child.wait(timeout=120)
        child.stdout.close()
        self.assertTrue(self.store.held("real-kill"))
        closed = self.store.close_worktree(lease.lease_id, "A")
        self.assertEqual(closed.state, "released")
        self.assertFalse(tree.exists())


class Trash(CloseCase):
    """Step 5 (SF1, SF2): the trash cannot be leased and a remainder is finished."""

    def test_the_trash_folder_cannot_be_leased(self):
        trash = self.wt / ".trash"
        (trash / "x").mkdir(parents=True)
        for folder in (str(trash), str(trash / "x")):
            with self.subTest(folder=folder):
                with self.assertRaises(ifc.InterfaceRefused) as caught:
                    self.store.acquire("worktree", "t", "A", (), 30, folder)
                self.assertEqual(caught.exception.code, ifc.LEASE_INVALID)

    def test_a_foreign_folder_and_a_link_in_the_trash_are_kept(self):
        trash = self.wt / ".trash"
        (trash / "someone-elses").mkdir(parents=True)
        (trash / "someone-elses" / "keep").write_text("k", encoding="utf-8")
        outside = self.tmp / "victim"
        outside.mkdir()
        (outside / "keep").write_text("k", encoding="utf-8")
        junction(trash / "link", outside)
        report = {Path(row["path"]).name: row for row in self.store.sweep_trash()}
        self.assertEqual(report["someone-elses"]["action"], "kept")
        self.assertEqual(report["link"]["action"], "kept")
        self.assertTrue((trash / "someone-elses" / "keep").is_file())
        self.assertTrue((outside / "keep").is_file())

    def test_sweep_trash_finishes_a_recorded_remainder(self):
        tree = self.clone("remainder")
        lease = self.store.acquire("worktree", "remainder", "A", (), 30,
                                   str(tree))
        saved = lease_store._make_writable
        handles = []

        def slow(path):
            saved(path)
            handles.append(open(Path(path) / "f.txt", "rb"))

        lease_store._make_writable = slow
        self.addCleanup(setattr, lease_store, "_make_writable", saved)
        closed = self.store.close_worktree(lease.lease_id, "A")
        self.assertIn("trash remainder", closed.note or "")
        lease_store._make_writable = saved      # the sweep must not re-open it
        for handle in handles:
            handle.close()
        report = self.store.sweep_trash()
        self.assertEqual([row["action"] for row in report], ["removed"])


if __name__ == "__main__":
    unittest.main()
