#!/usr/bin/env python3
"""The worktree close: a close never deletes (A), the sweep does (B), git only in
a view of our own, and a sidecar per trash entry.

Every fixture is a repository this test creates under its own temporary root and
then copies (a copy is far cheaper than a clone on a loaded machine); nothing
here touches a real checkout.
"""
import json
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
OLD = "2026-11-01T00:00:00Z"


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


def long(path):
    return "\\\\?\\" + str(path)


_TEMPLATE = {}


def template():
    """One prepared repository for the whole file; a copy per test."""
    if not _TEMPLATE:
        if GIT is None:
            raise unittest.SkipTest("git is not on PATH")
        shared = Path(tempfile.mkdtemp(prefix="close-template-"))
        empty = shared / "empty-template"
        empty.mkdir()
        bare = shared / "bare.git"
        git("init", "-q", "--bare", "--template=" + str(empty), "-b", "main",
            str(bare), cwd=shared)
        seed = shared / "seed"
        git("clone", "-q", "--template=" + str(empty), str(bare), str(seed),
            cwd=shared)
        (seed / "f.txt").write_text("one\n", encoding="utf-8")
        (seed / ".gitignore").write_text("ign/\n.env\n", encoding="utf-8")
        git("checkout", "-qb", "main", cwd=seed)
        git("add", ".", cwd=seed)
        git("commit", "-qm", "one", cwd=seed)
        git("push", "-q", "-u", "origin", "main", cwd=seed)
        _TEMPLATE.update(shared=shared, bare=bare, seed=seed)
    return _TEMPLATE


def tearDownModule():
    shutil.rmtree(str(_TEMPLATE.get("shared", "")), ignore_errors=True)


