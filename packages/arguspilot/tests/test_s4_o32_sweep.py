#!/usr/bin/env python3
"""STO-1/STO-2 (S4-O32): the class sweep, third pass — Part Q of the fourth
repairs review.

Every node drives the shipped `Governor.tick()` over a temporary governor root
(the kit's own start-up path). The rules:

  * Q-1 — a `sessions/<sid>` folder lives while the sessions row of that sid is
    not ended or a lease of that session is held, read from the sessions table
    (not from the spelling of a lease's scope), and the folder's lifetime is the
    plan's D3 trace lifetime (14 days), in the sweeper's one table;
  * Q-2 — the sweep's own `.trash` is no entry: it is never planned, never
    counted against the class cap;
  * Q-3 — one path key (extended prefix, 8.3, case) for every comparison,
    `assert_sweepable` included, and the governor's own roots are declared;
  * Q-4 — a repository goes only when nothing in it is unsaved, by the store's
    own check, with a cleaned git environment; a clean linked worktree and a
    clean bare repository do go, and a dead lane beside a leased one goes too;
  * Q-5 — what is kept is not counted as removed: the class is evicted to its
    cap or named;
  * Q-6 — an unaccepted restore sweeps nothing, and a scope with `..` is
    refused;
  * Q-7 — the repository bound is "more than 64", not "64".
"""
import json
import os
import shutil
import subprocess
import sys
import time
import unittest
from pathlib import Path

_HERE = Path(__file__).resolve().parent
if str(_HERE) not in sys.path:
    sys.path.insert(0, str(_HERE))

import gov_kit  # noqa: E402
from gov_kit import GovCase  # noqa: E402

import sweeper  # noqa: E402

OLD_S = 30 * 86400
GIT = gov_kit.real_git()
GIT_ENV = dict(os.environ)
GIT_ENV.update({"GIT_AUTHOR_NAME": "a fixture",
                "GIT_AUTHOR_EMAIL": "fixture@example.invalid",
                "GIT_COMMITTER_NAME": "a fixture",
                "GIT_COMMITTER_EMAIL": "fixture@example.invalid"})


def old(path, stamp=None):
    moment = time.time() - OLD_S if stamp is None else stamp
    os.utime(path, (moment, moment))
    return path


def aged(path, seconds, stamp=None):
    moment = time.time() - seconds if stamp is None else stamp
    os.utime(path, (moment, moment))
    return path


def folder(base, name, touched=True):
    path = Path(base) / name
    path.mkdir(parents=True, exist_ok=True)
    (path / "a-file").write_text("content\n", encoding="utf-8")
    return old(path) if touched else path


def file_entry(base, name, size=10240):
    path = Path(base) / name
    path.write_text("x" * size, encoding="utf-8")
    return old(path)


def git(path, *argv, check=True, env=None):
    done = subprocess.run([GIT, "-C", str(path), *argv], capture_output=True,
                          text=True, timeout=300, env=env or GIT_ENV)
    if check and done.returncode != 0:
        raise AssertionError("git %s: %s" % (" ".join(argv), done.stderr[-400:]))
    return done


def make_remote(base, name="remote.git"):
    remote = Path(base) / name
    done = subprocess.run([GIT, "init", "--bare", "--quiet", str(remote)],
                          capture_output=True, text=True, timeout=300,
                          env=GIT_ENV)
    if done.returncode != 0:
        raise AssertionError("git init --bare: %s" % done.stderr[-400:])
    return remote


def make_repo(path, remote=None, commit=True):
    path = Path(path)
    path.mkdir(parents=True, exist_ok=True)
    git(path, "init", "-q")
    if commit:
        (path / "a-file").write_text("content\n", encoding="utf-8")
        git(path, "add", "a-file")
        git(path, "commit", "-qm", "the base")
    if remote is not None:
        git(path, "remote", "add", "origin", str(remote))
        git(path, "push", "-q", "origin", "HEAD")
    return path


