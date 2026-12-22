"""The worktree close: N3-N5, the lead's ruling and the trash (part B)."""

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
SLEEPER = base.SLEEPER


def git(*args, cwd=None):
    return subprocess.run(
        [GIT or "git", "-c", "user.name=t", "-c", "user.email=t@t",
         "-c", "core.hooksPath=" + os.devnull, "-c", "commit.gpgsign=false",
         *args], cwd=str(cwd) if cwd else None, capture_output=True, text=True,
        encoding="utf-8", errors="replace", timeout=180)


class CloseCase(base.LeaseCase):
    """A lease case with a bare remote and the fixtures the ruling needs."""

    def setUp(self):
        super().setUp()
        if GIT is None:
            self.fail("git is required for the close's tests and is not on PATH")
        self.bare = self.tmp / "bare.git"
        seed = self.tmp / "seed"
        self.assertEqual(git("init", "-q", "--bare", "-b", "main",
                             str(self.bare), cwd=self.tmp).returncode, 0)
        self.assertEqual(git("clone", "-q", str(self.bare), str(seed),
                             cwd=self.tmp).returncode, 0)
        (seed / "f.txt").write_text("one", encoding="utf-8")
        (seed / ".gitignore").write_text("ign/\n.env\nbuild/\n", encoding="utf-8")
        git("checkout", "-qb", "main", cwd=seed)
        git("add", ".", cwd=seed)
        git("commit", "-qm", "one", cwd=seed)
        self.assertEqual(git("push", "-q", "-u", "origin", "main",
                             cwd=seed).returncode, 0)
        self.seed = seed

    def clone(self, name):
        path = self.wt / name
        self.assertEqual(git("clone", "-q", str(self.bare), str(path),
                             cwd=self.tmp).returncode, 0)
        return path

    def linked(self, name):
        path = self.wt / name
        self.assertEqual(git("worktree", "add", "-q", "-b", name, str(path),
                             cwd=self.seed).returncode, 0)
        return path

    def separate(self, name):
        path = self.wt / name
        gitdir = self.tmp / (name + ".git")
        answer = git("clone", "-q", "--separate-git-dir", str(gitdir),
                     str(self.bare), str(path), cwd=self.tmp)
        self.assertEqual(answer.returncode, 0, answer.stderr)
        return path

    def commit(self, repo, text="c"):
        (repo / "f.txt").write_text(text, encoding="utf-8")
        return git("commit", "-qam", text, cwd=repo).returncode


