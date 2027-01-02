#!/usr/bin/env python3
"""WIRE-C: one working folder and one branch per lane (STO-1, plan 3.4).

A start binds a session with no workspace today, and the assignment names the
repository, so every lane of one repository would work in the same checkout.
`gov/lane_workspace.py` is the one maker; this file proves it through the real
tick, a real local git remote and the smoke host:

  * a start places the lane in its own folder, on `step/<lane>`, at the base the
    code host holds, with a `worktree` lease in the ledger;
  * two lanes of one repository take two folders;
  * a governor killed before the worktree is made, and one killed after it, both
    leave a record the next call reuses — never a second worktree or branch;
  * a dirty folder is refused and nothing is deleted;
  * a full `wt` class refuses the start, and so does a hole in the reading;
  * a host that does not show the folder back refuses the start and the folder
    and the lease go back;
  * release removes the folder only when its work is on the remote and the tree
    is clean.

Every answer is invented text; the remote is a bare repository in the test's
own temporary folder.

Run: python -m unittest discover -s packages/arguspilot/tests
     -p "test_gov_lane_workspace.py" -v
"""
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

_HERE = Path(__file__).resolve().parent
_PKG = _HERE.parent
_REPO = _PKG.parents[1]
_CORE = _REPO / "core"
for _path in (_HERE, _PKG, str(_PKG / "gov"), _CORE, _CORE / "tests"):
    if str(_path) not in sys.path:
        sys.path.insert(0, str(_path))

import adapter_doubles  # noqa: E402
import gov_kit  # noqa: E402
import interfaces as ifc  # noqa: E402
import lane_workspace  # noqa: E402
import quota  # noqa: E402
import targets as targets_module  # noqa: E402

REAL_GIT = ("C:/Program Files/Git/cmd", "C:/Program Files/Git/mingw64/bin")
BASE_REF = adapter_doubles.BASE_REF
LANE = "s7a/lane-a"
LANE_B = "s7a/lane-b"


def git(args, cwd, check=True):
    run = subprocess.run(["git"] + list(args), cwd=str(cwd),
                         capture_output=True, text=True, encoding="utf-8",
                         errors="replace", timeout=120, env=_git_env())
    if check and run.returncode != 0:
        raise AssertionError("git %s failed: %s"
                             % (" ".join(args), (run.stderr or "").strip()))
    return run


def _git_env():
    env = dict(os.environ)
    env["PATH"] = os.pathsep.join(list(REAL_GIT) + [env.get("PATH", "")])
    env["GIT_AUTHOR_NAME"] = "a fixture"
    env["GIT_AUTHOR_EMAIL"] = "fixture@example.invalid"
    env["GIT_COMMITTER_NAME"] = "a fixture"
    env["GIT_COMMITTER_EMAIL"] = "fixture@example.invalid"
    return env


def _plain(path):
    text = os.path.abspath(str(path))
    try:
        text = os.path.realpath(text)
    except OSError:
        pass
    return os.path.normcase(text)


#: The project's own few files, answered by `Remote` at any commit: a valid
#: rule register (the harness repository's own document, invented text), the AT
#: registry, and the bar's manifest, prepush file and workflow.
_FILES = {
    "docs/controls/rule-register.json":
        (_REPO / "docs" / "controls" / "rule-register.json").read_bytes(),
    "docs/traceability/at-registry.json": b'{"entries": {}}',
    "docs/ab/manifest.json":
        b'{"schema": "bvh.ab.manifest/1", "workflows": ["suites"]}',
    ".bvh/prepush.json":
        b'{"schema": "bvh.prepush/1", "python": "3.10", '
        b'"workflows": {"suites": [".github/workflows/suites.yml"]}, '
        b'"jobs": []}',
    ".github/workflows/suites.yml":
        b"name: suites\non:\n  pull_request:\njobs:\n  suites:\n"
        b"    runs-on: fixture\n    steps:\n      - run: |\n"
        b"          $suites = @(\n"
        b'            "core/tests",\n'
        b'            "packages/arguspilot/tests"\n'
        b"          )\n",
}