class CloseCase(base.LeaseCase):
    """A copy of the shared template per test, and the close's own helpers."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.shared = template()["shared"]
        cls.bare = template()["bare"]
        cls.seed = template()["seed"]

    def setUp(self):
        super().setUp()
        self.n = 0
        self.marks = self.tmp / "marks"
        self.marks.mkdir()

    def clone(self, name=None, parent=None):
        self.n += 1
        path = (parent or self.wt) / (name or "lane%d" % self.n)
        path.parent.mkdir(parents=True, exist_ok=True)
        shutil.copytree(str(self.seed), str(path))
        return path

    def central(self, tree, name=None):
        """The central layout: git data outside, a .git file naming it."""
        gd = self.tmp / "gitdirs" / ((name or tree.name) + ".git")
        gd.parent.mkdir(parents=True, exist_ok=True)
        shutil.move(str(tree / ".git"), str(gd))
        (tree / ".git").write_text("gitdir: %s\n" % gd.as_posix(),
                                   encoding="utf-8")
        return gd

    def separate(self, name):
        gd = self.tmp / "gitdirs" / (name + ".git")
        gd.parent.mkdir(parents=True, exist_ok=True)
        tree = self.wt / name
        git("clone", "-q", "--separate-git-dir", str(gd), str(self.bare),
            str(tree))
        return tree

    def empty(self, name):
        path = self.wt / name
        path.mkdir(parents=True, exist_ok=True)
        return path

    def commit(self, repo, text="c", name="f.txt"):
        (repo / name).write_text(text, encoding="utf-8")
        git("add", "-A", cwd=repo)
        return git("commit", "-qm", text, cwd=repo).returncode

    def config(self, tree, text, gitdir=None):
        with ((Path(gitdir) if gitdir else Path(tree) / ".git") / "config").open(
                "a", encoding="utf-8", newline="") as handle:
            handle.write(text)

    def command(self, name):
        return 'sh -c "echo x >> %s; cat"' % (self.marks / name).as_posix()

    def lease(self, tree, name="lane", ttl=300, owner="A"):
        return self.store.acquire("worktree", name, owner, (), ttl, str(tree))

    def close(self, tree, name="lane", **kwargs):
        return self.store.close_worktree(self.lease(tree, name).lease_id, "A",
                                         **kwargs)

    def closes(self, tree, name="lane", **kwargs):
        got = self.close(tree, name, **kwargs)
        self.assertEqual(got.state, "released")
        return got

    def refuses(self, tree, name="lane", **kwargs):
        lease = self.lease(tree, name)
        return self.refuse(ifc.LEASE_UNSAVED, self.store.close_worktree,
                           lease.lease_id, "A", **kwargs)

    def entry_of(self, closed):
        """The one trash entry a close recorded for its lease."""
        return self.store._trash_entries(self.wt, closed.lease_id)[0]

    def side_of(self, closed):
        return lease_store.LeaseStore._sidecar_read(self.entry_of(closed))

    def sidecar(self, entry, lease_id, path):
        lease_store.LeaseStore._sidecar(entry).write_text(json.dumps({
            "lease": lease_id, "path": path, "at": OLD, "discarded": False,
            "reason": None, "ignored": {"count": 0, "named": []}}),
            encoding="utf-8")

    def age(self, entry, days=30):
        side = lease_store.LeaseStore._sidecar_read(entry)
        side["at"] = "2026-01-01T00:00:00Z"
        lease_store.LeaseStore._sidecar(entry).write_text(json.dumps(side),
                                                          encoding="utf-8")
        self.age_entry(entry, days)

    @staticmethod
    def age_entry(entry, days=30):
        old = time.time() - days * 86400
        os.utime(sweeper.extended_path(entry), (old, old))


class Proto(CloseCase):
    """The prototype's sixteen cases, as tests."""

    def test_a_clean_lf_clone_closes(self):
        self.closes(self.clone("lf"))

    def test_a_clean_clone_with_crlf_on_disk_closes(self):
        tree = self.clone("crlf")
        (tree / "f.txt").write_bytes(b"one\r\n")
        self.closes(tree)

    def test_a_clean_separate_git_dir_closes(self):
        self.closes(self.separate("sep"))

    def test_a_filter_in_the_config_never_runs_and_an_edit_refuses(self):
        tree = self.clone("filter")
        self.config(tree, '[user][filter "x"]\n clean = "%s"\n'
                    % self.command("filter"))
        (tree / "f.txt").write_text("edited", encoding="utf-8")
        error = self.refuses(tree)
        self.assertIn("not what HEAD holds", error.detail)
        self.assertFalse((self.marks / "filter").exists(), "a filter ran")

    def test_a_filter_in_the_config_with_a_clean_tree_closes(self):
        tree = self.clone("filterclean")
        self.config(tree, '[user][filter "x"]\n clean = "%s"\n'
                    % self.command("filter"))
        self.closes(tree)
        self.assertFalse((self.marks / "filter").exists(), "a filter ran")

    def test_a_commondir_is_not_read(self):
        tree = self.clone("commondir")
        other = self.tmp / "other.git"
        git("clone", "-q", "--bare", str(self.bare), str(other))
        self.config(tree, "", gitdir=other)
        self.config(tree, '[filter "x"]\n clean = "%s"\n'
                    % self.command("commondir"), gitdir=other)
        (tree / ".git" / "commondir").write_text(other.as_posix(),
                                                 encoding="utf-8")
        self.closes(tree)
        self.assertFalse((self.marks / "commondir").exists(), "a filter ran")

    def test_an_assume_unchanged_edit_refuses(self):
        tree = self.clone("assume")
        git("update-index", "--assume-unchanged", "f.txt", cwd=tree)
        (tree / "f.txt").write_text("PRECIOUS", encoding="utf-8")
        self.assertIn("assume-unchanged", self.refuses(tree).detail)

    def test_a_skip_worktree_edit_refuses(self):
        tree = self.clone("skip")
        git("update-index", "--skip-worktree", "f.txt", cwd=tree)
        (tree / "f.txt").write_text("PRECIOUS", encoding="utf-8")
        self.refuses(tree)

    def test_an_untracked_file_beyond_260_refuses(self):
        tree = self.clone("deep")
        deep = tree / ("e" * 120) / ("e" * 120) / ("e" * 60)
        os.makedirs(long(deep))
        (Path(long(deep)) / "P.txt").write_text("P", encoding="utf-8")
        self.refuses(tree)

    def test_an_untracked_file_beyond_260_refuses_with_longpaths_off(self):
        tree = self.clone("deep2")
        self.config(tree, "[core]\n\tlongpaths = false\n")
        deep = tree / ("e" * 120) / ("e" * 120) / ("e" * 60)
        os.makedirs(long(deep))
        (Path(long(deep)) / "P.txt").write_text("P", encoding="utf-8")
        self.refuses(tree)

    def test_an_ignored_file_force_added_refuses(self):
        tree = self.clone("forced")
        (tree / "ign").mkdir()
        (tree / "ign" / "P.txt").write_text("P", encoding="utf-8")
        git("add", "-f", "ign/P.txt", cwd=tree)
        self.assertIn("staged", self.refuses(tree).detail)

    def test_an_ignored_file_is_counted_and_named(self):
        tree = self.clone("ignored")
        (tree / "ign").mkdir()
        (tree / "ign" / "k.txt").write_text("k", encoding="utf-8")
        closed = self.closes(tree)
        self.assertGreaterEqual(self.side_of(closed)["ignored"]["count"], 1)

    def test_a_staged_edit_with_the_disk_at_head_refuses(self):
        tree = self.clone("staged")
        (tree / "f.txt").write_text("PRECIOUS", encoding="utf-8")
        git("add", "f.txt", cwd=tree)
        git("restore", "--source=HEAD", "--worktree", "f.txt", cwd=tree)
        self.assertIn("staged", self.refuses(tree).detail)

    def test_an_unpushed_commit_refuses(self):
        tree = self.clone("unpushed")
        (tree / "b.txt").write_text("b", encoding="utf-8")
        git("add", ".", cwd=tree)
        git("commit", "-qm", "b", cwd=tree)
        self.assertIn("no remote-tracking branch", self.refuses(tree).detail)

    def test_an_unpushed_commit_on_a_packed_branch_refuses(self):
        tree = self.clone("packed")
        (tree / "b.txt").write_text("b", encoding="utf-8")
        git("add", ".", cwd=tree)
        git("commit", "-qm", "b", cwd=tree)
        git("branch", "keep", "HEAD", cwd=tree)
        git("reset", "-q", "--hard", "origin/main", cwd=tree)
        git("pack-refs", "--all", cwd=tree)
        self.refuses(tree)

    def test_a_stash_refuses(self):
        tree = self.clone("stash")
        (tree / "f.txt").write_text("x", encoding="utf-8")
        git("stash", "-q", cwd=tree)
        self.refuses(tree)

    def test_a_tag_on_an_unpushed_blob_refuses(self):
        tree = self.clone("blobtag")
        blob = self.tmp / "blob"
        blob.write_text("P", encoding="utf-8")
        sha = git("hash-object", "-w", str(blob), cwd=tree).stdout.strip()
        git("tag", "keep", sha, cwd=tree)
        self.assertIn("not a commit", self.refuses(tree).detail)

    def test_a_detached_head_on_a_pushed_commit_closes(self):
        tree = self.clone("detached")
        git("checkout", "-q", "--detach", cwd=tree)
        self.closes(tree)

    def test_a_corrupt_head_refuses(self):
        tree = self.clone("corrupt")
        (tree / ".git" / "HEAD").write_text("garbage", encoding="utf-8")
        self.refuses(tree)

    def test_git_notes_that_are_unpushed_refuse(self):
        tree = self.clone("notes")
        git("notes", "add", "-m", "P", cwd=tree)
        self.refuses(tree)

    def test_content_only_through_a_replace_ref_refuses(self):
        tree = self.clone("replace")
        (tree / "f.txt").write_text("P", encoding="utf-8")
        git("add", ".", cwd=tree)
        written = git("write-tree", cwd=tree).stdout.strip()
        head = git("rev-parse", "HEAD^{tree}", cwd=tree).stdout.strip()
        git("replace", head, written, cwd=tree)
        self.refuses(tree)

    def test_a_case_only_rename_closes(self):
        tree = self.clone("case")
        (tree / "F2.txt").write_text("x", encoding="utf-8")
        git("add", ".", cwd=tree)
        git("commit", "-qm", "x", cwd=tree)
        git("push", "-q", "origin", "HEAD:case", cwd=tree)
        git("fetch", "-q", cwd=tree)
        os.rename(str(tree / "F2.txt"), str(tree / "f2.txt"))
        self.closes(tree)