class Close(CloseCase):
    """sto-2-leftover-worktree-fails-close (5 #55) and the path rule."""

    def test_a_leftover_worktree_fails_close(self):
        tree = self.tree("lane-a")
        lease = self.store.acquire("worktree", "lane-a", "run-1", (), 300,
                                   str(tree))
        handle = open(str(tree / "a.txt"), "rb")
        try:
            error = self.refuse(ifc.LEASE_NOT_HELD, self.store.close_worktree,
                                lease.lease_id, "run-1")
            self.assertIn("moved", (error.detail or "").lower())
        finally:
            handle.close()
        self.assertEqual(self.held("lane-a"), [lease.lease_id])
        self.assertEqual((tree / "a.txt").read_text(encoding="utf-8"), "x" * 32)
        closed = self.store.close_worktree(lease.lease_id, "run-1")
        self.assertEqual(closed.state, "released")
        self.assertFalse(tree.exists())

    def test_an_empty_folder_held_by_a_process_fails_close(self):
        tree = self.tree("lane-cwd", files=("only.txt",))
        child = subprocess.Popen([sys.executable, "-c", SLEEPER], cwd=str(tree))
        self.addCleanup(base.LeaseCase.reap, child)
        lease = self.store.acquire("worktree", "lane-cwd", "run-1", (), 300,
                                   str(tree))
        self.refuse(ifc.LEASE_NOT_HELD, self.store.close_worktree,
                    lease.lease_id, "run-1")
        self.assertTrue(tree.exists())
        child.kill()
        child.wait(timeout=120)
        self.assertEqual(self.store.close_worktree(lease.lease_id,
                                                   "run-1").state, "released")

    def test_a_junction_is_removed_as_a_link(self):
        outside = self.wt / "outside"
        outside.mkdir()
        (outside / "keep.txt").write_text("keep", encoding="utf-8")
        (outside / "big.bin").write_bytes(b"0" * 1000000)
        tree = self.tree("lane-b", files=("own.txt",))
        base.junction(tree / "link", outside)
        measured, failures = sweeper.usage_bytes(tree)
        self.assertEqual(failures, 0)
        self.assertLess(measured, 100000)
        lease = self.store.acquire("worktree", "lane-b", "run-1", (), 300,
                                   str(tree))
        self.assertEqual(self.store.close_worktree(lease.lease_id,
                                                   "run-1").state, "released")
        self.assertFalse(tree.exists())
        self.assertTrue((outside / "keep.txt").is_file())

    def test_a_link_in_a_middle_component_is_refused(self):
        victim = self.tree("victim", files=("sub/keep.txt",))
        holder = self.wt / "mine"
        holder.mkdir()
        base.junction(holder / "j", victim)
        self.refuse(ifc.LEASE_INVALID, self.store.acquire,
                    "worktree", "lane-mj", "run-1", (), 300,
                    str(holder / "j" / "sub"))
        self.assertTrue((victim / "sub" / "keep.txt").is_file())

    def test_a_parent_swapped_for_a_link_before_the_close_is_refused(self):
        group = self.wt / "grp"
        tree = group / "x"
        tree.mkdir(parents=True)
        (tree / "keep.txt").write_text("k", encoding="utf-8")
        lease = self.store.acquire("worktree", "lane-ps", "run-1", (), 300,
                                   str(tree))
        outside = self.tmp / "ov"
        (outside / "x").mkdir(parents=True)
        (outside / "x" / "keep.txt").write_text("outside", encoding="utf-8")
        os.rename(str(group), str(self.tmp / "parked"))
        base.junction(group, outside)
        self.refuse(ifc.LEASE_INVALID, self.store.close_worktree, lease.lease_id,
                    "run-1")
        self.assertTrue((outside / "x" / "keep.txt").is_file())

    def test_a_non_owner_cannot_close(self):
        tree = self.tree("lane-other")
        lease = self.store.acquire("worktree", "lane-other", "A", (), 300,
                                   str(tree))
        self.refuse(ifc.LEASE_NOT_HELD, self.store.close_worktree,
                    lease.lease_id, "B")
        self.assertTrue((tree / "a.txt").is_file())

    def test_a_close_refuses_while_a_recorded_child_lives(self):
        tree = self.tree("lane-live")
        child, live = self.spawn()
        lease = self.store.acquire("worktree", "lane-live", "A", (live,), 300,
                                   str(tree))
        self.refuse(ifc.LEASE_CHILD_ALIVE, self.store.close_worktree,
                    lease.lease_id, "A")
        child.kill()
        child.wait(timeout=120)
        self.assertEqual(self.store.close_worktree(lease.lease_id,
                                                   "A").state, "released")

    def test_a_stale_close_does_not_delete_the_next_holders_tree(self):
        """N3: the row is rechecked, and the folder renamed, in one transaction."""
        tree = self.tree("lane-stale", files=("mine.txt",))
        first = self.store.acquire("worktree", "lane-stale", "A", (), 0,
                                   str(tree))
        real = lease_store._unsaved
        done = []

        def watcher(source, exe=None):
            if not done:
                done.append(True)
                # the first lease dies and a second holder takes the same tree
                self.store.release_overdue(first.lease_id, "lead-1", "expired",
                                           ())
                self.store.acquire("worktree", "lane-stale", "B", (), 300,
                                   str(tree))
            return real(source, exe)

        lease_store._unsaved = watcher
        self.addCleanup(setattr, lease_store, "_unsaved", real)
        self.refuse(ifc.LEASE_NOT_HELD, self.store.close_worktree,
                    first.lease_id, "A")
        self.assertTrue((tree / "mine.txt").is_file(),
                        "a stale close deleted the next holder's tree")
        self.assertEqual(len(self.held("lane-stale")), 1)

    def test_a_clean_clone_closes(self):
        clone = self.clone("lane-clean")
        lease = self.store.acquire("worktree", "lane-clean", "A", (), 300,
                                   str(clone))
        self.assertEqual(self.store.close_worktree(lease.lease_id,
                                                   "A").state, "released")
        self.assertFalse(clone.exists())

    def test_a_clean_linked_worktree_closes_and_frees_its_branch(self):
        tree = self.linked("lane")
        lease = self.store.acquire("worktree", "lane", "A", (), 300, str(tree))
        self.assertEqual(self.store.close_worktree(lease.lease_id,
                                                   "A").state, "released")
        self.assertFalse(tree.exists())
        listing = git("worktree", "list", cwd=self.seed).stdout
        self.assertNotIn(str(tree).replace("\\", "/"), listing.replace("\\", "/"))
        self.assertEqual(git("branch", "-D", "lane", cwd=self.seed).returncode, 0)

    def test_a_clean_separate_git_dir_closes(self):
        tree = self.separate("lane-sep")
        lease = self.store.acquire("worktree", "lane-sep", "A", (), 300,
                                   str(tree))
        self.assertEqual(self.store.close_worktree(lease.lease_id,
                                                   "A").state, "released")
        self.assertFalse(tree.exists())

    def test_read_only_files_are_deleted(self):
        tree = self.tree("lane-ro", files=("a.txt", "objects/pack.pack"))
        os.chmod(str(tree / "a.txt"), 0o444)
        os.chmod(str(tree / "objects" / "pack.pack"), 0o444)
        self.addCleanup(base.make_writable, tree / "a.txt",
                        tree / "objects" / "pack.pack")
        lease = self.store.acquire("worktree", "lane-ro", "A", (), 300,
                                   str(tree))
        closed = self.store.close_worktree(lease.lease_id, "A")
        self.assertEqual(closed.state, "released")
        self.assertFalse(tree.exists())

    def test_a_non_ascii_name_is_handled(self):
        """Should-fix 6."""
        name = "\u0141\u0401\u00c1-\u00e9.txt"
        tree = self.tree("lane-utf", files=(name,))
        clone = self.clone("lane-utf-git")
        (clone / name).write_text("x", encoding="utf-8")
        self.assertEqual(self.commit(clone, "utf8 name"), 0)
        for path, label in ((tree, "lane-utf"), (clone, "lane-utf-git")):
            lease = self.store.acquire("worktree", label, "A", (), 300,
                                       str(path))
            self.assertEqual(self.store.close_worktree(lease.lease_id,
                                                       "A").state, "released")
            self.assertFalse(path.exists())