class Remote:
    """The code host over a real local bare repository (reads only).

    The settings it states are the fixture's own: a repository whose owner has
    pushed the protections the project's words name. The branch it reads is the
    real one in the bare repository, so the base SHA a start records is the SHA
    the folder is cut at. The project's few files (the rule register, the AT
    registry, the bar's manifest and workflow) are answered as text; any other
    path is read from the repository itself, and one the repository does not
    hold is its stated absence (a 404), named.
    """

    def __init__(self, path):
        self.path = str(path)

    def read_head(self, ref):
        run = git(["rev-parse", "refs/heads/%s" % ref], self.path, check=False)
        sha = (run.stdout or "").strip()
        if run.returncode != 0 or len(sha) != 40:
            raise ifc.InterfaceRefused(
                "CodeHost", "read_head", ifc.ADAPTER_UNKNOWN,
                "the ref %r names no commit in this repository" % (ref,))
        return sha

    def required_checks(self, ref):
        return ["pinned-check", "suites"]

    def runs_for_commit(self, repo, sha):
        return []

    def tree_of(self, rev):
        return "tree-" + str(rev or "")[:12]

    def same_tree(self, left, right):
        return left == right

    def read_blob(self, rev, path):
        """The project's own small files, then the repository's own content.

        A path the repository does not hold at `rev` is the host's stated
        absence (a 404), not a failed read: the G0 gate asks for the owner's
        manifest at the base (AUT-2 R24), and this fixture's base carries none.
        """
        body = _FILES.get(path)
        if body is not None:
            return body
        run = git(["show", "%s:%s" % (rev, path)], self.path, check=False)
        if run.returncode == 0:
            return (run.stdout or "").encode("utf-8")
        missing = ifc.InterfaceRefused(
            "CodeHost", "read_blob", ifc.ADAPTER_UNKNOWN,
            "%r is not in this fixture's repository at %s" % (path, rev))
        missing.not_found = True
        raise missing

    def read_settings(self, ref):
        return [ifc.SettingView("no_direct_push", "present", "owner only"),
                ifc.SettingView("owner_only_merge", "present", "owner only"),
                ifc.SettingView("pr_only", "present", "required"),
                ifc.SettingView("required_checks", "present",
                                "pinned-check\nsuites"),
                ifc.SettingView("no_force_push", "present", "refused"),
                ifc.SettingView("no_deletion", "present", "refused"),
                ifc.SettingView("governor_approval", "present", "1"),
                ifc.SettingView("required_approvals", "present", "1")]

    def list_prs(self, base_ref, state="open"):
        return []

    def pr_state(self, number):
        raise ifc.InterfaceRefused("CodeHost", "pr_state",
                                   ifc.ADAPTER_UNKNOWN,
                                   "this fixture has no pull request %r"
                                   % (number,))

    def read_run(self, run_id):
        raise ifc.InterfaceRefused("CodeHost", "read_run",
                                   ifc.ADAPTER_UNKNOWN,
                                   "this fixture has no run %r" % (run_id,))


class Base(gov_kit.GovCase):
    """One bare remote, one clone, a temporary `wt` root, and the config."""

    def setUp(self):
        super().setUp()
        self.saved_path = os.environ.get("PATH")
        os.environ["PATH"] = os.pathsep.join(
            list(REAL_GIT) + [self.saved_path or ""])
        self.addCleanup(self._restore_path)
        self.world = Path(tempfile.mkdtemp(prefix="lw-", dir=str(self.roots.tmp)))
        self.wt = self.world / "wt"
        self.wt.mkdir(parents=True)
        os.environ["BVH_PATH_WT"] = str(self.wt)
        self.remote = self.make_remote()
        self.checkout = self.make_checkout()
        self.host_folder = self.world / "instances"
        self.guest = []

    def _restore_path(self):
        if self.saved_path is None:
            os.environ.pop("PATH", None)
        else:
            os.environ["PATH"] = self.saved_path
        for process in reversed(self.guest):
            if process.poll() is None:
                process.kill()
                process.wait(timeout=30)

    # -- the world ---------------------------------------------------------
    def make_remote(self):
        remote = self.world / "remote.git"
        git(["init", "--bare", "--quiet", str(remote)], self.world)
        seed = self.world / "seed"
        git(["init", "--quiet", str(seed)], self.world)
        (seed / "README.md").write_text("an invented project\n", encoding="utf-8")
        git(["add", "README.md"], seed)
        git(["commit", "--quiet", "-m", "the base commit"], seed)
        git(["branch", "-M", BASE_REF], seed)
        git(["remote", "add", "origin", str(remote)], seed)
        git(["push", "--quiet", "origin", BASE_REF], seed)
        # the bare repository's default branch is the base: the clone below
        # checks that branch out, not a master the remote does not have
        git(["symbolic-ref", "HEAD", "refs/heads/" + BASE_REF], remote)
        return remote

    def make_checkout(self):
        checkout = self.world / "checkout"
        git(["clone", "--quiet", "--branch", BASE_REF, str(self.remote),
             str(checkout)], self.world)
        return checkout

    def base_sha(self):
        return Remote(self.remote).read_head(BASE_REF)

    def start_host(self, other_workspace=False):
        argv = [sys.executable, "-X", "utf8",
                str(_HERE / "smoke" / "host_server.py"),
                "--instances", str(self.host_folder)]
        if other_workspace:
            argv.append("--other-workspace")
        process = subprocess.Popen(
            argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=subprocess.PIPE, text=True, encoding="utf-8",
            cwd=str(_REPO), env=self.child_env())
        self.guest.append(process)
        ready = json.loads(process.stdout.readline())
        self.assertTrue(ready.get("ready"), ready)
        return process

    def child_env(self):
        env = dict(os.environ)
        env["PATH"] = os.pathsep.join(
            list(REAL_GIT) + [env.get("PATH", "")])
        env.pop("PYTHONPYCACHEPREFIX", None)
        env["PYTHONDONTWRITEBYTECODE"] = "1"
        return env

    def governor(self, **over):
        over.setdefault("repo_checkout", str(self.checkout))
        over.setdefault("fake_host", str(self.host_folder))
        over.setdefault("targets", [self.lane_target()])
        governor = super().governor(**over)
        governor._raw_code_host = Remote(self.remote)
        return governor

    @staticmethod
    def lane_target(lane=LANE, key="t-1"):
        return dict(gov_kit.TARGET, key=key, lane=lane)

    def target(self, lane=LANE, key="t-1"):
        return targets_module.read(self.lane_target(lane, key))

    def record_a_reading(self, governor, **over):
        """The tick records one before dispatch; a direct call does the same."""
        governor.meter().record_reading(gov_kit.reading(**over),
                                        at=governor.now())

    def prepare(self, governor, lane=LANE, key="t-1"):
        return lane_workspace.prepare(governor, self.target(lane, key),
                                      "lease-" + lane.replace("/", "-"),
                                      at="2026-12-26T00:00:00Z")

    def worktrees(self):
        """The linked worktrees only: `git worktree list` names the clone too."""
        text = git(["worktree", "list", "--porcelain"], self.checkout).stdout
        mine = _plain(self.checkout)
        out = []
        for line in text.splitlines():
            if not line.startswith("worktree "):
                continue
            path = line.split(" ", 1)[1]
            if _plain(path) != mine:
                out.append(_plain(path))
        return out

    def held_worktrees(self, governor):
        return [one for one in governor.leases().held()
                if str(getattr(one, "kind", "")) == "worktree"]

    @staticmethod
    def started(report):
        return [one for one in (report.dispatch.get("started") or ())
                if one.get("state") == "started"]

    @staticmethod
    def refused(report):
        return [one for one in (report.dispatch.get("refused") or ())
                if one.get("state") == "refused"]