class Lost(CloseCase):
    """x1: work that must not be lost, and honest shapes that must close."""

    def test_the_central_layout_at_the_top_closes(self):
        tree = self.clone("central")
        self.central(tree)
        self.closes(tree)

    def test_the_central_layout_at_lane_repo_closes(self):
        lane = self.wt / "lane"
        lane.mkdir()
        repo = self.clone("repo", parent=lane)
        self.central(repo, "repo")
        self.closes(lane, "lane")

    def test_untracked_names_windows_cannot_hold_refuse(self):
        for index, name in enumerate(("notes.", "notes ", "nul")):
            tree = self.clone("odd%d" % index)
            (Path(long(tree)) / name).write_text("P", encoding="utf-8")
            self.refuses(tree, "odd%d" % index)

    def test_a_force_added_ignored_file_refuses(self):
        tree = self.clone("force")
        (tree / "s.env").write_text("x", encoding="utf-8")
        (tree / "ign").mkdir()
        (tree / "ign" / "PRECIOUS.txt").write_text("P", encoding="utf-8")
        git("add", "-f", "ign/PRECIOUS.txt", cwd=tree)
        (tree / "s.env").unlink()
        self.refuses(tree)

    def test_a_link_inside_the_folder_refuses_and_is_never_followed(self):
        tree = self.clone("junction")
        target = self.tmp / "target"
        target.mkdir()
        (target / "keep.txt").write_text("k", encoding="utf-8")
        junction(tree / "jj", target)
        error = self.refuses(tree)
        self.assertIn("is a link inside the folder", error.detail)
        self.assertTrue((target / "keep.txt").is_file())

    def test_an_empty_git_folder_refuses(self):
        tree = self.empty("emptygit")
        (tree / ".git").mkdir()
        (tree / "w.txt").write_text("P", encoding="utf-8")
        self.refuses(tree)

    def test_an_ignored_inner_repository_with_a_broken_git_folder_refuses(self):
        tree = self.clone("outer")
        inner = tree / "ign" / "in"
        (inner / ".git").mkdir(parents=True)
        shutil.copyfile(str(tree / ".git" / "config"), str(inner / ".git" / "config"))
        (inner / "w.txt").write_text("P", encoding="utf-8")
        self.refuses(tree)

    def test_an_ignored_bare_repository_without_a_config_refuses(self):
        tree = self.clone("bareinside")
        (tree / "ign").mkdir()
        git("clone", "-q", "--bare", str(self.bare), str(tree / "ign" / "x.git"))
        os.remove(str(tree / "ign" / "x.git" / "config"))
        self.refuses(tree)

    def test_a_tracked_file_that_cannot_be_read_refuses(self):
        tree = self.clone("denied")
        (tree / "f.txt").write_text("P", encoding="utf-8")
        subprocess.run(["icacls", str(tree / "f.txt"), "/deny",
                        os.environ.get("USERNAME", "nobody") + ":(R)"],
                       capture_output=True)
        self.addCleanup(subprocess.run,
                        ["icacls", str(tree / "f.txt"), "/remove:d",
                         os.environ.get("USERNAME", "nobody")],
                        capture_output=True)
        self.refuses(tree)


class Execution(CloseCase):
    """x2: no repository code runs, whatever the lane's own git data says."""

    def hostile(self, name="hostile"):
        """One repository that carries every hostile config the reviewer used."""
        tree = self.clone(name)
        (tree / ".git" / "evil").write_text(
            '[filter "w"]\n clean = "%s"\n' % self.command("include"),
            encoding="utf-8")
        self.config(tree, (
            '[user][filter "x"]\n clean = "%s"\n'
            '[branch "a"] [filter "y"] clean = "%s"\n'
            '[branch "b"][include]\n path = evil\n'
            '[FILTER "z"]\n clean = "%s"\n'
            '[core] fsmonitor = "%s"\n[core] hooksPath = .git/hooks\n'
            '[remote "origin"] uploadpack = "%s"\n[remote "origin"]\n\tpromisor\n')
            % (self.command("one"), self.command("two"), self.command("three"),
               self.command("four"), self.command("five")))
        (tree / ".git" / "hooks").mkdir(exist_ok=True)
        for hook in ("post-index-change", "reference-transaction", "post-checkout"):
            (tree / ".git" / "hooks" / hook).write_text(
                "#!/bin/sh\ntouch '%s'\n" % (self.marks / "hook").as_posix(),
                encoding="utf-8")
        return tree

    def test_a_hostile_config_runs_nothing_and_an_edit_refuses(self):
        tree = self.hostile()
        (tree / "f.txt").write_text("edited", encoding="utf-8")
        self.refuses(tree)
        self.assertEqual(sorted(p.name for p in self.marks.iterdir()), [], "code ran")

    def test_a_hostile_config_with_a_clean_tree_closes(self):
        tree = self.hostile("hostileclean")
        self.closes(tree)
        self.assertEqual(sorted(p.name for p in self.marks.iterdir()), [],
                         "code ran")

    def test_a_promisor_and_an_inline_uploadpack_refuse(self):
        tree = self.clone("promisor")
        self.config(tree, '[remote "origin"] uploadpack = "%s"\n'
                    '[remote "origin"]\n\tpromisor\n' % self.command("lazy"))
        head = git("rev-parse", "HEAD^{tree}", cwd=tree).stdout.strip()
        loose = tree / ".git" / "objects" / head[:2] / head[2:]
        if loose.exists():
            os.chmod(str(loose), stat.S_IWRITE)
            os.remove(str(loose))
        self.refuses(tree)
        self.assertFalse((self.marks / "lazy").exists(), "a promisor ran")

    def test_inherited_git_variables_are_not_used(self):
        tree = self.clone("envvar")
        saved = {name: os.environ.get(name) for name in
                 ("GIT_DIR", "GIT_WORK_TREE", "GIT_CONFIG_COUNT",
                  "GIT_CONFIG_KEY_0", "GIT_CONFIG_VALUE_0")}
        os.environ.update(GIT_DIR=str(self.seed / ".git"),
                          GIT_WORK_TREE=str(self.seed),
                          GIT_CONFIG_COUNT="1",
                          GIT_CONFIG_KEY_0="core.fsmonitor",
                          GIT_CONFIG_VALUE_0=self.command("fsmenv"))
        self.addCleanup(self.restore, saved)
        self.closes(tree)
        self.assertFalse((self.marks / "fsmenv").exists(),
                         "an inherited GIT_CONFIG_* reached git")

    @staticmethod
    def restore(saved):
        for name, value in saved.items():
            if value is None:
                os.environ.pop(name, None)
            else:
                os.environ[name] = value

    def test_a_git_script_in_the_current_folder_is_never_run(self):
        folder = self.tmp / "cwd"
        folder.mkdir()
        (folder / "git.bat").write_text("@echo x>\"%s\"\r\n@exit /b 1\r\n"
                                        % (self.marks / "cwdgit"), encoding="utf-8")
        here = os.getcwd()
        os.chdir(str(folder))
        self.addCleanup(os.chdir, here)
        tree = self.clone("cwdgit")
        self.closes(tree)
        self.assertFalse((self.marks / "cwdgit").exists(), "git.bat ran")