def seed(base, name="seed"):
    """One repository with one pushed commit on main, and its bare remote."""
    remote = make_remote(base, "remote-" + name + ".git")
    repo = make_repo(Path(base) / name, remote=remote)
    git(repo, "branch", "-M", "main")
    git(repo, "push", "-q", "origin", "main")
    return repo, remote


def worktree(main, path, branch):
    """A linked worktree, the shape `lane_workspace.prepare` makes."""
    git(main, "worktree", "add", "-q", "-b", branch, str(path))
    return Path(path)


def kept_details(report, path):
    return [row.get("detail") or "" for row in report.get("kept") or ()
            if row.get("path") == str(path)]


def moved_paths(report):
    return {row.get("path") for row in report.get("moved") or ()}


class SweepCase(GovCase):
    """The class roots under the governor's own area, and one tick."""

    def setUp(self):
        super().setUp()
        self.base = self.roots.tmp
        for name in ("cache", "sessions", "sandbox"):
            place = self.base / name
            place.mkdir(parents=True, exist_ok=True)
            os.environ["BVH_PATH_" + name.upper()] = str(place)

    def world(self, **over):
        over.setdefault("targets", [])
        return self.governor(**over)

    def classes_of(self, governor):
        return self.tick(governor).sweep["classes"]

    def cap(self, name, value):
        saved = sweeper.CLASS_CAPS.get(name)
        sweeper.CLASS_CAPS[name] = value
        self.addCleanup(sweeper.CLASS_CAPS.__setitem__, name, saved)

    def sessions_root(self):
        return Path(os.environ["BVH_PATH_SESSIONS"])

    def session_row(self, sid, state, lease_id=None):
        self.conn.execute(
            "INSERT INTO sessions (sid, name, state, lease_id) VALUES (?,?,?,?)",
            (sid, sid, state, lease_id))
        self.conn.commit()


class Q1Sessions(SweepCase):
    """Q-1: the sessions table decides, and the trace keeps its 14 days."""

    def test_a_live_sessions_folder_is_kept(self):
        governor = self.world(targets=[dict(gov_kit.TARGET)])
        self.tick(governor)                     # a start: a real session row
        row = self.conn.execute(
            "SELECT sid, state FROM sessions ORDER BY rowid LIMIT 1").fetchone()
        self.assertIsNotNone(row, "the start wrote no session row")
        sid = row["sid"]
        self.assertEqual(row["state"], "active", dict(row))
        place = self.sessions_root() / sid
        place.mkdir(parents=True, exist_ok=True)
        (place / "trace.db").write_bytes(b"trace\n" * 100)
        aged(place, 8 * 86400)
        report = self.classes_of(governor)
        self.assertTrue(place.is_dir(), report)
        self.assertNotIn(str(place), moved_paths(report), report)

    def test_a_dead_sessions_trace_is_kept_fourteen_days(self):
        governor = self.world()
        sessions = self.sessions_root()
        young = sessions / "sess-8d-old"
        young.mkdir()
        (young / "trace.db").write_bytes(b"trace\n" * 100)
        aged(young, 8 * 86400)
        dead = sessions / "sess-15d-old"
        dead.mkdir()
        (dead / "trace.db").write_bytes(b"trace\n" * 100)
        aged(dead, 15 * 86400)
        report = self.classes_of(governor)
        self.assertTrue(young.is_dir(), report)
        self.assertFalse(dead.is_dir(), report)
        self.assertIn(str(dead), moved_paths(report), report)

    def test_a_closed_session_with_its_lease_held_is_kept(self):
        governor = self.world()
        lease = governor.leases().acquire(
            "session", "s7a/lane-a/0badc0de", "governor", ttl_seconds=3600)
        self.session_row("sess-closed-held", "closed", lease.lease_id)
        self.session_row("sess-closed-free", "closed")
        sessions = self.sessions_root()
        held = sessions / "sess-closed-held"
        held.mkdir()
        (held / "trace.db").write_bytes(b"trace\n" * 100)
        old(held)
        free = sessions / "sess-closed-free"
        free.mkdir()
        (free / "trace.db").write_bytes(b"trace\n" * 100)
        old(free)
        report = self.classes_of(governor)
        self.assertTrue(held.is_dir(), report)
        self.assertFalse(free.is_dir(), report)
        self.assertIn(str(free), moved_paths(report), report)