class Start(Base):
    """The tick places the lane; the lease, the branch and the record agree."""

    def test_a_start_places_the_lane_in_its_own_folder(self):
        self.start_host()
        governor = self.governor()
        report = self.tick(governor)
        started = self.started(report)
        self.assertEqual(len(started), 1, report.dispatch)
        one = started[0]
        self.assertEqual(one["workspace"]["state"], "prepared")
        folder = one["workspace"]["path"]
        self.assertTrue(os.path.isdir(folder), folder)
        self.assertEqual(os.path.basename(folder), "s7a-lane-a")
        self.assertEqual(one["assignment"]["branch"], "step/" + LANE)
        self.assertEqual(one["assignment"]["worktree"], folder)
        self.assertEqual(one["workspace"]["base_sha"], self.base_sha())
        held = self.held_worktrees(governor)
        self.assertEqual(len(held), 1, held)
        self.assertEqual(held[0].scope, LANE)
        self.assertEqual(self.worktrees(), [_plain(folder)])

    def test_two_lanes_of_one_repo_take_two_folders(self):
        self.start_host()
        governor = self.governor()
        started = self.started(self.tick(governor))
        self.assertEqual(len(started), 1)
        first = started[0]["workspace"]["path"]
        second = self.prepare(governor, LANE_B, "t-2")["path"]
        self.assertNotEqual(first, second)
        self.assertTrue(os.path.isdir(first))
        self.assertTrue(os.path.isdir(second))
        self.assertEqual(self.worktrees(), [_plain(first), _plain(second)])
        held = {one.scope: one for one in self.held_worktrees(governor)}
        self.assertEqual(sorted(held), [LANE, LANE_B])

    def test_a_host_that_does_not_confirm_the_folder_refuses_the_start(self):
        self.start_host(other_workspace=True)
        governor = self.governor()
        report = self.tick(governor)
        refused = self.refused(report)
        self.assertEqual(len(refused), 1, report.dispatch)
        self.assertEqual(refused[0]["code"], ifc.HEAD_MOVED)
        self.assertIn("did not confirm", refused[0]["detail"])
        self.assertEqual(refused[0]["back"]["workspace"]["state"], "abandoned")
        self.assertEqual(refused[0]["back"]["session"]["state"], "done", refused[0]["back"]["session"])
        self.assertEqual(governor.leases().held_slots(), [])
        self.assertEqual(self.held_worktrees(governor), [])
        self.assertEqual(self.worktrees(), [])
        self.assertEqual(git(["branch", "--list", "step/" + LANE],
                             self.checkout).stdout.strip(), "")

    def test_an_order_refused_after_the_bind_closes_the_session_and_gives_back(self):
        self.start_host()
        governor = self.governor()
        import lane_order
        real = lane_order.text

        def refused(governor_, target, plan=None, run=None, sid=None):
            raise lane_order.LaneOrderRefused("order_no_tests",
                                              "the test's order")
        lane_order.text = refused
        try:
            report = self.tick(governor)
        finally:
            lane_order.text = real
        rows = self.refused(report)
        self.assertEqual(len(rows), 1, report.dispatch)
        self.assertEqual(rows[0]["code"], "order_no_tests")
        self.assertEqual(rows[0]["back"]["workspace"]["state"], "abandoned")
        self.assertEqual(rows[0]["back"]["session"]["state"], "done", rows[0]["back"]["session"])
        self.assertEqual(governor.leases().held_slots(), [])
        self.assertEqual(self.held_worktrees(governor), [])
        self.assertEqual(self.worktrees(), [])