class Trash(CloseCase):
    """x3: the sidecar decides the sweep, never a folder's own mtime."""

    def test_a_forty_day_old_folder_is_not_swept_right_after_its_close(self):
        tree = self.clone("aged")
        (tree / "f.txt").write_text("PRECIOUS", encoding="utf-8")
        past = time.time() - 40 * 86400
        os.utime(sweeper.extended_path(tree), (past, past))
        closed = self.closes(tree, reason="r", discard_unsaved=True)
        entry = self.entry_of(closed)
        report = {row["path"]: row for row in self.store.sweep_trash()}
        self.assertEqual(report[str(entry)]["action"], "kept")
        self.assertIn("closed less than", report[str(entry)]["detail"])

    def test_an_old_sidecar_is_swept(self):
        tree = self.empty("old")
        closed = self.closes(tree)
        entry = self.entry_of(closed)
        self.age(entry)
        report = {row["path"]: row for row in self.store.sweep_trash()}
        self.assertEqual(report[str(entry)]["action"], "removed")
        self.assertFalse(entry.exists())
        self.assertFalse(lease_store.LeaseStore._sidecar(entry).exists())

    def test_days_below_one_and_infinity_are_refused(self):
        for value in (0, -1, 0.9, None, float("inf"), float("nan")):
            with self.subTest(value=value):
                self.refuse(ifc.LEASE_INVALID, self.store.sweep_trash,
                            older_than_days=value)

    def test_days_between_one_and_fourteen_is_allowed(self):
        for value in (1, 1.5, "14", True):
            with self.subTest(value=value):
                self.assertEqual(self.store.sweep_trash(older_than_days=value), [])

    def test_a_missing_or_unreadable_sidecar_is_kept(self):
        tree = self.empty("noside")
        closed = self.closes(tree)
        entry = self.entry_of(closed)
        side = lease_store.LeaseStore._sidecar(entry)
        side.unlink()
        self.age_entry(entry)
        report = {row["path"]: row for row in self.store.sweep_trash()}
        self.assertEqual(report[str(entry)]["action"], "kept")
        self.assertIn("no sidecar", report[str(entry)]["detail"])
        side.write_text("not json", encoding="utf-8")
        report = {row["path"]: row for row in self.store.sweep_trash()}
        self.assertEqual(report[str(entry)]["action"], "kept")
        self.assertTrue(entry.is_dir())

    def test_an_entry_of_a_held_lease_is_kept(self):
        tree = self.empty("held")
        lease = self.lease(tree)
        entry = self.wt / ".trash" / (lease.lease_id + "-x")
        entry.mkdir(parents=True)
        self.sidecar(entry, lease.lease_id, str(tree))
        self.age_entry(entry)
        report = {row["path"]: row for row in self.store.sweep_trash()}
        self.assertEqual(report[str(entry)]["action"], "kept")
        self.assertIn("released or reclaimed", report[str(entry)]["detail"])

    def test_an_entry_whose_name_does_not_belong_is_kept(self):
        tree = self.empty("named")
        lease = self.lease(tree, ttl=0)
        self.store.release_overdue(lease.lease_id, "lead-1", "stale", ())
        wrong = self.wt / ".trash" / "not-a-lease"
        wrong.mkdir(parents=True)
        self.sidecar(wrong, lease.lease_id, str(wrong))
        self.age_entry(wrong)
        report = {row["path"]: row for row in self.store.sweep_trash()}
        self.assertEqual(report[str(wrong)]["action"], "kept")
        self.assertIn("name", report[str(wrong)]["detail"])

    def test_a_link_or_a_swapped_entry_is_kept(self):
        tree = self.empty("linked")
        closed = self.closes(tree)
        entry = self.entry_of(closed)
        self.age(entry)
        target = self.tmp / "victim"
        target.mkdir()
        (target / "keep.txt").write_text("k", encoding="utf-8")
        other = self.lease(self.empty("other"), name="other", ttl=0)
        self.store.release_overdue(other.lease_id, "lead-1", "x", ())
        leaning = self.wt / ".trash" / (other.lease_id + "-link")
        junction(leaning, target)
        self.sidecar(leaning, other.lease_id, str(target))
        self.age_entry(leaning)
        report = {row["path"]: row for row in self.store.sweep_trash()}
        self.assertEqual(report[str(leaning)]["action"], "kept")
        self.assertIn("link", report[str(leaning)]["detail"])
        self.assertTrue((target / "keep.txt").is_file())

    def test_a_trash_that_is_a_junction_is_refused_by_close_and_sweep(self):
        real = self.wt / ".trash"
        real.mkdir()
        moved = self.tmp / "trash-real"
        os.rename(str(real), str(moved))
        target = self.tmp / "foreign"
        target.mkdir()
        (target / "x.txt").write_text("x", encoding="utf-8")
        junction(real, target)
        tree = self.empty("trashlink")
        lease = self.lease(tree)
        self.refuse(ifc.LEASE_INVALID, self.store.close_worktree,
                    lease.lease_id, "A")
        self.refuse(ifc.LEASE_INVALID, self.store.sweep_trash)
        self.assertEqual(sorted(p.name for p in target.iterdir()), ["x.txt"])

    def test_a_junction_inside_an_old_entry_is_never_followed(self):
        tree = self.empty("inside")
        closed = self.closes(tree)
        entry = self.entry_of(closed)
        target = self.tmp / "outside"
        target.mkdir()
        (target / "keep.txt").write_text("k", encoding="utf-8")
        junction(entry / "j", target)
        self.age(entry)
        report = {row["path"]: row for row in self.store.sweep_trash()}
        self.assertEqual(report[str(entry)]["action"], "removed")
        self.assertTrue((target / "keep.txt").is_file(), "a junction was followed")

    def test_four_closers_leave_one_entry(self):
        import threading
        tree = self.empty("many")
        lease = self.lease(tree)
        seen = []

        def run():
            store = lease_store.LeaseStore(self.db)
            try:
                seen.append(store.close_worktree(lease.lease_id, "A").state)
            except ifc.InterfaceRefused as exc:
                seen.append(exc.code)
            finally:
                store.close()

        threads = [threading.Thread(target=run) for _ in range(4)]
        for one in threads:
            one.start()
        for one in threads:
            one.join()
        self.assertEqual(seen.count("released"), 1, seen)
        self.assertEqual(len([p for p in (self.wt / ".trash").iterdir()
                              if not p.name.endswith(".json")]), 1)

    def test_an_open_handle_leaves_everything_and_can_be_retried(self):
        tree = self.clone("open")
        handle = open(tree / "f.txt", "rb")
        self.addCleanup(handle.close)
        lease = self.lease(tree)
        self.refuse(ifc.LEASE_NOT_HELD, self.store.close_worktree,
                    lease.lease_id, "A")
        self.assertTrue(tree.exists())
        handle.close()
        self.assertEqual(self.store.close_worktree(lease.lease_id, "A").state,
                         "released")


