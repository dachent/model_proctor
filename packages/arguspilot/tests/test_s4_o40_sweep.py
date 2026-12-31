#!/usr/bin/env python3
"""STO-1/STO-2/STO-4 (S4-O40): the class sweeper, the remainders — Part AE of
the eleventh repairs review (AE-1 to AE-6).

Every node drives the shipped `Governor.tick()` over a temporary governor root
(the kit's own start-up path) or the sweeper's own guard; the rules:

  * AE-1 — a junction planted inside `wt/` is never a container: nothing at its
    target is entered, resolved or planned, it stays and is named; and a move
    asks the guard again for the entry's own parent, so a parent swapped for a
    junction after the plan is refused;
  * AE-2 — the restore check stands at the head of the whole sweep stage, the
    `.trash` deletion included;
  * AE-3 — the lanes inside `wt/<repo>/` are entries of the wt class for the
    cap too, each on its own: a lease on one lane holds no dead sibling;
  * AE-4 — a link is never a protected prefix: one self-junction cannot freeze
    the eviction of every entry of its class;
  * AE-5 — what is alive is asked inside the lock that moves, by the function
    the plan uses: the sessions table and its leases, names by path key;
  * AE-6 — `assert_sweepable` asks both ways (contains none, lies in none of
    state, custody, gov, spool, sessions, backups, skills), and the backups
    folder is no class root.
"""
import datetime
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

import interfaces as ifc  # noqa: E402
import lease_store  # noqa: E402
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


def git(path, *argv, check=True):
    done = subprocess.run([GIT, "-C", str(path), *argv], capture_output=True,
                          text=True, timeout=300, env=GIT_ENV)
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


def make_repo(path, remote=None):
    path = Path(path)
    path.mkdir(parents=True, exist_ok=True)
    git(path, "init", "-q")
    (path / "a-file").write_text("content\n", encoding="utf-8")
    git(path, "add", "a-file")
    git(path, "-c", "user.name=t", "-c", "user.email=t@example.invalid",
        "commit", "-qm", "the base")
    if remote is not None:
        git(path, "remote", "add", "origin", str(remote))
        git(path, "push", "-q", "origin", "HEAD")
    return path


def junction(link, target):
    """A real NTFS junction, or None when this folder cannot make one."""
    done = subprocess.run(["cmd", "/c", "mklink", "/J", str(link), str(target)],
                          capture_output=True, text=True, timeout=120)
    return None if done.returncode == 0 else done.stderr


def kept_details(report, path):
    return [row.get("detail") or "" for row in report.get("kept") or ()
            if row.get("path") == str(path)]


def moved_paths(report):
    return [row.get("path") for row in report.get("moved") or ()]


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

    def session_row(self, sid, state, lease_id=None):
        self.conn.execute(
            "INSERT INTO sessions (sid, name, state, lease_id) VALUES (?,?,?,?)",
            (sid, sid, state, lease_id))
        self.conn.commit()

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

    def lease_worktree(self, governor, lane, folder_path):
        return governor.leases().acquire(
            "worktree", lane, "governor",
            (ifc.ProcessIdentity.current(),), 3600, tmp_dir=str(folder_path))