class Kill(Base):
    """A governor killed between the record and the act reuses what it left."""

    def child(self, stop_at):
        config = self.roots.config(targets=[self.lane_target()],
                                   repo_checkout=str(self.checkout),
                                   fake_host=str(self.host_folder))
        path = self.world / ("child-%s.json" % stop_at)
        path.write_text(json.dumps(config), encoding="utf-8")
        marker = self.world / ("marker-%s" % stop_at)
        script = self.world / ("child-%s.py" % stop_at)
        script.write_text(CHILD % {"repo": str(_REPO), "config": str(path),
                                   "stop_at": stop_at, "marker": str(marker),
                                   "remote": str(self.remote)},
                          encoding="utf-8")
        process = subprocess.Popen(
            [sys.executable, "-X", "utf8", str(script)],
            cwd=str(_REPO), env=self.child_env(),
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
            encoding="utf-8")
        self.guest.append(process)
        deadline = time.time() + 120
        while time.time() < deadline:
            if marker.exists():
                process.kill()
                process.wait(timeout=30)
                return
            if process.poll() is not None:
                self.fail("the child ended before its stop point: %s"
                          % (process.stderr.read()[-1200:],))
            time.sleep(0.1)
        process.kill()
        self.fail("the child never reached %r" % (stop_at,))

    def test_a_kill_before_the_worktree_reuses_the_intent_and_the_lease(self):
        self.child("worktree")
        governor = self.governor()
        self.record_a_reading(governor)
        made = self.prepare(governor)
        self.assertEqual(made["state"], "prepared")
        self.assertEqual(len(self.held_worktrees(governor)), 1)
        self.assertEqual(self.worktrees(), [_plain(made["path"])])
        again = self.prepare(governor)
        self.assertEqual(again["state"], "reused")
        self.assertEqual(again["lease_id"], made["lease_id"])
        self.assertEqual(self.worktrees(), [_plain(made["path"])])
        self.assertEqual(git(["rev-parse", "step/" + LANE],
                             self.checkout).stdout.strip(), self.base_sha())

    def test_a_kill_after_the_worktree_reuses_the_folder(self):
        self.child("prepared")
        governor = self.governor()
        self.record_a_reading(governor)
        again = self.prepare(governor)
        self.assertEqual(again["state"], "reused")
        self.assertEqual(self.worktrees(), [_plain(again["path"])])
        self.assertEqual(len(self.held_worktrees(governor)), 1)


class Caps(Base):
    """A full `wt` class, and a hole in the reading, both refuse a start."""

    def test_a_full_wt_class_refuses_the_start_and_the_prepare(self):
        self.start_host()
        governor = self.governor()
        import tick as tick_module
        real = tick_module.reading_now
        full = gov_kit.reading(wt_bytes=quota.CLASS_CAPS["wt"])

        def reading(*args, **kwargs):
            return dict(full)
        tick_module.reading_now = reading
        try:
            report = self.tick(governor)
        finally:
            tick_module.reading_now = real
        self.assertTrue((report.cap.get("decision") or {}).get("paused"),
                        report.cap)
        self.assertEqual(self.started(report), [])
        self.assertEqual(self.worktrees(), [])
        with self.assertRaises(lane_workspace.WorkspaceRefused) as caught:
            self.prepare(governor)
        self.assertEqual(caught.exception.code, ifc.POLICY_REFUSED)
        self.assertIn("exceeds the cap", caught.exception.detail)

    def test_no_reading_refuses_the_prepare(self):
        governor = self.governor()
        with self.assertRaises(lane_workspace.WorkspaceRefused) as caught:
            self.prepare(governor)
        self.assertEqual(caught.exception.code, ifc.ADAPTER_UNKNOWN)
        self.assertIn("no reading", caught.exception.detail)
        self.assertEqual(self.worktrees(), [])