class Stop(BaseException):
    """A stop in the middle of a close, injected in process."""


class Kills(CloseCase):
    """The kill points, one of them with a real kill."""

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
        self.assertEqual(self.store.close_worktree(lease.lease_id, "A").state,
                         "released")

    def test_a_failed_commit_moves_the_folder_back_and_drops_the_sidecar(self):
        tree = self.empty("k2")
        lease = self.lease(tree)
        real = lease_store.os.rename
        seen = []

        def boom(*args, **kwargs):
            if not seen:
                seen.append(1)
                real(*args, **kwargs)
                raise Stop()
            return real(*args, **kwargs)

        lease_store.os.rename = boom
        try:
            with self.assertRaises(Stop):
                self.store.close_worktree(lease.lease_id, "A")
        finally:
            lease_store.os.rename = real
        self.assertTrue(tree.exists())
        names = os.listdir(str(self.wt / ".trash"))
        self.assertEqual(names, [])
        self.assertEqual(self.store.close_worktree(lease.lease_id, "A").state,
                         "released")

    def kill_child(self, tree, lease, old=OLD):
        script = self.tmp / "stopper.py"
        script.write_text(
            "import os, sys, time\n"
            f"sys.path.insert(0, r'{ROOT / 'core'}')\n"
            "import lease_store\n"
            f"os.environ.update(BVH_ROOT=r'{self.root}', "
            f"BVH_PATH_HARNESS_ROOT=r'{self.root}', BVH_PATH_WT=r'{self.wt}')\n"
            "real = lease_store.os.rename\n"
            "def hang(*args, **kwargs):\n"
            "    real(*args, **kwargs)\n"
            "    print('moved', flush=True)\n"
            "    time.sleep(120)\n"
            "lease_store.os.rename = hang\n"
            "def clock():\n"
            f"    return '{old}'\n"
            f"store = lease_store.LeaseStore(r'{self.db}', clock=clock)\n"
            f"store.close_worktree('{lease.lease_id}', 'A')\n",
            encoding="utf-8")
        child = subprocess.Popen([sys.executable, str(script)],
                                 stdout=subprocess.PIPE, text=True)
        self.addCleanup(base.LeaseCase.reap, child)
        self.assertEqual(child.stdout.readline().strip(), "moved")
        child.kill()
        child.wait(timeout=120)
        child.stdout.close()

    def test_a_real_kill_then_reclaim_is_swept(self):
        tree = self.clone("kill1")
        lease = self.lease(tree, ttl=0)
        self.kill_child(tree, lease)
        self.assertFalse(tree.exists())
        self.assertEqual(self.store.held("lane")[0].lease_id, lease.lease_id)
        self.assertEqual(self.store.reclaim(lease.lease_id, ()).state, "reclaimed")
        report = self.store.sweep_trash()
        self.assertEqual([row["action"] for row in report], ["removed"], report)

    def test_a_real_kill_then_release_overdue_is_swept(self):
        tree = self.clone("kill2")
        lease = self.lease(tree, ttl=0)
        self.kill_child(tree, lease)
        self.assertEqual(self.store.release_overdue(lease.lease_id, "lead-1",
                                                    "stale", ()).state, "released")
        report = self.store.sweep_trash()
        self.assertEqual([row["action"] for row in report], ["removed"], report)

    def test_a_repeated_close_after_a_kill_takes_the_sidecar(self):
        tree = self.clone("kill3")
        lease = self.lease(tree)
        self.kill_child(tree, lease)
        closed = self.store.close_worktree(lease.lease_id, "A",
                                           reason="rebuilt",
                                           discard_unsaved=True)
        self.assertEqual(closed.state, "released")
        self.assertIn("discarded unsaved work: rebuilt", closed.release_reason)
        entries = [p for p in (self.wt / ".trash").iterdir()
                   if not p.name.endswith(".json")]
        self.assertEqual(len(entries), 1)
        side = lease_store.LeaseStore._sidecar_read(entries[0])
        self.assertTrue(side["discarded"], side)
        self.assertEqual(side["reason"], "rebuilt")