class Ruling(CloseCase):
    """The lead's ruling on unsaved work (N4)."""

    def close_of(self, tree, name, **kwargs):
        lease = self.store.acquire("worktree", name, "A", (), 300, str(tree))
        return self.store.close_worktree(lease.lease_id, "A", **kwargs)

    def test_a_dirty_worktree_is_refused_and_named(self):
        clone = self.clone("lane-dirty")
        (clone / "f.txt").write_text("uncommitted", encoding="utf-8")
        (clone / "new.txt").write_text("untracked", encoding="utf-8")
        error = self.refuse(ifc.LEASE_NOT_HELD, self.close_of, clone, "lane-dirty")
        self.assertIn("unsaved", error.detail)
        self.assertIn("new.txt", error.detail)
        self.assertTrue((clone / "new.txt").is_file())

    def test_ignored_files_are_named_but_do_not_refuse(self):
        clone = self.clone("lane-ignored")
        (clone / "build").mkdir()
        (clone / "build" / "out").write_text("o", encoding="utf-8")
        (clone / ".env").write_text("SECRET", encoding="utf-8")
        closed = self.close_of(clone, "lane-ignored")
        self.assertEqual(closed.state, "released")
        self.assertFalse(clone.exists())

    def test_a_stash_refuses(self):
        clone = self.clone("lane-stash")
        (clone / "f.txt").write_text("precious", encoding="utf-8")
        git("stash", cwd=clone)
        self.refuse(ifc.LEASE_NOT_HELD, self.close_of, clone, "lane-stash")

    def test_a_second_unpushed_branch_refuses(self):
        clone = self.clone("lane-br2")
        git("checkout", "-qb", "work", cwd=clone)
        self.assertEqual(self.commit(clone, "w"), 0)
        git("checkout", "-q", "main", cwd=clone)
        self.refuse(ifc.LEASE_NOT_HELD, self.close_of, clone, "lane-br2")

    def test_a_tag_only_commit_refuses(self):
        clone = self.clone("lane-tag")
        git("checkout", "-q", "--detach", cwd=clone)
        self.assertEqual(self.commit(clone, "tagged"), 0)
        git("tag", "keep", cwd=clone)
        git("checkout", "-q", "main", cwd=clone)
        self.refuse(ifc.LEASE_NOT_HELD, self.close_of, clone, "lane-tag")

    def test_a_detached_head_inside_refuses(self):
        clone = self.clone("lane-det")
        git("checkout", "-q", "--detach", cwd=clone)
        self.assertEqual(self.commit(clone, "det"), 0)
        self.refuse(ifc.LEASE_NOT_HELD, self.close_of, clone, "lane-det")

    def test_a_detached_head_outside_refuses(self):
        """Git data outside: commits survive, a detached HEAD does not."""
        tree = self.separate("lane-det-out")
        git("checkout", "-q", "--detach", cwd=tree)
        self.assertEqual(self.commit(tree, "det-out"), 0)
        error = self.refuse(ifc.LEASE_NOT_HELD, self.close_of, tree,
                            "lane-det-out")
        self.assertIn("detached", error.detail)

    def test_an_unpushed_commit_with_git_outside_is_kept(self):
        """Git data outside: committed work survives, so it does not refuse."""
        tree = self.separate("lane-sep-unpushed")
        self.assertEqual(self.commit(tree, "local only"), 0)
        self.assertEqual(self.close_of(tree, "lane-sep-unpushed").state,
                         "released")
        self.assertFalse(tree.exists())

    def test_a_linked_unpushed_commit_is_kept(self):
        tree = self.linked("lane-lnk-unpushed")
        self.assertEqual(self.commit(tree, "local"), 0)
        self.assertEqual(self.close_of(tree, "lane-lnk-unpushed").state,
                         "released")

    def test_an_untracked_nested_repository_refuses(self):
        clone = self.clone("lane-nest2")
        plain = clone / "n"
        git("init", "-q", str(plain), cwd=clone)
        (plain / "z").write_text("z", encoding="utf-8")
        error = self.refuse(ifc.LEASE_NOT_HELD, self.close_of, clone,
                            "lane-nest2")
        self.assertIn("n", error.detail)

    def test_a_repository_in_a_subfolder_with_work_refuses(self):
        lane = self.wt / "lane-sub"
        lane.mkdir()
        git("clone", "-q", str(self.bare), str(lane / "repo"), cwd=self.tmp)
        (lane / "repo" / "f.txt").write_text("uncommitted", encoding="utf-8")
        self.refuse(ifc.LEASE_NOT_HELD, self.close_of, lane, "lane-sub")

    def test_a_rebase_in_progress_refuses(self):
        clone = self.clone("lane-reb")
        git("checkout", "-qb", "w", cwd=clone)
        self.assertEqual(self.commit(clone, "w1"), 0)
        self.assertEqual(self.commit(clone, "w2"), 0)
        subprocess.run([GIT, "-c", "user.name=t", "-c", "user.email=t@t",
                        "-c", "sequence.editor=true", "rebase", "-i", "HEAD~2"],
                       cwd=clone, capture_output=True, text=True)
        self.refuse(ifc.LEASE_NOT_HELD, self.close_of, clone, "lane-reb")

    def test_a_no_remote_committed_tree_refuses_and_a_discard_works(self):
        tree = self.wt / "lane-norem"
        tree.mkdir()
        git("init", "-q", str(tree), cwd=tree)
        (tree / "f").write_text("1", encoding="utf-8")
        git("add", ".", cwd=tree)
        self.refuse(ifc.LEASE_NOT_HELD, self.close_of, tree, "lane-norem")
        lease = self.store.acquire("worktree", "lane-norem", "A", (), 300,
                                   str(tree))
        closed = self.store.close_worktree(lease.lease_id, "A",
                                           reason="the fixture is rebuilt",
                                           discard_unsaved=True)
        self.assertEqual(closed.state, "released")
        self.assertIn("discarded unsaved work", closed.release_reason)
        self.assertFalse(tree.exists())

    def test_an_unborn_head_with_no_files_is_clean(self):
        tree = self.wt / "lane-unborn"
        tree.mkdir()
        git("init", "-q", str(tree), cwd=tree)
        self.assertEqual(self.close_of(tree, "lane-unborn").state, "released")

    def test_a_stale_tracking_ref_is_clean(self):
        clone = self.clone("lane-stale-ref")
        git("checkout", "-qb", "gone", cwd=clone)
        self.assertEqual(self.commit(clone, "gone"), 0)
        self.assertEqual(git("push", "-q", "origin", "gone", cwd=clone).returncode, 0)
        git("branch", "-D", "gone", cwd=self.bare)
        self.assertEqual(self.close_of(clone, "lane-stale-ref").state, "released")

    def test_a_locked_linked_worktree_refuses(self):
        """Should-fix 4."""
        tree = self.linked("lane-lock")
        git("worktree", "lock", str(tree), cwd=self.seed)
        self.addCleanup(git, "worktree", "unlock", str(tree), cwd=self.seed)
        error = self.refuse(ifc.LEASE_INVALID, self.close_of, tree, "lane-lock")
        self.assertIn("locked", error.detail)
        self.assertTrue(tree.exists())

    def test_a_git_that_cannot_answer_refuses(self):
        clone = self.clone("lane-unknown")
        blind = lease_store.LeaseStore(self.db, git_exe=str(self.tmp /
                                                            "no-such-git.exe"))
        self.addCleanup(blind.close)
        lease = blind.acquire("worktree", "lane-unknown", "A", (), 300,
                             str(clone))
        error = self.refuse(ifc.LEASE_INVALID, blind.close_worktree,
                            lease.lease_id, "A")
        self.assertIn("cannot answer", error.detail)
        self.assertTrue((clone / "f.txt").is_file())

    def test_nothing_the_repository_configures_runs(self):
        """Hooks, fsmonitor and clean filters are not executed."""
        clone = self.clone("lane-hook")
        mark = self.tmp / "ran"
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
        self.assertEqual(self.close_of(clone, "lane-hook").state, "released")
        self.assertFalse(mark.exists(), "a hook ran")
        self.assertFalse((self.tmp / "fsm").exists(), "fsmonitor ran")
        self.assertFalse((self.tmp / "flt").exists(), "a clean filter ran")

    def test_an_inherited_git_dir_is_ignored(self):
        clone = self.clone("lane-env")
        (clone / "f.txt").write_text("dirty", encoding="utf-8")
        clean = self.clone("lane-env-clean")
        saved = {key: os.environ.get(key) for key in ("GIT_DIR", "GIT_WORK_TREE")}
        os.environ["GIT_DIR"] = str(clean / ".git")
        os.environ["GIT_WORK_TREE"] = str(clean)
        self.addCleanup(lambda: [os.environ.pop(key, None)
                                 if saved[key] is None
                                 else os.environ.__setitem__(key, saved[key])
                                 for key in saved])
        self.refuse(ifc.LEASE_NOT_HELD, self.close_of, clone, "lane-env")