class Release(Base):
    """The lease goes back; the folder only when its work is on the remote."""

    def parked(self):
        governor = self.governor()
        self.record_a_reading(governor)
        made = self.prepare(governor)
        return governor, made

    def test_a_dirty_folder_keeps_the_folder_and_its_lease(self):
        governor, made = self.parked()
        (Path(made["path"]) / "an-edit.txt").write_text("work\n",
                                                         encoding="utf-8")
        kept = lane_workspace.release(governor, LANE)
        self.assertEqual(kept["state"], "released")
        self.assertEqual(kept["folder"], "kept")
        self.assertIn("changes", kept["reason"])
        self.assertTrue(os.path.isdir(made["path"]))
        # the store does not release a worktree lease while its folder stands
        self.assertEqual(len(self.held_worktrees(governor)), 1)
        # abandon still refuses a dirty folder: nothing is deleted with work in it
        with self.assertRaises(lane_workspace.WorkspaceRefused) as caught:
            lane_workspace.abandon(governor, LANE)
        self.assertEqual(caught.exception.code, ifc.REQUEST_INVALID)
        self.assertTrue(os.path.isdir(made["path"]))

    def test_release_removes_only_a_pushed_clean_folder(self):
        governor, made = self.parked()
        # no remote branch yet: the folder's work is not provably there
        early = lane_workspace.release(governor, LANE)
        self.assertEqual(early["folder"], "kept")
        self.assertIn("not there", early["reason"])
        (Path(made["path"]) / "a-change.txt").write_text("work\n",
                                                         encoding="utf-8")
        git(["add", "a-change.txt"], made["path"])
        git(["commit", "--quiet", "-m", "an invented change"], made["path"])
        git(["push", "--quiet", "origin", "step/" + LANE], made["path"])
        gone = lane_workspace.release(governor, LANE)
        self.assertEqual(gone["state"], "released")
        self.assertEqual(gone["folder"], "removed")
        self.assertFalse(os.path.isdir(made["path"]))
        self.assertEqual(self.held_worktrees(governor), [])
        self.assertEqual(self.worktrees(), [])


class PrHost(Remote):
    """The fixture's bare-repo code host, with the lane's pull request.

    `read_head` is the real bare repository (so the SHA the ask verifies is the
    one that was pushed); the PR is the row a code host states for that branch.
    """

    def __init__(self, path, head_ref="step/" + LANE, number=7):
        super().__init__(path)
        self.head_ref = head_ref
        self.number = int(number)

    def _pr(self):
        return ifc.PrView(
            repo="example/assignment", number=self.number,
            head_ref=self.head_ref, head_sha=self.read_head(self.head_ref),
            base_ref=BASE_REF, base_sha=self.read_head(BASE_REF),
            author_id="agent-bot", state="open", mergeable=True,
            merge_sha=None, approvals=(), checks=())

    def list_prs(self, base_ref):
        return [self._pr()] if str(base_ref) == BASE_REF else []

    def pr_state(self, number):
        return self._pr()