class Shapes(CloseCase):
    """The path rules around the close."""

    def test_a_link_planted_after_the_lease_refuses(self):
        tree = self.empty("planted")
        lease = self.lease(tree)
        real = self.wt / "real"
        real.mkdir()
        (real / "keep.txt").write_text("k", encoding="utf-8")
        tree.rmdir()
        junction(tree, real)
        self.refuse(ifc.LEASE_INVALID, self.store.close_worktree,
                    lease.lease_id, "A")
        self.assertTrue((real / "keep.txt").is_file())

    def test_a_parent_swapped_for_a_junction_during_the_ruling_refuses(self):
        parent = self.wt / "par"
        parent.mkdir()
        tree = self.clone("repo", parent=parent)
        lease = self.lease(tree, "par")
        victim = self.wt / "victim"
        (victim / "repo").mkdir(parents=True)
        (victim / "repo" / "FOREIGN.txt").write_text("x", encoding="utf-8")
        real = lease_store._ruling

        def swap(*args):
            answer = real(*args)
            os.rename(str(parent), str(self.wt / "par0"))
            junction(parent, victim)
            return answer

        lease_store._ruling = swap
        try:
            self.refuse(ifc.LEASE_INVALID, self.store.close_worktree,
                        lease.lease_id, "A")
        finally:
            lease_store._ruling = real
        self.assertTrue((victim / "repo" / "FOREIGN.txt").is_file())

    def test_a_close_refuses_while_a_child_lease_holds(self):
        tree = self.empty("parent")
        child = tree / "child"
        child.mkdir()
        lease = self.lease(tree)
        self.store.acquire("suite", "s1", "A", (), 300, str(child))
        self.refuse(ifc.LEASE_HELD, self.store.close_worktree,
                    lease.lease_id, "A")

    def test_a_discard_needs_a_reason(self):
        tree = self.empty("noreason")
        lease = self.lease(tree)
        self.refuse(ifc.ARGUMENT_MISSING, self.store.close_worktree,
                    lease.lease_id, "A", discard_unsaved=True)

    def test_a_detached_head_outside_on_no_branch_refuses(self):
        tree = self.clone("outside")
        gd = self.central(tree)
        git("checkout", "-q", "--detach", cwd=tree)
        (tree / "f.txt").write_text("P", encoding="utf-8")
        git("add", ".", cwd=tree)
        git("commit", "-qm", "detached", cwd=tree)
        self.refuses(tree)
        self.assertTrue(gd.is_dir())


class Watches(CloseCase):
    """Rules the reviewer's mutants removed, each with its own test."""

    def test_a_process_recorded_after_the_ruling_holds(self):
        tree = self.clone("lateproc")
        lease = self.lease(tree)
        child = subprocess.Popen([sys.executable, "-c",
                                  "import time; time.sleep(60)"])
        self.addCleanup(base.LeaseCase.reap, child)
        identity = ifc.ProcessIdentity(child.pid,
                                       ifc.process_creation_time(child.pid))
        real = lease_store._ruling

        def race(*args):
            answer = real(*args)
            self.store.add_process(lease.lease_id, identity)
            return answer

        lease_store._ruling = race
        try:
            self.refuse(ifc.LEASE_CHILD_ALIVE, self.store.close_worktree,
                        lease.lease_id, "A")
        finally:
            lease_store._ruling = real
            child.kill()
            child.wait(timeout=60)

    def test_a_folder_that_cannot_be_listed_refuses(self):
        tree = self.empty("blind")
        (tree / "x.txt").write_text("x", encoding="utf-8")
        real = lease_store.os.scandir

        def scandir(path):
            if os.path.basename(str(path).rstrip("\\")) == "blind":
                raise PermissionError("denied")
            return real(path)

        lease_store.os.scandir = scandir
        try:
            error = self.refuses(tree)
        finally:
            lease_store.os.scandir = real
        self.assertIn("cannot be listed", error.detail)