class Q3Key(SweepCase):
    """Q-3: one path key for every comparison, the guard included."""

    def keep_env(self, **values):
        saved = {name: os.environ.get(name) for name in values}
        for name, value in values.items():
            if value is None:
                os.environ.pop(name, None)
            else:
                os.environ[name] = value

        def restore():
            for name, value in saved.items():
                if value is None:
                    os.environ.pop(name, None)
                else:
                    os.environ[name] = value
        self.addCleanup(restore)

    def test_a_class_root_at_custody_by_an_extended_path_is_refused(self):
        custody = self.roots.custody
        stale = folder(custody, "ev-ext-custody")
        self.keep_env(BVH_PATH_CUSTODY=str(custody),
                      BVH_PATH_CACHE="\\\\?\\" + str(custody))
        governor = self.world()
        report = self.classes_of(governor)
        self.assertTrue(stale.is_dir(), report)
        self.assertTrue(any("is_another_root" in str(row.get("code"))
                            for row in report["named"]), report)

    def test_a_class_root_at_the_governors_custody_is_refused(self):
        custody = self.roots.custody
        stale = folder(custody, "ev-unset-env")
        self.keep_env(BVH_PATH_CUSTODY=None, BVH_PATH_CACHE=str(custody))
        governor = self.world()
        report = self.classes_of(governor)
        self.assertTrue(stale.is_dir(), report)
        self.assertTrue(any("is_another_root" in str(row.get("code"))
                            or "contains_declared_root" in str(row.get("code"))
                            for row in report["named"]), report)

    def test_a_short_spelling_of_the_custody_is_the_custody(self):
        import ctypes
        custody = self.roots.custody
        buffer = ctypes.create_unicode_buffer(600)
        written = ctypes.windll.kernel32.GetShortPathNameW(
            str(custody), buffer, len(buffer))
        if not written or os.path.normcase(buffer.value) == os.path.normcase(
                str(custody)):
            self.skipTest("this volume hands no 8.3 spelling for the folder")
        stale = folder(custody, "ev-short-custody")
        self.keep_env(BVH_PATH_CUSTODY=str(custody),
                      BVH_PATH_CACHE=buffer.value)
        governor = self.world()
        report = self.classes_of(governor)
        self.assertTrue(stale.is_dir(), report)
        self.assertTrue(any("is_another_root" in str(row.get("code"))
                            for row in report["named"]), report)


class Q2Trash(SweepCase):
    """Q-2: `.trash` is no entry — not planned, not counted against the cap."""

    def test_the_trash_folder_is_never_an_entry(self):
        governor = self.world()
        wt = Path(os.environ["BVH_PATH_WT"])
        trash = wt / ".trash"
        inner = trash / "wt-old-entry-2026-01-01T00-00-00Z"
        inner.mkdir(parents=True)
        (inner / "a-file").write_text("kept\n", encoding="utf-8")
        aged(inner, 5 * 86400)
        aged(trash, 8 * 86400)
        report = self.classes_of(governor)
        self.assertTrue(trash.is_dir(), report)
        self.assertTrue((inner / "a-file").is_file(), report)
        self.assertEqual(report["state"], "swept", report)

    def test_the_trash_folder_is_not_counted_against_the_cap(self):
        governor = self.world()
        wt = Path(os.environ["BVH_PATH_WT"])
        trash = wt / ".trash"
        trash.mkdir()
        (trash / "junk.bin").write_text("x" * 15360, encoding="utf-8")
        aged(trash, 1000)
        fresh = folder(wt, "fresh-worktree", touched=False)
        self.cap("wt", 10240)
        report = self.classes_of(governor)
        self.assertTrue(fresh.is_dir(), report)
        self.assertTrue(trash.is_dir(), report)
        self.assertEqual(report["state"], "swept", report)


if __name__ == "__main__":
    unittest.main()