class Asked(Base):
    """STO-2's leftover folder at the Done ask, through real ticks.

    A lane whose folder still holds work the remote does not is refused
    `LEASE_HELD` by name and the folder is untouched; pushed work releases the
    folder through the shipped caller and the Done ask is recorded; a release
    done before a kill is completed by the next tick, with one ask.
    """

    def start(self, governor=None):
        self.start_host()
        governor = governor or self.governor()
        report = self.tick(governor)
        started = [one for one in (report.dispatch.get("started") or ())
                   if one.get("state") == "started"]
        self.assertTrue(started, report.dispatch)
        sid = started[0]["session_id"]
        folder = Path(lane_workspace.folder_path(governor, LANE))
        self.assertTrue(folder.is_dir(), "the start made no folder: %s" % folder)
        return governor, sid, folder

    def commit(self, folder, name, push=False):
        (folder / name).write_text("an invented change\n", encoding="utf-8")
        git(["add", name], folder)
        git(["commit", "--quiet", "-m", "the change %s" % name], folder)
        if push:
            git(["push", "--quiet", "origin", "HEAD:refs/heads/step/" + LANE],
                folder)

    def close(self, governor, sid):
        """The session-end marker the close reads (S3's own shape)."""
        import state_schema
        folder = self.roots.tmp / sid
        folder.mkdir(parents=True, exist_ok=True)
        log = folder / "wire.jsonl"
        log.write_text('{"type": "context.append_message", "message": '
                       '{"role": "user", "id": "m-1", "content": "hello"}}\n',
                       encoding="utf-8")
        trace = folder / "trace.db"
        state_schema.open_trace(trace, create=True).close()
        marker = Path(self.roots.state) / "ended" / ("%s.json" % sid)
        marker.parent.mkdir(parents=True, exist_ok=True)
        marker.write_text(json.dumps({"sid": sid, "log": str(log),
                                      "trace": str(trace)}), encoding="utf-8")
        return marker

    def asks(self):
        import dispatch
        return [one for one in dispatch.asks(self.conn).values()
                if one.get("state") == "open"]

    def ask_item(self, sid):
        rows = self.conn.execute(
            "SELECT payload FROM events WHERE entity_type='close_ask' AND "
            "entity_id=? ORDER BY seq", (sid,)).fetchall()
        return [json.loads(one[0] or "{}") for one in rows][-1]

    def settle(self, governor, sid, waits=3):
        """Ticks until the ask item is decided or the waits run out."""
        reports = []
        for _index in range(waits):
            reports.append(self.tick(governor))
            item = self.ask_item(sid)
            if item.get("state") not in ("pending", None):
                break
        return reports

    def test_a_folder_with_unpushed_work_refuses_the_ask_by_name(self):
        governor, sid, folder = self.start()
        self.commit(folder, "pushed.txt", push=True)
        self.commit(folder, "unpushed.txt")     # this one is on no remote
        governor._raw_code_host = PrHost(self.remote)
        self.close(governor, sid)
        report = self.tick(governor)            # close, then the ask's attempt
        waiting = [one for one in (report.asks or {}).get("waiting") or ()
                   if one.get("sid") == sid]
        self.assertTrue(waiting, report.asks)
        self.assertEqual(waiting[0].get("code"), ifc.LEASE_HELD, waiting)
        self.assertIn("worktree lease", str(waiting[0].get("detail")), waiting)
        self.assertIn(LANE, str(waiting[0].get("lane")), waiting)
        item = self.ask_item(sid)
        self.assertEqual(item.get("state"), "pending",
                         "a refused ask was recorded as made: %s" % (item,))
        self.assertEqual(self.asks(), [], self.asks())
        self.assertTrue(folder.is_dir(), "the folder was deleted with work in it")
        self.assertTrue((folder / "unpushed.txt").is_file(),
                        "the folder's work was touched")
        self.assertEqual(len(self.held_worktrees(governor)), 1,
                         "the lease went while the folder stands")
        # the next tick tries again and is refused again: the folder stays
        again = self.tick(governor)
        self.assertTrue([one for one in (again.asks or {}).get("waiting") or ()
                         if one.get("sid") == sid], again.asks)
        self.assertTrue(folder.is_dir())
        self.assertEqual(self.asks(), [])

    def test_pushed_work_releases_the_folder_and_records_the_ask(self):
        governor, sid, folder = self.start()
        self.commit(folder, "pushed.txt", push=True)
        governor._raw_code_host = PrHost(self.remote)
        self.close(governor, sid)
        self.settle(governor, sid)
        item = self.ask_item(sid)
        self.assertEqual(item.get("state"), "asked", item)
        asks = self.asks()
        self.assertEqual(len(asks), 1, asks)
        self.assertFalse(folder.is_dir(),
                         "the folder stayed after its work was pushed")
        self.assertEqual(self.held_worktrees(governor), [])
        self.assertEqual(self.worktrees(), [])
        self.tick(governor)                 # a further tick adds no second ask
        self.assertEqual(len(self.asks()), 1, self.asks())

    def test_a_kill_between_release_and_ask_is_completed_by_one_ask(self):
        """The state a kill between the two leaves: released, and not asked.

        The ask's own order is release, then the Done ask. Here the ask's second
        half cannot be made (the code host states no pull request yet), so the
        tick releases the folder and leaves the item pending — the state a kill
        between the two acts leaves. The next tick, with the promise kept,
        records the ask once.
        """
        governor, sid, folder = self.start()
        self.commit(folder, "pushed.txt", push=True)
        self.close(governor, sid)
        self.tick(governor)               # released, and the ask cannot be made
        self.assertFalse(folder.is_dir(),
                         "the pushed folder was not released")
        self.assertEqual(self.held_worktrees(governor), [])
        item = self.ask_item(sid)
        self.assertEqual(item.get("state"), "pending", item)
        self.assertEqual(self.asks(), [], self.asks())
        governor._raw_code_host = PrHost(self.remote)
        self.tick(governor)               # the next tick completes the ask
        item = self.ask_item(sid)
        self.assertEqual(item.get("state"), "asked", item)
        self.assertEqual(len(self.asks()), 1, self.asks())
        self.tick(governor)
        self.assertEqual(len(self.asks()), 1, "a second ask was recorded")


CHILD = '''\
import json, sys, time
sys.path.insert(0, r"%(repo)s/packages/arguspilot/gov")
sys.path.insert(0, r"%(repo)s/packages/arguspilot")
sys.path.insert(0, r"%(repo)s/packages/arguspilot/tests")
sys.path.insert(0, r"%(repo)s/core")
sys.path.insert(0, r"%(repo)s/core/tests")
import gov_kit, lane_workspace, targets as targets_module, tick
import test_gov_lane_workspace as fixture

config = json.loads(open(r"%(config)s", encoding="utf-8").read())
governor = tick.Governor(config)
governor._raw_code_host = fixture.Remote(r"%(remote)s")
governor.meter().record_reading(gov_kit.reading(), at=governor.now())
target = targets_module.read(config["targets"][0])
real_git = lane_workspace.git
real_event = lane_workspace._event

def slow_git(args, cwd):
    if list(args)[:2] == ["worktree", "add"]:
        open(r"%(marker)s", "w").write("here")
        time.sleep(300)
    return real_git(args, cwd)

def slow_event(governor, lane, at, body):
    if body.get("state") == "prepared":
        open(r"%(marker)s", "w").write("here")
        time.sleep(300)
    return real_event(governor, lane, at, body)

if r"%(stop_at)s" == "worktree":
    lane_workspace.git = slow_git
else:
    lane_workspace._event = slow_event
lane_workspace.prepare(governor, target, "lease-kill", at="2026-12-26T00:00:00Z")
'''


