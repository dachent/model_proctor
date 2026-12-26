#!/usr/bin/env python3
"""WIRE-D: the bar calls the train.

Shown here through the shipped entry points: `Hook.tick` over the governor's
**config file** (JSON round-tripped, the s5d scene's shape) runs `bar.train` when
the config names a train branch — the shipped script `core/merge_train.py` over a
real bare repository, never a merge into main, a train without the App identity
named as that part's own state, never a regeneration inside the governor, and a
merge outside the train paged once. The approval settle's own test is
`test_bar_approval_settle.py`.

Run: python -m unittest discover -s packages/arguspilot/tests -p "test_wire_d.py" -v
"""
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

_HERE = Path(__file__).resolve().parent
if str(_HERE) not in sys.path:
    sys.path.insert(0, str(_HERE))

import gov_kit  # noqa: E402

REPO = str(_HERE.parent.parent.parent)
GOV = str(_HERE.parent / "gov")
CORE = str(_HERE.parent.parent.parent / "core")
BAR = str(_HERE.parent / "bar")
for _path in (GOV, CORE, BAR, str(_HERE.parent)):
    if _path not in sys.path:
        sys.path.insert(0, _path)

import approval  # noqa: E402
import bar_hook  # noqa: E402
import interfaces as ifc  # noqa: E402
import refusal  # noqa: E402

PYTHON = sys.executable


def git(folder, *argv):
    done = subprocess.run(["git", "-C", folder] + list(argv),
                          capture_output=True, text=True, timeout=120)
    if done.returncode != 0:
        raise AssertionError("git %s: %s" % (" ".join(argv), done.stderr))
    return done.stdout.strip()


class Pr:
    """The little a train tick and a PR list need."""

    def __init__(self, number, head_ref, head_sha, state="open", base_ref="t"):
        self.number = number
        self.head_ref = head_ref
        self.head_sha = head_sha
        self.state = state
        self.base_ref = base_ref
        self.base_sha = "b" * 40
        self.author_id = "1"
        self.approvals = ()
        self.mergeable = True
        self.merge_sha = "c" * 40


class Host:
    """A code host's reads for one branch, and no writes."""

    def __init__(self, prs):
        self.prs = list(prs)
        self.reads = []

    def list_prs(self, base_ref):
        self.reads.append(("list_prs", base_ref))
        return list(self.prs)

    def pr_state(self, number):
        for one in self.prs:
            if one.number == int(number):
                return one
        raise ifc.InterfaceRefused("CodeHost", "pr_state", ifc.ADAPTER_UNKNOWN,
                                   "no such PR")

    def read_settings(self, ref):
        return ()


class Page:
    """The hook's page sink, with `pages.page`'s one-key-one-page rule."""

    def __init__(self):
        self.keys = []

    def __call__(self, reason, key):
        self.keys.append((getattr(reason, "code", ""), key))
        return reason


def bare_repo(folder):
    """A bare remote with a base branch and one PR branch, pushed."""
    remote = os.path.join(folder, "remote.git")
    os.makedirs(remote)
    git(remote, "init", "--bare", "-q")
    work = os.path.join(folder, "work")
    os.makedirs(work)
    git(work, "init", "-q", "-b", "integration/t")
    git(work, "config", "user.email", "seed@example.invalid")
    git(work, "config", "user.name", "seed")
    Path(work, "README.md").write_text("base\n", encoding="utf-8")
    git(work, "add", "-A")
    git(work, "commit", "-q", "-m", "base")
    git(work, "remote", "add", "origin", remote)
    git(work, "push", "-q", "origin", "integration/t")
    git(work, "checkout", "-q", "-b", "pr/1")
    Path(work, "src.py").write_text("print('ok')\n", encoding="utf-8")
    git(work, "add", "-A")
    git(work, "commit", "-q", "-m", "one change")
    git(work, "push", "-q", "origin", "pr/1")
    return remote, git(work, "rev-parse", "HEAD")


