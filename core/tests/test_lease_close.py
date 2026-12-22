#!/usr/bin/env python3
"""The worktree close: a close never deletes (A), the sweep does (B), a closed
list of shapes and a discard (C, D).

Every fixture is a repository this test creates under its own temporary root and
then copies (a copy is far cheaper than a clone on a loaded machine); nothing
here touches a real checkout.
"""
import os
import shutil
import stat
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

GIT = shutil.which("git")


def git(*args, cwd=None):
    return subprocess.run(
        [GIT or "git", "-c", "user.name=t", "-c", "user.email=t@t",
         "-c", "core.hooksPath=" + os.devnull, "-c", "commit.gpgsign=false",
         "-c", "core.autocrlf=false", "-c", "protocol.file.allow=always",
         *args],
        cwd=str(cwd) if cwd else None, capture_output=True, text=True,
        encoding="utf-8", errors="replace", timeout=180)


def junction(link, target):
    import _winapi
    _winapi.CreateJunction(str(target), str(link))


_TEMPLATE = {}


def template():
    """One prepared repository for the whole file; a copy per test.

    A copy is far cheaper than a clone, and one template for every class keeps
    the file short on a loaded machine.
    """
    if not _TEMPLATE:
        if GIT is None:
            raise unittest.SkipTest("git is not on PATH")
        shared = Path(tempfile.mkdtemp(prefix="close-template-"))
        bare = shared / "bare.git"
        git("init", "-q", "--bare", "-b", "main", str(bare), cwd=shared)
        seed = shared / "seed"
        git("clone", "-q", str(bare), str(seed), cwd=shared)
        (seed / "f.txt").write_text("one", encoding="utf-8")
        (seed / ".gitignore").write_text("ign/\n.env\nbuild/\n",
                                         encoding="utf-8")
        git("checkout", "-qb", "main", cwd=seed)
        git("add", ".", cwd=seed)
        git("commit", "-qm", "one", cwd=seed)
        git("push", "-q", "-u", "origin", "main", cwd=seed)
        _TEMPLATE.update(shared=shared, bare=bare, seed=seed)
    return _TEMPLATE


def tearDownModule():
    shutil.rmtree(str(_TEMPLATE.get("shared", "")), ignore_errors=True)