class Restart(Base):
    """A lane whose session was lost starts again on what it made."""

    def test_a_committed_lane_reuses_its_folder_and_names_uncommitted_work(self):
        governor = self.governor()
        self.record_a_reading(governor)
        made = self.prepare(governor)
        self.assertEqual(made["state"], "prepared")
        (Path(made["path"]) / "a-change.txt").write_text("work\n",
                                                         encoding="utf-8")
        git(["add", "a-change.txt"], made["path"])
        git(["commit", "--quiet", "-m", "an invented change"], made["path"])
        again = self.prepare(governor)
        self.assertEqual(again["state"], "reused")
        self.assertEqual(again["base_sha"], made["base_sha"])
        self.assertEqual(again["dirty"], "")
        self.assertEqual(self.worktrees(), [_plain(made["path"])])
        head = git(["rev-parse", "HEAD"], made["path"]).stdout.strip()
        self.assertNotEqual(head, self.base_sha())
        # uncommitted work stays and is named in the start's record
        (Path(made["path"]) / "an-edit.txt").write_text("work\n",
                                                        encoding="utf-8")
        third = self.prepare(governor)
        self.assertEqual(third["state"], "reused")
        self.assertIn("an-edit.txt", third["dirty"])
        self.assertTrue((Path(made["path"]) / "an-edit.txt").is_file())

    def test_a_folder_off_its_base_is_refused(self):
        governor = self.governor()
        self.record_a_reading(governor)
        made = self.prepare(governor)
        git(["reset", "--hard", "HEAD~0"], made["path"])
        # a folder on another branch is not this lane's
        git(["checkout", "--quiet", "-b", "another"], made["path"])
        with self.assertRaises(lane_workspace.WorkspaceRefused) as caught:
            self.prepare(governor)
        self.assertEqual(caught.exception.code, ifc.HEAD_MOVED)


class SecondRound(Base):
    """A branch that survives a release is attached, never made again."""

    def test_a_released_lane_starts_again_on_its_branch(self):
        governor = self.governor()
        self.record_a_reading(governor)
        made = self.prepare(governor)
        (Path(made["path"]) / "a-change.txt").write_text("work\n",
                                                         encoding="utf-8")
        git(["add", "a-change.txt"], made["path"])
        git(["commit", "--quiet", "-m", "an invented change"], made["path"])
        git(["push", "--quiet", "origin", "step/" + LANE], made["path"])
        lane_workspace.release(governor, LANE)
        self.assertFalse(os.path.isdir(made["path"]))
        self.assertEqual(
            git(["rev-parse", "refs/heads/step/" + LANE],
                self.checkout).stdout.strip(),
            Remote(self.remote).read_head("step/" + LANE))
        again = self.prepare(governor)
        self.assertEqual(again["state"], "prepared")
        self.assertTrue(os.path.isdir(again["path"]))
        self.assertEqual(
            git(["rev-parse", "HEAD"], again["path"]).stdout.strip(),
            Remote(self.remote).read_head("step/" + LANE))
        self.assertEqual(self.worktrees(), [_plain(again["path"])])

    def test_a_branch_left_by_a_kill_before_its_folder_is_attached(self):
        base = self.base_sha()
        git(["branch", "step/" + LANE, base], self.checkout)
        governor = self.governor()
        self.record_a_reading(governor)
        made = self.prepare(governor)
        self.assertEqual(made["state"], "prepared")
        self.assertEqual(self.worktrees(), [_plain(made["path"])])

    def test_a_branch_ahead_of_the_remote_is_refused(self):
        governor = self.governor()
        self.record_a_reading(governor)
        made = self.prepare(governor)
        (Path(made["path"]) / "a-change.txt").write_text("work\n",
                                                         encoding="utf-8")
        git(["add", "a-change.txt"], made["path"])
        git(["commit", "--quiet", "-m", "an invented change"], made["path"])
        git(["push", "--quiet", "origin", "step/" + LANE], made["path"])
        lane_workspace.release(governor, LANE)
        # a commit the remote does not have: the lane's folder is not put back
        (Path(self.checkout) / "another.txt").write_text("work\n",
                                                         encoding="utf-8")
        git(["checkout", "--quiet", "step/" + LANE], self.checkout)
        (Path(self.checkout) / "another.txt").write_text("work\n",
                                                         encoding="utf-8")
        git(["add", "another.txt"], self.checkout)
        git(["commit", "--quiet", "-m", "an unpushed change"], self.checkout)
        with self.assertRaises(lane_workspace.WorkspaceRefused) as caught:
            self.prepare(governor)
        self.assertEqual(caught.exception.code, ifc.HEAD_MOVED)
        self.assertEqual(self.worktrees(), [])