class Kill(CloseCase):
    """N5: a kill at any step is repeatable without a discard."""

    POINTS = ("before_rename", "after_rename", "after_prune", "mid_delete",
              "before_release")

    def build(self, kind, name):
        if kind == "clone":
            return self.clone(name)
        if kind == "linked":
            return self.linked(name)
        return self.separate(name)

    def test_a_kill_at_every_step_is_repeatable(self):
        for kind in ("clone", "linked", "sep"):
            for point in self.POINTS:
                with self.subTest(kind=kind, point=point):
                    name = f"{kind}-{point}"
                    tree = self.build(kind, name)
                    lease = self.store.acquire("worktree", name, "A", (), 0,
                                               str(tree))

                    class Killed(BaseException):
                        pass

                    saved = {key: getattr(lease_store, key, None)
                             for key in ("_make_writable", "_unsaved")}
                    saved["_prune"] = lease_store.LeaseStore._prune_registration
                    saved["_finish"] = lease_store.LeaseStore._finish_close
                    saved["rename"] = lease_store.os.rename

                    def boom(*args, **kwargs):
                        raise Killed()

                    try:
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
                                    os.unlink(os.path.join(target, child))
                                boom()
                            lease_store.sweeper.apply = half
                        elif point == "before_release":
                            lease_store.LeaseStore._finish_close = boom
                        with self.assertRaises((Killed, ifc.InterfaceRefused)):
                            self.store.close_worktree(lease.lease_id, "A")
                    finally:
                        if saved["_make_writable"] is not None:
                            lease_store._make_writable = saved["_make_writable"]
                        if saved["_unsaved"] is not None:
                            lease_store._unsaved = saved["_unsaved"]
                        lease_store.LeaseStore._prune_registration = saved["_prune"]
                        lease_store.LeaseStore._finish_close = saved["_finish"]
                        lease_store.os.rename = saved["rename"]
                        lease_store.sweeper.apply = sweeper.apply
                    if not self.store.held(name):
                        continue
                    closed = self.store.close_worktree(lease.lease_id, "A")
                    self.assertEqual(closed.state, "released",
                                     f"{kind} killed {point}: the repeat needed "
                                     f"a discard")
                    self.assertFalse(tree.exists())