class AE1JunctionContainer(SweepCase):
    """AE-1: a junction inside wt/ is no container, and no move trusts a parent."""

    def test_a_junction_at_wt_is_never_a_container(self):
        governor = self.world()
        wt = Path(os.environ["BVH_PATH_WT"])
        live = make_repo(wt / "example-assignment" / "s7a-lane-a",
                         remote=make_remote(self.base, "r-evil-live"))
        self.lease_worktree(governor, "s7a/lane-a", live)
        evidence = self.roots.custody / "session-evidence.jsonl"
        evidence.write_text("evidence\n", encoding="utf-8")
        release = self.roots.gov / "release-file.py"
        release.write_text("code\n", encoding="utf-8")
        backup = self.base / "backups" / "backup-001.db"
        backup.parent.mkdir(parents=True, exist_ok=True)
        backup.write_text("backup\n", encoding="utf-8")
        for one in (self.roots.custody, self.roots.gov, backup.parent):
            old(one)
        evil = wt / "evil"
        why = junction(evil, self.base)
        if why is not None:
            self.skipTest("this folder cannot make a junction: %s" % why)
        report = self.classes_of(governor)
        self.assertTrue(os.path.lexists(evil), "the junction was removed")
        self.assertTrue(evidence.is_file(), report)
        self.assertTrue(release.is_file(), report)
        self.assertTrue(backup.is_file(), report)
        moved = [str(Path(one).name) for one in moved_paths(report)]
        self.assertNotIn("custody", moved, report)
        self.assertNotIn("gov", moved, report)
        self.assertNotIn("backups", moved, report)
        self.assertIn("link or junction", " ".join(kept_details(report, evil)),
                      report)
        # nothing of the junction's target is entered: no row of the class
        # report names a path under it, judged or read (AE-1)
        below = str(evil).lower() + os.sep
        entered = [row.get("path") for row in
                   list(report.get("kept") or ())
                   + list(report.get("moved") or ())
                   if str(row.get("path") or "").lower().startswith(below)]
        self.assertEqual(entered, [], report)

    def test_a_parent_swapped_for_a_junction_is_refused_at_the_move(self):
        import sweep_classes
        governor = self.world()
        wt = Path(os.environ["BVH_PATH_WT"])
        container = wt / "example-assignment"
        container.mkdir(parents=True, exist_ok=True)
        lane = make_repo(container / "lane-dead")
        live = folder(container, "live", touched=False)
        self.lease_worktree(governor, "s7a/live", live)
        old(container)
        old(lane)
        outside = self.base / "outside-swap"
        (outside / "lane-dead").mkdir(parents=True)
        (outside / "lane-dead" / "secret.txt").write_text("kept\n",
                                                          encoding="utf-8")
        real = sweep_classes._worktree_keeps
        state = {"swapped": False}

        def swap(entry):
            if Path(entry).name == "lane-dead" and not state["swapped"]:
                state["swapped"] = True
                os.rename(str(container), str(container) + "-away")
                why = junction(container, outside)
                state["why"] = why
            return real(entry)

        sweep_classes._worktree_keeps = swap
        try:
            report = self.classes_of(governor)
        finally:
            sweep_classes._worktree_keeps = real
        if state.get("why") is not None:
            self.skipTest("this folder cannot make a junction: %s"
                          % state["why"])
        self.assertTrue(state["swapped"], report)
        self.assertTrue((outside / "lane-dead" / "secret.txt").is_file(),
                        "the move went through the swapped parent")
        self.assertTrue(any("parent" in (row.get("detail") or "")
                            or "class root" in (row.get("detail") or "")
                            for row in report.get("kept") or ()), report)


class AE2RestoreTrash(SweepCase):
    """AE-2: an unaccepted restore stops the trash deletion too."""

    def test_an_unaccepted_restore_keeps_the_trash(self):
        import backup
        import ledger as ledger_module
        trash = Path(os.environ["BVH_PATH_WT"]) / ".trash"
        trash.mkdir(parents=True)
        stamp = datetime.datetime.fromtimestamp(
            time.time() - OLD_S, datetime.timezone.utc).strftime(
                lease_store.TIME_FORMAT)
        entry = trash / ("cache-precious-%s" % (stamp.replace(":", "-"),))
        entry.mkdir()
        (entry / "payload.bin").write_text("precious\n", encoding="utf-8")
        (trash / (entry.name + ".json")).write_text(json.dumps(
            {"swept": "cache", "at": stamp, "origin": "a fixture",
             "reason": "ttl"}), encoding="utf-8")
        store = ledger_module.Ledger(conn=self.conn)
        record = backup.take(store, self.base / "backup.db",
                             at="2026-12-30T00:00:00")
        self.conn.close()
        backup.restore(record.path, self.roots.db, at="2026-12-30T00:00:01",
                       replace=True)
        governor = self.world()
        sweep = self.tick(governor).sweep
        self.assertTrue(entry.is_dir(), sweep)
        self.assertTrue((entry / "payload.bin").is_file(), sweep)
        self.assertEqual(sweep["classes"]["code"], "restore_unaccepted", sweep)
        self.assertEqual(sweep["removed"], [], sweep)