class Lease(Base):
    """The lease outlives the tick process and the 24 hours while the folder stands."""

    def tick_child(self, at=None):
        config = self.roots.config(targets=[self.lane_target()],
                                   repo_checkout=str(self.checkout),
                                   fake_host=str(self.host_folder))
        path = self.world / ("tick-%s.json" % (len(self.guest),))
        path.write_text(json.dumps(config), encoding="utf-8")
        script = self.world / ("tick-%s.py" % (len(self.guest),))
        script.write_text(TICK_CHILD % {"repo": str(_REPO), "config": str(path),
                                        "at": at or ""},
                          encoding="utf-8")
        done = subprocess.run(
            [sys.executable, "-X", "utf8", str(script)], cwd=str(_REPO),
            capture_output=True, text=True, encoding="utf-8", timeout=300,
            env=self.child_env())
        self.assertEqual(done.returncode, 0, done.stderr[-1200:])
        return json.loads(done.stdout)

    def held_leases(self):
        import lease_store
        store = lease_store.LeaseStore(self.roots.db)
        try:
            return [one for one in store.held()
                    if str(getattr(one, "kind", "")) == "worktree"]
        finally:
            store.close()

    def test_the_lease_outlives_the_process_and_the_day(self):
        self.start_host()
        # the kit's owner plan in the store (the children read it back)
        seed = self.governor()
        seed.close()
        one = self.tick_child()
        started = [row for row in (one.get("dispatch") or {}).get("started") or ()
                   if row.get("state") == "started"]
        self.assertEqual(len(started), 1, one.get("dispatch"))
        folder = started[0]["workspace"]["path"]
        held = self.held_leases()
        self.assertEqual(len(held), 1, held)
        lease_id = held[0].lease_id
        # a second tick, a new process: the lease is still the one it was
        two = self.tick_child()
        self.assertTrue((two.get("dispatch") or {}).get("state"))
        after = self.held_leases()
        self.assertEqual([one.lease_id for one in after], [lease_id])
        self.assertEqual(self.worktrees(), [_plain(folder)])
        # a tick past the 24-hour end: the folder stands, so the lease stays
        three = self.tick_child(at="2026-12-27T01:00:00Z")
        self.assertTrue((three.get("dispatch") or {}).get("state"))
        late = self.held_leases()
        self.assertEqual([one.lease_id for one in late], [lease_id])
        self.assertEqual(self.worktrees(), [_plain(folder)])
        # and the lane keeps its folder: the next prepare reuses them
        governor = self.governor()
        again = self.prepare(governor)
        self.assertEqual(again["state"], "reused")
        self.assertEqual(again["lease_id"], lease_id)


class NoFolder(Base):
    """No checkout is no start, by name, whatever the family."""

    def test_a_start_without_a_checkout_is_refused_by_name(self):
        self.start_host()
        governor = self.governor(repo_checkout=None)
        report = self.tick(governor)
        refused = self.refused(report)
        self.assertEqual(len(refused), 1, report.dispatch)
        self.assertEqual(refused[0]["code"], "order_no_folder")
        self.assertIn("no start without one", refused[0]["detail"])
        self.assertEqual(self.worktrees(), [])


class ForwardSlashes(Base):
    """The live app answers the folder as it was sent; normcase compares it."""

    def test_a_folder_sent_with_forward_slashes_confirms(self):
        self.start_host()
        governor = self.governor()
        folder = lane_workspace.folder_path(governor, LANE)
        sent = folder.replace("\\", "/")
        self.assertIn("/", sent)
        created = governor.host.create(LANE, ">> " + LANE,
                                       workspace_root=sent)
        record = governor.host.session(created.session_id)
        self.assertEqual(record.cwd, sent)
        self.assertRegex(record.workspace_id,
                         r"^wd_[a-z0-9._-]+_[0-9a-f]{12}$")
        confirmed = lane_workspace.confirm(governor.host, created.session_id,
                                           folder)
        self.assertEqual(confirmed["state"], "confirmed")


TICK_CHILD = '''\
import json, sys
sys.path.insert(0, r"%(repo)s/packages/arguspilot/gov")
sys.path.insert(0, r"%(repo)s/packages/arguspilot")
sys.path.insert(0, r"%(repo)s/packages/arguspilot/tests")
sys.path.insert(0, r"%(repo)s/core")
sys.path.insert(0, r"%(repo)s/core/tests")
import gov, gov_kit, interfaces as ifc, tick

gov.register("seats", lambda target, *, models=None, lock=None, observed=None: {
    "ok": True, "model": (models or ["fake/one"])[0], "state": "passed",
    "reason": "the test's", "lock": "checked", "observed": True})
config = json.loads(open(r"%(config)s", encoding="utf-8").read())
stamp = r"%(at)s"
governor = tick.Governor(config, at=stamp) if stamp else tick.Governor(config)
# the kit's one place: the fixture's tracker states the project's own words,
# and holds the owner plan the store already records
gov_kit.GovCase._settings_present(governor._raw_tracker, config.get("project"),
                                  governor._raw_code_host)
for document in config.get("targets") or ():
    ticket = (document or {}).get("tracker_ticket")
    if ticket:
        governor._raw_tracker.plans[ticket] = ifc.PlanView(
            gov_kit.KIT_PLAN["locator"], gov_kit.KIT_PLAN["digest"],
            gov_kit.KIT_PLAN["version"], gov_kit.KIT_PLAN["body"])
try:
    print(json.dumps(governor.run_tick().as_dict()))
finally:
    governor.close()
'''


if __name__ == "__main__":
    unittest.main()