class Trash(CloseCase):
    """SF1 and SF2: the trash cannot be leased, and a remainder is finished."""

    def test_the_trash_folder_cannot_be_leased(self):
        trash = self.wt / ".trash"
        trash.mkdir()
        (trash / "x").mkdir()
        for folder in (str(trash), str(trash / "x")):
            with self.subTest(folder=folder):
                with self.assertRaises(ifc.InterfaceRefused) as caught:
                    self.store.acquire("worktree", "t", "A", (), 30, folder)
                self.assertEqual(caught.exception.code, ifc.LEASE_INVALID)

    def test_a_foreign_folder_in_the_trash_is_kept_and_reported(self):
        trash = self.wt / ".trash"
        (trash / "someone-elses").mkdir(parents=True)
        (trash / "someone-elses" / "keep").write_text("k", encoding="utf-8")
        report = self.store.sweep_trash()
        self.assertEqual(len(report), 1)
        self.assertEqual(report[0]["action"], "kept")
        self.assertTrue((trash / "someone-elses" / "keep").is_file())

    def test_a_link_in_the_trash_is_kept(self):
        outside = self.tmp / "victim"
        outside.mkdir()
        (outside / "keep").write_text("k", encoding="utf-8")
        trash = self.wt / ".trash"
        trash.mkdir()
        base.junction(trash / "link", outside)
        report = self.store.sweep_trash()
        self.assertEqual(report[0]["action"], "kept")
        self.assertTrue((outside / "keep").is_file())

    def test_sweep_trash_finishes_a_remainder(self):
        """SF1: an entry a killed close recorded is finished by the sweep."""
        tree = self.clone("lane-rem")
        lease = self.store.acquire("worktree", "lane-rem", "A", (), 30,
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
        self.addCleanup(lambda: [handle.close() for handle in handles])
        for handle in handles:
            handle.close()
        report = self.store.sweep_trash()
        self.assertEqual([row["action"] for row in report], ["removed"])
        self.assertFalse(any((self.wt / ".trash").iterdir()))


if __name__ == "__main__":
    unittest.main()