class AE3CapLanes(SweepCase):
    """AE-3: the lanes inside wt/<repo>/ are entries of the wt class for the cap."""

    def test_a_dead_lane_beside_a_leased_one_is_evicted_for_the_cap(self):
        governor = self.world()
        wt = Path(os.environ["BVH_PATH_WT"])
        container = wt / "example-assignment"
        live = make_repo(container / "s7a-lane-a",
                         remote=make_remote(self.base, "r-lane-live"))
        self.lease_worktree(governor, "s7a/lane-a", live)
        dead = make_repo(container / "s7a-lane-dead-young",
                         remote=make_remote(self.base, "r-lane-dead"))
        (dead / "bulk.bin").write_text("x" * 51200, encoding="utf-8")
        git(dead, "add", "bulk.bin")
        git(dead, "commit", "-qm", "a pushed payload")
        git(dead, "push", "-q", "origin", "HEAD")
        total, _failures = sweeper.usage_bytes(wt)
        live_size, _ = sweeper.usage_bytes(live)
        dead_size, _ = sweeper.usage_bytes(dead)
        self.assertGreater(dead_size, 10240, "the dead lane is too small to cap")
        cap = live_size + 4096
        self.assertLess(cap, total, "the class is not over its cap")
        self.cap("wt", cap)
        report = self.classes_of(governor)
        self.assertTrue(live.is_dir(), report)
        self.assertFalse(dead.exists(), report)
        self.assertIn(str(dead), moved_paths(report), report)
        self.assertEqual(report["state"], "swept", report)
        self.assertFalse(any(row.get("code") == "over_cap"
                             for row in report["named"]), report)


class AE4SelfJunction(SweepCase):
    """AE-4: a link is never a protected prefix."""

    def test_a_self_junction_does_not_freeze_the_eviction(self):
        governor = self.world()
        wt = Path(os.environ["BVH_PATH_WT"])
        self_junc = wt / "a-self-junc"
        why = junction(self_junc, wt)
        if why is not None:
            self.skipTest("this folder cannot make a junction: %s" % why)
        dirty = make_repo(wt / "b-dirty")
        (dirty / "precious.txt").write_text("kept\n", encoding="utf-8")
        clean = make_repo(wt / "c-clean",
                          remote=make_remote(self.base, "r-clean"))
        total, _failures = sweeper.usage_bytes(wt)
        clean_size, _ = sweeper.usage_bytes(clean)
        self.assertGreater(clean_size, 5000, "the clean entry is too small")
        self.cap("wt", total - 5000)
        report = self.classes_of(governor)
        self.assertTrue(os.path.lexists(self_junc), report)
        self.assertTrue(dirty.is_dir(), report)
        self.assertFalse(clean.exists(), report)
        self.assertIn(str(clean), moved_paths(report), report)
        self.assertFalse(any(row.get("code") == "over_cap"
                             for row in report["named"]), report)