class Round4(CloseCase):
    """The round-4 points and the mutants they must keep red."""

    def test_a_non_ascii_folder_closes(self):
        tree = self.clone("\u0141\u0451\u4e2d x")
        self.closes(tree, "\u0141\u0451\u4e2d x")

    def test_a_non_ascii_git_folder_closes(self):
        tree = self.clone("na")
        self.central(tree, "g\u0141")
        self.closes(tree, "na")

    def test_a_folder_swapped_during_the_ruling_refuses(self):
        tree = self.clone("swapped")
        lease = self.lease(tree)
        foreign = self.tmp / "foreign"
        foreign.mkdir()
        (foreign / "FOREIGN.txt").write_text("x", encoding="utf-8")
        real = lease_store._ruling

        def swap(*args):
            answer = real(*args)
            os.rename(str(tree), str(self.tmp / "swapped-away"))
            os.rename(str(foreign), str(tree))
            return answer

        lease_store._ruling = swap
        try:
            self.refuse(ifc.LEASE_INVALID, self.store.close_worktree,
                        lease.lease_id, "A")
        finally:
            lease_store._ruling = real
        self.assertTrue((tree / "FOREIGN.txt").is_file(), "the foreign folder moved")

    def test_git_stderr_refuses(self):
        tree = self.clone("stderr")
        lease = self.lease(tree)
        real = lease_store._g

        def noisy(exe, view, env, *args):
            answer = real(exe, view, env, *args)
            if "status" in args and answer is not None:
                answer.stderr = "warning: something\n"
            return answer

        lease_store._g = noisy
        try:
            error = self.refuse(ifc.LEASE_UNSAVED, self.store.close_worktree,
                                lease.lease_id, "A")
        finally:
            lease_store._g = real
        self.assertIn("git did not answer", error.detail)

    def test_an_older_stash_that_is_not_published_refuses(self):
        tree = self.clone("stash2")
        for text, branch in (("A", "s1"), ("B", "s2")):
            (tree / "f.txt").write_text(text, encoding="utf-8")
            git("stash", cwd=tree)
            if branch == "s2":
                git("push", "-q", "origin", "refs/stash:refs/heads/s2", cwd=tree)
        git("fetch", "-q", cwd=tree)
        self.refuses(tree)

    def test_a_gitlink_in_head_refuses(self):
        tree = self.clone("headlink")
        head = git("rev-parse", "HEAD", cwd=tree).stdout.strip()
        git("update-index", "--add", "--cacheinfo", "160000,%s,m" % head, cwd=tree)
        git("commit", "-qm", "link", cwd=tree)
        error = self.refuses(tree)
        self.assertIn("submodule", error.detail.lower())

    def test_a_linked_worktree_is_not_a_known_shape(self):
        main = self.tmp / "main"
        shutil.copytree(str(self.seed), str(main))
        tree = self.wt / "linked"
        git("worktree", "add", "-q", "-b", "lk", str(tree), cwd=main)
        error = self.refuses(tree)
        self.assertIn("linked worktree", error.detail)

    def test_a_git_file_pointing_inside_refuses(self):
        tree = self.clone("inside")
        lease_store._make_writable(tree / ".git")
        shutil.rmtree(str(tree / ".git"))
        (tree / "fake").mkdir()
        (tree / ".git").write_text("gitdir: %s\n" % (tree / "fake").as_posix(),
                                   encoding="utf-8")
        error = self.refuses(tree)
        self.assertIn("inside the leased folder", error.detail)

    def test_a_shallow_clone_closes_and_its_shallow_file_is_copied(self):
        source = self.clone("two-commits")
        (source / "g.txt").write_text("two", encoding="utf-8")
        git("add", ".", cwd=source)
        git("commit", "-qm", "two", cwd=source)
        tree = self.wt / "shallow"
        git("clone", "-q", "--depth", "1", Path(source).as_uri(), str(tree))
        self.assertTrue((tree / ".git" / "shallow").is_file(), "the clone is shallow")
        base = self.tmp / "views"
        base.mkdir(exist_ok=True)
        self.assertTrue((lease_store._view(tree / ".git", base) / "shallow").is_file())
        self.closes(tree, "shallow")

    def test_a_replace_ref_does_not_change_the_answer(self):
        tree = self.clone("replace")
        git("checkout", "-qb", "other", cwd=tree)
        (tree / "f.txt").write_text("different", encoding="utf-8")
        git("add", ".", cwd=tree)
        git("commit", "-qm", "other", cwd=tree)
        git("push", "-q", "origin", "HEAD:other", cwd=tree)
        target = git("rev-parse", "HEAD", cwd=tree).stdout.strip()
        git("checkout", "-q", "main", cwd=tree)
        head = git("rev-parse", "HEAD", cwd=tree).stdout.strip()
        git("update-ref", "refs/replace/" + head, target, cwd=tree)
        self.assertIn("refs/replace", git("for-each-ref", "refs/replace",
                                          cwd=tree).stdout)
        self.closes(tree)

    def test_no_view_is_left_behind(self):
        before = set(os.listdir(tempfile.gettempdir()))
        self.closes(self.empty("viewless"))
        after = set(os.listdir(tempfile.gettempdir()))
        self.assertEqual([one for one in after - before
                          if "view" in one.lower()], [])

    def test_an_operation_in_progress_refuses(self):
        tree = self.clone("merge")
        (tree / ".git" / "MERGE_HEAD").write_text("0" * 40 + "\n",
                                                  encoding="utf-8")
        error = self.refuses(tree)
        self.assertIn("MERGE", error.detail.upper())

    def test_a_lone_sidecar_ages_out(self):
        trash = self.wt / ".trash"
        trash.mkdir()
        lone = trash / ("lease-" + "a" * 32 + "-" + "b" * 32 + ".json")
        lone.write_text(json.dumps({"lease": "lease-" + "a" * 32,
                                    "at": "2026-01-01T00:00:00Z"}),
                        encoding="utf-8")
        report = {row["path"]: row for row in self.store.sweep_trash()}
        self.assertEqual(report[str(lone)]["action"], "removed")
        self.assertFalse(lone.exists())

    def test_a_young_lone_sidecar_is_kept(self):
        trash = self.wt / ".trash"
        trash.mkdir()
        lone = trash / ("lease-" + "a" * 32 + "-" + "c" * 32 + ".json")
        lone.write_text(json.dumps({"lease": "lease-" + "a" * 32,
                                    "at": self.store._now()}), encoding="utf-8")
        report = {row["path"]: row for row in self.store.sweep_trash()}
        self.assertEqual(report[str(lone)]["action"], "kept")
        self.assertTrue(lone.exists())

    def test_an_unreadable_stash_log_refuses(self):
        tree = self.clone("stashlog")
        for text in ("A", "B"):
            (tree / "f.txt").write_text(text, encoding="utf-8")
            git("stash", cwd=tree)
        git("push", "-q", "origin", "refs/stash:refs/heads/sl", cwd=tree)
        git("fetch", "-q", cwd=tree)
        log = tree / ".git" / "logs" / "refs" / "stash"
        subprocess.run(["icacls", str(log), "/deny",
                        os.environ.get("USERNAME", "nobody") + ":(R)"],
                       capture_output=True)
        self.addCleanup(subprocess.run,
                        ["icacls", str(log), "/remove:d",
                         os.environ.get("USERNAME", "nobody")],
                        capture_output=True)
        error = self.refuses(tree)
        self.assertIn("stash log cannot be read", error.detail)

    def test_the_ignored_count_is_added_over_repositories(self):
        outer = self.clone("tworepos")
        (outer / "ign").mkdir()
        (outer / ".env").write_text("x", encoding="utf-8")
        shutil.copytree(str(self.seed), str(outer / "ign" / "r"))
        closed = self.closes(outer)
        self.assertGreaterEqual(self.side_of(closed)["ignored"]["count"], 1)

    def test_an_annotated_tag_is_named_not_refused(self):
        tree = self.clone("annotated")
        git("tag", "-a", "keep", "-m", "notes", cwd=tree)
        closed = self.closes(tree)
        noted = lease_store.LeaseStore._sidecar_read(self.entry_of(closed))["noted"]
        self.assertTrue(any("annotated tag" in one for one in noted), noted)

    def test_lfs_objects_are_named_not_refused(self):
        tree = self.clone("lfs")
        held = tree / ".git" / "lfs" / "objects" / "aa"
        held.mkdir(parents=True)
        (held / ("a" * 64)).write_text("PRE", encoding="utf-8")
        closed = self.closes(tree)
        noted = lease_store.LeaseStore._sidecar_read(self.entry_of(closed))["noted"]
        self.assertTrue(any("lfs" in one for one in noted), noted)

    def test_an_unreadable_packed_refs_refuses(self):
        tree = self.clone("packedrefs")
        git("pack-refs", "--all", cwd=tree)
        packed = tree / ".git" / "packed-refs"
        subprocess.run(["icacls", str(packed), "/deny",
                        os.environ.get("USERNAME", "nobody") + ":(R)"],
                       capture_output=True)
        self.addCleanup(subprocess.run,
                        ["icacls", str(packed), "/remove:d",
                         os.environ.get("USERNAME", "nobody")],
                        capture_output=True)
        error = self.refuses(tree)
        self.assertIn("cannot be read", error.detail)

    def deepen(self, tree, name, target=252):
        """Move a prepared tree to a path about `target` characters long."""
        part = self.wt / ("deep-" + name)
        while len(str(part / "repo" / ".git")) < target - 32:
            part = part / ("p" * 30)
        gap = target - len(str(part / "repo" / ".git")) - 1
        if gap > 0:
            part = part / ("q" * gap)
        os.makedirs(long(part), exist_ok=True)
        deep = part / "repo"
        shutil.move(long(tree), long(deep))
        return deep

    def unpushed(self, name, target=None):
        """A clone with an unpushed packed branch, at `target` characters or shallow."""
        tree = self.clone(name)
        git("checkout", "-qb", "topic", cwd=tree)
        (tree / "t.txt").write_text("P", encoding="utf-8")
        git("add", ".", cwd=tree)
        git("commit", "-qm", "t", cwd=tree)
        git("pack-refs", "--all", cwd=tree)
        return self.deepen(tree, name, target=target) if target else tree

    def test_a_short_path_names_the_unpushed_branch(self):
        error = self.refuses(self.unpushed("shortref"), "shortref")
        self.assertIn("no remote-tracking branch", error.detail)

    def test_a_long_path_names_the_loss_or_the_git_failure(self):
        deep = self.unpushed("longref", target=252)
        self.assertGreaterEqual(len(str(deep / ".git")), 250)
        error = self.refuses(deep, "longref")
        self.assertTrue("no remote-tracking branch" in error.detail
                        or ("HEAD cannot be read" in error.detail
                            and "git exited" in error.detail), error.detail)
        self.assertTrue(os.path.lexists(sweeper.extended_path(deep)))

    def stashed(self, name, target=None):
        """A clone whose older stash is unpublished, at `target` or shallow."""
        tree = self.clone(name)
        for text, push in (("A", False), ("B", True)):
            (tree / "f.txt").write_text(text, encoding="utf-8")
            git("stash", cwd=tree)
            if push:
                git("push", "-q", "origin",
                    "refs/stash:refs/heads/ls-" + name, cwd=tree)
        git("fetch", "-q", cwd=tree)
        return self.deepen(tree, name, target=target) if target else tree

    def test_a_short_path_names_the_older_stash(self):
        error = self.refuses(self.stashed("shortstash"), "shortstash")
        self.assertIn("stash entry below the top", error.detail)

    def test_a_long_path_names_the_stash_or_the_git_failure(self):
        deep = self.stashed("longstash", target=252)
        error = self.refuses(deep, "longstash")
        self.assertTrue("stash entry below the top" in error.detail
                        or ("HEAD cannot be read" in error.detail
                            and "git exited" in error.detail), error.detail)
        self.assertTrue(os.path.lexists(sweeper.extended_path(deep)))

    def test_a_long_path_with_everything_pushed_closes_or_refuses_by_name(self):
        deep = self.deepen(self.clone("longclean"), "longclean", target=252)
        self.assertGreaterEqual(len(str(deep / ".git")), 250)
        try:
            self.closes(deep, "longclean")
        except ifc.InterfaceRefused as exc:
            self.assertIn("HEAD cannot be read", exc.detail)
            self.assertIn("git exited", exc.detail)
            self.assertTrue(os.path.lexists(sweeper.extended_path(deep)),
                            "a refusal moved the folder")
        else:
            self.assertFalse(os.path.lexists(sweeper.extended_path(deep)))

    def test_a_path_too_long_for_git_refuses_by_name_and_loses_nothing(self):
        deep = self.deepen(self.clone("longfar"), "longfar", target=300)
        lease = self.lease(deep, "longfar")
        error = self.refuse(ifc.LEASE_UNSAVED, self.store.close_worktree,
                            lease.lease_id, "A")
        self.assertIn("HEAD cannot be read", error.detail)
        self.assertIn("git exited 128", error.detail)
        self.assertTrue(os.path.lexists(sweeper.extended_path(deep)),
                        "a refusal moved the folder")
        self.assertEqual(self.store._trash_entries(self.wt, lease.lease_id), [])

    def test_a_deeply_nested_sidecar_is_kept_and_the_sweep_goes_on(self):
        tree = self.empty("nested")
        closed = self.closes(tree)
        entry = self.entry_of(closed)
        lease_store.LeaseStore._sidecar(entry).write_text("[" * 100000,
                                                          encoding="utf-8")
        self.age_entry(entry)
        report = {row["path"]: row for row in self.store.sweep_trash()}
        self.assertEqual(report[str(entry)]["action"], "kept")
        self.assertIn("cannot be read", report[str(entry)]["detail"])
        self.assertTrue(entry.is_dir())