class TrainTick(gov_kit.GovCase):
    """The config's `train` block, through `build()` and one `Hook.tick`."""

    def host_with(self, prs):
        return Host(prs)

    def hook(self, host, train, *, state_root=None):
        body = {"db": str(self.roots.db), "bar": {
            "account": "acct-gov", "bases": [], "refs": [], "train": train}}
        config = json.loads(json.dumps(body))
        return bar_hook.build(config, host=host,
                              state_root=str(state_root or self.roots.state),
                              conn=self.conn)

    def wait(self, hook, seconds=60):
        """Wait for the script this hook started to end (the tick never waits)."""
        import time
        deadline = time.time() + seconds
        while getattr(getattr(hook, "_train_proc", None), "poll", lambda: 0)() is None:
            if time.time() > deadline:
                self.fail("the train script did not end")
            time.sleep(0.1)

    def test_the_train_runs_the_shipped_script(self):
        folder = tempfile.mkdtemp(prefix="wire-d-train-")
        remote, sha = bare_repo(folder)
        work = os.path.join(folder, "scratch")
        os.makedirs(work)
        host = self.host_with([Pr(1, "refs/heads/pr/1", sha)])
        hook = self.hook(host, {"branch": "integration/t", "app": "svc-bvh-gov",
                                "remote": remote, "work": work,
                                "run_cmd": "python -c pass", "land": False})
        first = hook.tick(now=1000.0)
        self.assertEqual(first["train"]["state"], "started", first["train"])
        self.wait(hook)
        second = hook.tick(now=1060.0)
        report = second["train"]
        self.assertEqual(report["base_ref"], "integration/t")
        self.assertTrue(report.get("dry_run"), report)
        queue = os.path.join(str(self.roots.state), "train-queue.json")
        with open(queue, encoding="utf-8") as handle:
            self.assertEqual(json.load(handle)["prs"][0]["number"], 1)

    def test_main_is_never_the_train_branch(self):
        host = self.host_with([])
        hook = self.hook(host, {"branch": "main", "app": "svc-bvh-gov",
                                "remote": "r", "work": "w", "run_cmd": "x"})
        page = Page()
        hook.page = page
        out = hook.tick(now=1000.0)
        self.assertEqual(out["train"]["refused"]["code"], "train_main_refused")
        self.assertEqual([code for code, _key in page.keys],
                         ["train_main_refused"])

    def test_no_app_identity_is_a_named_state_of_the_train(self):
        host = self.host_with([])
        hook = self.hook(host, {"branch": "integration/t", "remote": "r",
                                "work": "w", "run_cmd": "x"})
        page = Page()
        hook.page = page
        out = hook.tick(now=1000.0)
        self.assertEqual(out["train"]["refused"]["code"],
                         "train_identity_unknown")
        self.assertIsNone(out["refused"], "the rest of the tick goes on")
        self.assertEqual([code for code, _key in page.keys],
                         ["train_identity_unknown"])

    def test_a_regeneration_inside_the_governor_is_refused(self):
        host = self.host_with([])
        hook = self.hook(host, {"branch": "integration/t", "app": "svc-bvh-gov",
                                "remote": "r", "work": "w", "run_cmd": "x",
                                "derived": True})
        saved = os.environ.get("BVH_GOVERNOR_PID")
        os.environ["BVH_GOVERNOR_PID"] = str(os.getpid())
        try:
            page = Page()
            hook.page = page
            out = hook.tick(now=1000.0)
        finally:
            if saved is None:
                os.environ.pop("BVH_GOVERNOR_PID", None)
            else:
                os.environ["BVH_GOVERNOR_PID"] = saved
        self.assertEqual(out["train"]["refused"]["code"],
                         "regenerated_in_governor")
        self.assertEqual([code for code, _key in page.keys],
                         ["regenerated_in_governor"])

    def test_a_merge_outside_the_train_is_paged_once(self):
        folder = tempfile.mkdtemp(prefix="wire-d-outside-")
        remote, sha = bare_repo(folder)
        work = os.path.join(folder, "scratch")
        os.makedirs(work)
        merged = Pr(9, "refs/heads/pr/9", "9" * 40, state="merged")
        open_one = Pr(1, "refs/heads/pr/1", sha)
        host = self.host_with([open_one, merged])
        hook = self.hook(host, {"branch": "integration/t", "app": "svc-bvh-gov",
                                "remote": remote, "work": work,
                                "run_cmd": "python -c pass", "land": False})
        page = Page()
        hook.page = page
        hook.tick(now=1000.0)
        self.wait(hook)
        first = hook.tick(now=1060.0)
        second = hook.tick(now=1120.0)
        codes = [code for code, _key in page.keys]
        self.assertEqual(codes.count("outside_train_merge"), 1)
        keys = {key for code, key in page.keys if code == "outside_train_merge"}
        self.assertEqual(len(keys), 1, keys)
        self.assertEqual(first["train"]["outside_train"][0]["subject"], "9")
        self.assertEqual(first["train"]["base_ref"], "integration/t")
        self.assertEqual(second["train"]["state"], "started")
        self.wait(hook)


if __name__ == "__main__":
    unittest.main()