class AE5Sessions(SweepCase):
    """AE-5: alive is asked inside the lock, with the plan's one function."""

    def test_a_mixed_case_session_folder_is_kept(self):
        governor = self.world()
        self.session_row("Session_Mixed", "active")
        place = Path(os.environ["BVH_PATH_SESSIONS"]) / "session_mixed"
        place.mkdir()
        (place / "trace.db").write_bytes(b"trace\n" * 100)
        old(place)
        report = self.classes_of(governor)
        self.assertTrue(place.is_dir(), report)
        self.assertNotIn(str(place), moved_paths(report), report)

    def test_a_session_inserted_between_plan_and_move_is_kept(self):
        import sweep_classes
        governor = self.world()
        lease = governor.leases().acquire("session", "s7a/lane-b/deadbeef0001",
                                          "governor", ttl_seconds=3600)
        place = Path(os.environ["BVH_PATH_SESSIONS"]) / "session_raced"
        place.mkdir()
        (place / "trace.db").write_bytes(b"trace\n" * 100)
        old(place)
        real = sweep_classes._session_rows
        state = {"inserted": False}

        def late(*args, **kwargs):
            rows = real(*args, **kwargs)
            if not state["inserted"]:
                state["inserted"] = True
                self.session_row("session_raced", "active", lease.lease_id)
            return rows

        sweep_classes._session_rows = late
        try:
            report = self.classes_of(governor)
        finally:
            sweep_classes._session_rows = real
        self.assertTrue(state["inserted"], "the seam did not run")
        self.assertTrue(place.is_dir(), report)
        self.assertNotIn(str(place), moved_paths(report), report)
        self.assertIn("lease", " ".join(kept_details(report, place)).lower(),
                      report)

    def test_a_config_only_sessions_root_holds_its_lease(self):
        self.keep_env(BVH_PATH_SESSIONS=None)
        governor = self.world()
        lease = governor.leases().acquire("session", "sess-only-lease",
                                          "governor", ttl_seconds=3600)
        self.assertTrue(lease.lease_id)
        place = self.roots.sessions / "sess-only-lease"
        place.mkdir()
        (place / "trace.db").write_bytes(b"trace\n" * 100)
        old(place)
        report = self.classes_of(governor)
        self.assertTrue(place.is_dir(), report)
        self.assertNotIn(str(place), moved_paths(report), report)

    def test_a_raced_session_under_a_config_only_root_is_kept(self):
        import sweep_classes
        self.keep_env(BVH_PATH_SESSIONS=None)
        governor = self.world()
        lease = governor.leases().acquire("session", "s7a/lane-c/deadbeef0002",
                                          "governor", ttl_seconds=3600)
        place = self.roots.sessions / "session_raced_cfg"
        place.mkdir()
        (place / "trace.db").write_bytes(b"trace\n" * 100)
        old(place)
        real = sweep_classes._session_rows
        state = {"inserted": False}

        def late(*args, **kwargs):
            rows = real(*args, **kwargs)
            if not state["inserted"]:
                state["inserted"] = True
                self.session_row("session_raced_cfg", "active", lease.lease_id)
            return rows

        sweep_classes._session_rows = late
        try:
            report = self.classes_of(governor)
        finally:
            sweep_classes._session_rows = real
        self.assertTrue(state["inserted"], "the seam did not run")
        self.assertTrue(place.is_dir(), report)
        self.assertNotIn(str(place), moved_paths(report), report)


class AE6Areas(SweepCase):
    """AE-6: the declared areas are asked both ways, the backups included."""

    def test_the_backups_folder_is_no_class_root(self):
        governor = self.world()
        backups = self.roots.tmp / "backups"
        precious = backups / "bk-precious"
        precious.mkdir(parents=True)
        (precious / "payload.bin").write_text("kept\n", encoding="utf-8")
        old(precious)
        self.keep_env(BVH_PATH_CACHE=str(backups))
        report = self.classes_of(governor)
        self.assertTrue(precious.is_dir(), report)
        self.assertNotIn(str(precious), moved_paths(report), report)
        self.assertTrue(any("is_another_root" in str(row.get("code"))
                            or "inside_declared_root" in str(row.get("code"))
                            for row in report["named"]), report)

    def test_a_class_root_inside_custody_is_refused(self):
        custody = self.roots.custody
        sub = custody / "sub"
        sub.mkdir()
        victim = sub / "precious.txt"
        victim.write_text("kept\n", encoding="utf-8")
        old(sub)
        self.keep_env(BVH_PATH_CACHE=str(sub), BVH_PATH_CUSTODY=str(custody))
        with self.assertRaises(sweeper.SweepRefused) as ctx:
            sweeper.assert_sweepable(sub)
        self.assertIn("inside_declared_root:custody", str(ctx.exception))
        with self.assertRaises(sweeper.SweepRefused):
            sweeper.sweep(sub, ttl_s=-1)
        self.assertTrue(victim.is_file(), "a root inside custody was swept")


if __name__ == "__main__":
    unittest.main()