class CloseCase(base.LeaseCase):
    """A copy of the shared template per test."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.shared = template()["shared"]
        cls.bare = template()["bare"]
        cls.seed = template()["seed"]

    def setUp(self):
        super().setUp()
        self.n = 0

    def clone(self, name=None, parent=None):
        """A copy of the template: the same repository, its remote and its refs."""
        self.n += 1
        path = (parent or self.wt) / (name or "lane%d" % self.n)
        path.parent.mkdir(parents=True, exist_ok=True)
        shutil.copytree(str(self.seed), str(path))
        return path

    def empty(self, name):
        """A folder a close passes with no git work at all (C1)."""
        path = self.wt / name
        path.mkdir(parents=True, exist_ok=True)
        return path

    def commit(self, repo, text="c", name="f.txt"):
        (repo / name).write_text(text, encoding="utf-8")
        git("add", "-A", cwd=repo)
        return git("commit", "-qm", text, cwd=repo).returncode

    def close_of(self, tree, name="lane", **kwargs):
        lease = self.store.acquire("worktree", name, "A", (), 300, str(tree))
        return self.store.close_worktree(lease.lease_id, "A", **kwargs)

    def lease(self, tree, name="lane", ttl=300):
        return self.store.acquire("worktree", name, "A", (), ttl, str(tree))


class Shapes(CloseCase):
    """C: what passes without a discard (the w1 cases)."""

    def setUp(self):
        super().setUp()
        self.template = self.seed

    def test_a_clean_clone_closes_and_nothing_is_deleted(self):
        tree = self.clone("clean")
        closed = self.close_of(tree)
        self.assertEqual(closed.state, "released")
        self.assertFalse(tree.exists(), "the folder moved into the trash")
        trash = Path(lease_store.LeaseStore._closing_of(closed.note))
        self.assertTrue(trash.is_dir(), "a close never deletes; the trash holds it")
        self.assertTrue((trash / "f.txt").is_file())

    def test_an_assume_unchanged_edit_refuses(self):
        tree = self.clone("assume")
        git("update-index", "--assume-unchanged", "f.txt", cwd=tree)
        (tree / "f.txt").write_text("PRECIOUS", encoding="utf-8")
        error = self.refuse(ifc.LEASE_UNSAVED, self.close_of, tree)
        self.assertIn("HEAD", error.detail)
        self.assertTrue((tree / "f.txt").is_file())

    def test_a_skip_worktree_edit_refuses(self):
        tree = self.clone("skip")
        git("update-index", "--skip-worktree", "f.txt", cwd=tree)
        (tree / "f.txt").write_text("PRECIOUS", encoding="utf-8")
        self.refuse(ifc.LEASE_UNSAVED, self.close_of, tree)

    def test_a_bare_repository_inside_refuses(self):
        tree = self.wt / "lanebare"
        tree.mkdir()
        shutil.copytree(str(self.bare), str(tree / "x.git"))
        error = self.refuse(ifc.LEASE_UNSAVED, self.close_of, tree)
        self.assertIn("bare", error.detail)

    def test_a_core_worktree_pointing_elsewhere_refuses(self):
        tree = self.clone("wtcfg")
        elsewhere = self.tmp / "elsewhere"
        elsewhere.mkdir()
        git("config", "core.worktree", str(elsewhere), cwd=tree)
        (tree / "f.txt").write_text("PRECIOUS", encoding="utf-8")
        error = self.refuse(ifc.LEASE_UNSAVED, self.close_of, tree)
        self.assertIn("core.worktree", error.detail)

    def test_a_stash_and_a_tag_refuse(self):
        stash = self.clone("stash")
        (stash / "f.txt").write_text("x", encoding="utf-8")
        git("stash", cwd=stash)
        self.refuse(ifc.LEASE_UNSAVED, self.close_of, stash, name="stash")
        tag = self.clone("tag")
        git("checkout", "-q", "--detach", cwd=tag)
        self.assertEqual(self.commit(tag, "t"), 0)
        git("tag", "k", cwd=tag)
        git("checkout", "-q", "main", cwd=tag)
        self.refuse(ifc.LEASE_UNSAVED, self.close_of, tag, name="tagged")

    def test_a_detached_head_inside_refuses(self):
        tree = self.clone("det")
        git("checkout", "-q", "--detach", cwd=tree)
        self.assertEqual(self.commit(tree, "t"), 0)
        self.refuse(ifc.LEASE_UNSAVED, self.close_of, tree)

    def test_a_reflog_only_commit_passes(self):
        tree = self.clone("reflog")
        self.assertEqual(self.commit(tree, "t"), 0)
        git("reset", "-q", "--hard", "origin/main", cwd=tree)
        self.assertEqual(self.close_of(tree).state, "released")

    def test_a_file_belonging_to_no_repository_refuses(self):
        tree = self.wt / "loose"
        tree.mkdir()
        (tree / "notes.md").write_text("PRECIOUS", encoding="utf-8")
        shutil.copytree(str(self.seed), str(tree / "repo"))
        error = self.refuse(ifc.LEASE_UNSAVED, self.close_of, tree)
        self.assertIn("belongs to no repository", error.detail)
        self.assertTrue((tree / "notes.md").is_file())

    def test_an_ignored_repository_is_walked_and_named(self):
        tree = self.clone("ignrepo")
        (tree / "ign").mkdir()
        shutil.copytree(str(self.seed), str(tree / "ign" / "r"))
        closed = self.close_of(tree)
        self.assertEqual(closed.state, "released")
        note = __import__("json").loads(closed.note)
        self.assertGreaterEqual(note["ignored"]["count"], 1)
        self.assertTrue(any("ign" in name for name in note["ignored"]["named"]))

    def test_a_corrupt_head_refuses_and_a_discard_works(self):
        tree = self.clone("corrupt")
        (tree / ".git" / "HEAD").write_text("", encoding="utf-8")
        (tree / "n.txt").write_text("x", encoding="utf-8")
        lease = self.lease(tree)
        self.refuse(ifc.LEASE_UNSAVED, self.store.close_worktree,
                    lease.lease_id, "A")
        closed = self.store.close_worktree(lease.lease_id, "A",
                                           reason="the fixture is rebuilt",
                                           discard_unsaved=True)
        self.assertEqual(closed.state, "released")
        self.assertIn("discarded unsaved work", closed.release_reason)
        self.assertFalse(tree.exists())


class Nested(CloseCase):
    """The normal shape, wt\\lane\\repo, in both of its forms."""

    def test_a_clean_clone_at_lane_repo_closes(self):
        tree = self.wt / "lane"
        tree.mkdir()
        shutil.copytree(str(self.seed), str(tree / "repo"))
        self.assertEqual(self.close_of(tree).state, "released")
        self.assertFalse(tree.exists())

    def test_an_edit_at_lane_repo_refuses(self):
        tree = self.wt / "lane2"
        tree.mkdir()
        shutil.copytree(str(self.seed), str(tree / "repo"))
        (tree / "repo" / "f.txt").write_text("PRECIOUS", encoding="utf-8")
        self.refuse(ifc.LEASE_UNSAVED, self.close_of, tree)
        self.assertTrue((tree / "repo" / "f.txt").is_file())

    def test_a_clean_separate_git_dir_closes(self):
        tree = self.wt / "sep"
        shutil.copytree(str(self.seed), str(tree))
        gitdir = self.tmp / "gitdirs" / "sep.git"
        gitdir.parent.mkdir(parents=True, exist_ok=True)
        shutil.move(str(tree / ".git"), str(gitdir))
        (tree / ".git").write_text("gitdir: " + str(gitdir) + "\n",
                                   encoding="utf-8")
        git("config", "core.worktree", str(tree), cwd=tree)
        self.assertEqual(self.close_of(tree).state, "released")

    def test_a_separate_git_dir_with_an_edit_outside_refuses(self):
        tree = self.wt / "sep2"
        shutil.copytree(str(self.seed), str(tree))
        gitdir = self.tmp / "gitdirs" / "sep2.git"
        gitdir.parent.mkdir(parents=True, exist_ok=True)
        shutil.move(str(tree / ".git"), str(gitdir))
        (tree / ".git").write_text("gitdir: " + str(gitdir) + "\n",
                                   encoding="utf-8")
        git("config", "core.worktree", str(tree), cwd=tree)
        (tree / "f.txt").write_text("PRECIOUS", encoding="utf-8")
        self.refuse(ifc.LEASE_UNSAVED, self.close_of, tree)


class Execution(CloseCase):
    """C2/C3: a shape the store does not know is refused, and nothing runs."""

    def test_a_filter_in_the_config_refuses(self):
        tree = self.clone("filter")
        mark = self.tmp / "filter-ran"
        git("config", "filter.x.clean", "touch '" + mark.as_posix() + "'; cat",
            cwd=tree)
        (tree / ".git" / "info" / "attributes").write_text("* filter=x\n",
                                                           encoding="utf-8")
        os.utime(tree / "f.txt", (1, 1))
        error = self.refuse(ifc.LEASE_UNSAVED, self.close_of, tree)
        self.assertIn("filter", error.detail.lower())
        self.assertFalse(mark.exists(), "a filter ran")

    def test_an_include_refuses(self):
        tree = self.clone("include")
        (tree / ".git" / "inc").write_text("[filter \"x\"]\n clean = cat\n",
                                           encoding="utf-8")
        git("config", "include.path", "inc", cwd=tree)
        error = self.refuse(ifc.LEASE_UNSAVED, self.close_of, tree)
        self.assertIn("include", error.detail.lower())

    def test_config_worktree_refuses(self):
        tree = self.clone("wtconfig")
        git("config", "extensions.worktreeConfig", "true", cwd=tree)
        (tree / ".git" / "config.worktree").write_text("[core]\n\tbare = false\n",
                                                       encoding="utf-8")
        error = self.refuse(ifc.LEASE_UNSAVED, self.close_of, tree)
        self.assertIn("config.worktree", error.detail)

    def test_a_linked_worktree_is_not_a_known_shape(self):
        main = self.tmp / "main"
        shutil.copytree(str(self.seed), str(main))
        tree = self.wt / "linked"
        git("worktree", "add", "-q", "-b", "lk", str(tree), cwd=main)
        error = self.refuse(ifc.LEASE_UNSAVED, self.close_of, tree)
        self.assertIn("linked worktree", error.detail)
        self.assertTrue((tree / "f.txt").is_file())

    def test_a_gitlink_without_a_modules_folder_refuses(self):
        tree = self.clone("rawlink")
        head = git("rev-parse", "HEAD", cwd=tree).stdout.strip()
        git("update-index", "--add", "--cacheinfo", "160000,%s,m" % head,
            cwd=tree)
        self.assertFalse((tree / ".gitmodules").exists())
        error = self.refuse(ifc.LEASE_UNSAVED, self.close_of, tree)
        self.assertIn("submodule", error.detail.lower())

    def test_a_gitlink_refuses(self):
        tree = self.clone("super")
        git("submodule", "add", "-q", str(self.bare), "m", cwd=tree)
        git("commit", "-qm", "sub", cwd=tree)
        error = self.refuse(ifc.LEASE_UNSAVED, self.close_of, tree)
        self.assertIn("submodule", error.detail.lower())

    def test_an_operation_in_progress_refuses(self):
        tree = self.clone("merge")
        (tree / ".git" / "MERGE_HEAD").write_text("0" * 40 + "\n",
                                                  encoding="utf-8")
        error = self.refuse(ifc.LEASE_UNSAVED, self.close_of, tree)
        self.assertIn("MERGE", error.detail.upper())


class Trash(CloseCase):
    """A and B: the close never deletes; the sweep deletes after the limit."""

    def test_a_close_moves_and_records_a_json_note(self):
        tree = self.empty("json")
        closed = self.close_of(tree)
        note = __import__("json").loads(closed.note)
        self.assertIn("closing", note)
        self.assertIn(".trash", note["closing"]["trash"])
        self.assertTrue(Path(note["closing"]["trash"]).is_dir())

    def test_the_trash_cannot_be_leased(self):
        trash = self.wt / ".trash"
        (trash / "x").mkdir(parents=True)
        for folder in (str(trash), str(trash / "x")):
            with self.subTest(folder=folder):
                with self.assertRaises(ifc.InterfaceRefused) as caught:
                    self.store.acquire("worktree", "t", "A", (), 30, folder)
                self.assertEqual(caught.exception.code, ifc.LEASE_INVALID)

    def test_a_young_entry_is_kept(self):
        tree = self.empty("young")
        closed = self.close_of(tree)
        entry = Path(__import__("json").loads(closed.note)["closing"]["trash"])
        report = self.store.sweep_trash(older_than_days=14)
        row = [one for one in report if one["path"] == str(entry)][0]
        self.assertEqual(row["action"], "kept")
        self.assertIn("younger", row["detail"])
        self.assertTrue(entry.is_dir())

    def test_an_old_entry_of_a_released_lease_is_removed(self):
        tree = self.clone("old")
        (tree / "ign").mkdir()
        (tree / "ign" / "readonly.txt").write_text("r", encoding="utf-8")
        os.chmod(str(tree / "ign" / "readonly.txt"), stat.S_IREAD)
        closed = self.close_of(tree)
        entry = Path(__import__("json").loads(closed.note)["closing"]["trash"])
        old = time.time() - 15 * 86400
        os.utime(sweeper.extended_path(entry), (old, old))
        report = self.store.sweep_trash(older_than_days=14)
        row = [one for one in report if one["path"] == str(entry)][0]
        self.assertEqual(row["action"], "removed")
        self.assertFalse(entry.exists())

    def test_a_held_leases_entry_is_kept(self):
        tree = self.clone("held")
        lease = self.lease(tree)
        self.store._conn.execute(
            "UPDATE leases SET note=? WHERE id=?",
            (__import__("json").dumps({"closing": {"trash": str(self.wt / ".trash" / (lease.lease_id + "-x"))}}),
             lease.lease_id))
        (self.wt / ".trash").mkdir(exist_ok=True)
        entry = self.wt / ".trash" / (lease.lease_id + "-x")
        entry.mkdir()
        old = time.time() - 30 * 86400
        os.utime(sweeper.extended_path(entry), (old, old))
        report = self.store.sweep_trash(older_than_days=14)
        row = [one for one in report if one["path"] == str(entry)][0]
        self.assertEqual(row["action"], "kept")
        self.assertIn("released", row["detail"])

    def test_a_foreign_folder_or_a_link_is_kept(self):
        trash = self.wt / ".trash"
        (trash / "someone-elses").mkdir(parents=True)
        outside = self.tmp / "victim"
        outside.mkdir()
        (outside / "keep").write_text("k", encoding="utf-8")
        junction(trash / "link", outside)
        old = time.time() - 30 * 86400
        os.utime(sweeper.extended_path(trash / "someone-elses"), (old, old))
        report = {Path(row["path"]).name: row for row in self.store.sweep_trash()}
        self.assertEqual(report["someone-elses"]["action"], "kept")
        self.assertEqual(report["link"]["action"], "kept")
        self.assertTrue((outside / "keep").is_file())

    def test_a_limit_below_one_day_is_refused(self):
        with self.assertRaises(ifc.InterfaceRefused) as caught:
            self.store.sweep_trash(older_than_days=0)
        self.assertEqual(caught.exception.code, ifc.LEASE_INVALID)

    def test_a_lease_reclaimed_while_closing_is_still_swept(self):
        tree = self.empty("lead")
        lease = self.lease(tree, ttl=0)
        entry = self.wt / ".trash" / (lease.lease_id + "-y")
        entry.parent.mkdir(parents=True)
        shutil.move(str(tree), str(entry))
        self.store._conn.execute(
            "UPDATE leases SET note=? WHERE id=?",
            (__import__("json").dumps({"closing": {"trash": str(entry)}}),
             lease.lease_id))
        self.store.reclaim(lease.lease_id, ())
        old = time.time() - 15 * 86400
        os.utime(sweeper.extended_path(entry), (old, old))
        report = {row["path"]: row for row in self.store.sweep_trash()}
        self.assertEqual(report[str(entry)]["action"], "removed")
        self.assertFalse(entry.exists())


    def test_an_entry_whose_name_does_not_match_is_kept(self):
        tree = self.empty("named")
        lease = self.lease(tree, ttl=0)
        moved = self.wt / ".trash" / "other-name"
        moved.mkdir(parents=True)
        self.store._conn.execute(
            "UPDATE leases SET note=? WHERE id=?",
            (__import__("json").dumps({"closing": {"trash": str(moved)}}),
             lease.lease_id))
        self.store.release_overdue(lease.lease_id, "lead-1", "stale", ())
        old = time.time() - 30 * 86400
        os.utime(sweeper.extended_path(moved), (old, old))
        report = {row["path"]: row for row in self.store.sweep_trash()}
        self.assertEqual(report[str(moved)]["action"], "kept")
        self.assertIn("name", report[str(moved)]["detail"])
        self.assertTrue(moved.is_dir())


class Race(CloseCase):
    """The transaction rechecks every fact the write depends on (A, N3)."""

    def test_a_close_loses_the_lease_before_the_move(self):
        tree = self.empty("stale")
        lease = self.lease(tree, ttl=0)
        real = lease_store._ruling

        def race(*args, **kwargs):
            answer = real(*args, **kwargs)
            self.store.release_overdue(lease.lease_id, "lead-1", "stale", ())
            self.store.acquire("worktree", "next", "B", (), 300, str(tree))
            return answer

        lease_store._ruling = race
        try:
            self.refuse(ifc.LEASE_NOT_HELD, self.store.close_worktree,
                        lease.lease_id, "A")
        finally:
            lease_store._ruling = real
        self.assertTrue(tree.exists(), "the next holder's tree is intact")
        self.assertEqual([one.owner_id for one in self.store.held("next")],
                         ["B"])

    def test_a_link_planted_after_the_lease_refuses(self):
        tree = self.empty("planted")
        lease = self.lease(tree)
        real = self.wt / "real"
        real.mkdir()
        (real / "keep").write_text("k", encoding="utf-8")
        tree.rmdir()
        junction(tree, real)
        self.refuse(ifc.LEASE_INVALID, self.store.close_worktree,
                    lease.lease_id, "A")
        self.assertTrue((real / "keep").is_file(), "a link was followed")
        self.assertTrue(os.path.lexists(str(tree)), "the link was moved")

    def test_a_close_refuses_while_a_child_lease_holds(self):
        tree = self.empty("parent")
        child = tree / "child"
        child.mkdir()
        lease = self.lease(tree)
        self.store.acquire("suite", "s1", "A", (), 300, str(child))
        self.refuse(ifc.LEASE_HELD, self.store.close_worktree,
                    lease.lease_id, "A")
        self.assertTrue(child.exists())

    def test_a_discard_needs_a_reason(self):
        tree = self.empty("noreason")
        lease = self.lease(tree)
        self.refuse(ifc.ARGUMENT_MISSING, self.store.close_worktree,
                    lease.lease_id, "A", discard_unsaved=True)
        self.assertTrue(tree.exists())


class Stop(BaseException):
    """A stop in the middle of a close."""


class Kill(CloseCase):
    """Kill points: before the rename, between rename and commit, after commit."""

    def test_a_stop_before_the_rename_leaves_everything(self):
        tree = self.empty("k1")
        lease = self.lease(tree)
        real = lease_store.os.rename

        def boom(*args, **kwargs):
            raise Stop()

        lease_store.os.rename = boom
        try:
            with self.assertRaises(Stop):
                self.store.close_worktree(lease.lease_id, "A")
        finally:
            lease_store.os.rename = real
        self.assertTrue(tree.exists())
        self.assertEqual([one.lease_id for one in self.store.held("lane")],
                         [lease.lease_id])
        self.assertEqual(self.store.close_worktree(lease.lease_id,
                                                   "A").state, "released")

    def test_a_failed_commit_moves_the_folder_back(self):
        tree = self.empty("k2")
        lease = self.lease(tree)
        real = lease_store.LeaseStore._note_json

        def boom(*args, **kwargs):
            raise Stop()

        lease_store.LeaseStore._note_json = staticmethod(boom)
        try:
            with self.assertRaises(Stop):
                self.store.close_worktree(lease.lease_id, "A")
        finally:
            lease_store.LeaseStore._note_json = staticmethod(real)
        self.assertTrue(tree.exists(), "the folder was moved back")
        self.assertEqual([one.lease_id for one in self.store.held("lane")],
                         [lease.lease_id], "the lease is still held")
        closed = self.store.close_worktree(lease.lease_id, "A")
        self.assertEqual(closed.state, "released")
        self.assertIsNotNone(lease_store.LeaseStore._closing_of(closed.note))
        self.assertEqual(os.listdir(str(self.wt / ".trash")),
                         [Path(lease_store.LeaseStore._closing_of(
                             closed.note)).name])

    def test_a_real_kill_between_rename_and_commit_is_repeatable(self):
        tree = self.empty("k3")
        lease = self.lease(tree)
        script = self.tmp / "stopper.py"
        script.write_text(
            "import os, sys, time\n"
            f"sys.path.insert(0, r'{ROOT / 'core'}')\n"
            "import lease_store\n"
            f"os.environ.update(BVH_ROOT=r'{self.root}', "
            f"BVH_PATH_HARNESS_ROOT=r'{self.root}', BVH_PATH_WT=r'{self.wt}')\n"
            "def hang(*args, **kwargs):\n"
            "    print('moved', flush=True)\n"
            "    time.sleep(120)\n"
            "lease_store.LeaseStore._note_json = staticmethod(hang)\n"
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
        self.assertFalse(tree.exists())
        self.assertEqual([one.lease_id for one in self.store.held("lane")],
                         [lease.lease_id])
        closed = self.store.close_worktree(lease.lease_id, "A")
        self.assertEqual(closed.state, "released")


if __name__ == "__main__":
    unittest.main()
