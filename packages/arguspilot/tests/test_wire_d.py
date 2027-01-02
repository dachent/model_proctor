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
import shutil
import tempfile
import time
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
import hosts as host_module  # noqa: E402
import interfaces as ifc  # noqa: E402
import refusal  # noqa: E402
import stop as stop_module  # noqa: E402
import train as t  # noqa: E402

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
        self.repo = "org/name"
        self.base_sha = "b" * 40
        self.author_id = "1"
        self.approvals = ()
        self.mergeable = True
        self.merge_sha = "c" * 40


class Host:
    """A code host's reads for one branch, and no writes.

    `list_prs` answers the OPEN side, as the shipped hosts do; `merged` is the
    merged side `merged_into` answers, so a test cannot put a merged PR where a
    real host would never list it.
    """

    def __init__(self, prs, merged=()):
        self.prs = list(prs)
        self.merged = list(merged)
        self.reads = []

    def list_prs(self, base_ref):
        self.reads.append(("list_prs", base_ref))
        return list(self.prs)

    def merged_into(self, base_ref, since=None):
        self.reads.append(("merged_into", base_ref, since))
        out = []
        for one in self.merged:
            stamped = getattr(one, "merged_at", "") or ""
            if since and stamped and stamped < since:
                continue
            if one.base_ref not in ("t", base_ref):
                continue
            out.append(one)
        return tuple(out)

    def pr_state(self, number):
        for one in self.prs:
            if one.number == int(number):
                return one
        raise ifc.InterfaceRefused("CodeHost", "pr_state", ifc.ADAPTER_UNKNOWN,
                                   "no such PR")

    def read_settings(self, ref):
        return ()

    #: The runs the host has per head: (repo, sha) -> a green run's id.
    runs = {}

    def runs_for_commit(self, repo, sha):
        run_id = self.runs.get((repo, sha))
        if run_id is None:
            return ()
        return (ifc.RunView(run_id=run_id, sha=sha, status="success",
                            jobs=("suites",)),)


class Page:
    """The hook's page sink, with `pages.page`'s one-key-one-page rule."""

    def __init__(self):
        self.keys = []

    def __call__(self, reason, key):
        if key in [one[1] for one in self.keys]:
            return reason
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
        self.addCleanup(shutil.rmtree, folder, True)
        remote, sha = bare_repo(folder)
        work = os.path.join(folder, "scratch")
        os.makedirs(work)
        # the merged side, where a real host states it — list_prs answers the
        # OPEN side, so a merged PR there would be a row no host lists
        merged = Pr(9, "refs/heads/pr/9", "9" * 40, state="merged")
        merged.merged_at = "2026-01-01T00:00:00Z"
        open_one = Pr(1, "refs/heads/pr/1", sha)
        host = Host([open_one], merged=[merged])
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
        # the watermark is in the shipped state file: the next governor reads
        # the merged side only from there, never from zero
        again = self.hook(host, {"branch": "integration/t", "app": "svc-bvh-gov",
                                 "remote": remote, "work": work,
                                 "run_cmd": "python -c pass", "land": False})
        self.assertEqual(host_module.stamp(again._merged_through.get("integration/t")),
                         host_module.stamp("2026-01-01T00:00:00Z"),
                         again._merged_through)


class Sink:
    """`pages.page`'s own rule, kept across hooks: one page per key, ever."""

    def __init__(self, path=None):
        self.path = path
        self.keys = []
        if path is not None and os.path.isfile(str(path)):
            with open(str(path), encoding="utf-8") as handle:
                self.keys = list(json.load(handle))

    def __call__(self, reason, key):
        if key in self.keys:
            return reason
        self.keys.append(key)
        if self.path is not None:
            with open(str(self.path), "w", encoding="utf-8",
                      newline="\n") as handle:
                handle.write(json.dumps(self.keys))
        return reason


class Killed(BaseException):
    """A governor killed between a queued page and the state save."""


class MergedSide(gov_kit.GovCase):
    """MRG-3: the merged side of the **shipped** hosts, read on every tick.

    `list_prs` answers the open side, so the feed the bar used to read can never
    hold a merge. Every case here drives `Hook.tick` over the platform double
    behind the real `GitHubHost`/`BitbucketHost`: the walk's order and its bound,
    the starting point of the first read, what a landed merge costs, and the
    watermark that only moves after a completed read.
    """

    def train_block(self, base, state_root):
        """The train block this dialect's hook is built with (one place)."""
        return {"branch": base, "app": "svc-bvh-gov", "remote": "r",
                "work": os.path.join(str(state_root), "train-work"),
                "run_cmd": "python -c pass", "land": False}

    def scope_of(self, saved, base, state_root):
        """The bar's own facts for this repository and base, as the file keeps them.

        `landed`, `merged_from` and `merged_through` live under the digest of the
        repository and base they belong to (`bar/train.records_home`), so a node
        that reads the saved file asks the product for that digest.
        """
        import train as train_module
        digest = train_module.records_home(self.train_block(base, state_root))
        return (saved.get("scopes") or {}).get(digest) or {}

    def hook(self, host, base, state_root, sink):
        config = {"bar": {"account": "acct-gov", "bases": [], "refs": [],
                          "train": self.train_block(base, state_root)}}
        return bar_hook.build(json.loads(json.dumps(config)), host=host,
                              state_root=str(state_root), conn=self.conn,
                              page=sink)

    def world(self, dialect):
        import platform_double
        state = platform_double.platform()
        if dialect == "github":
            base = platform_double.BASE_BRANCH
            host = host_module.GitHubHost(platform_double.github(state),
                                          platform_double.REPO,
                                          principal=platform_double.APP)
        else:
            base = "release-1"
            state.branches[base] = platform_double.BASE_SHA
            host = host_module.BitbucketHost(platform_double.bitbucket(state),
                                             platform_double.REPO,
                                             principal="acc-gov")
        return state, host, base

    def merge(self, state, base, when, head=None):
        """One PR merged into `base` at `when`: the state carries its own times."""
        head = head or "step/%d" % (len(state.prs) + 1,)
        # a sha of one repeated hex digit: the double resolves a 12-char prefix,
        # and an all-zero prefix is the platform's own "no commit" sentinel
        sha = (("%x" % (len(state.prs) + 1)) * 40)[:40]
        state.commits[sha] = {"tree": "tree-head", "message": "a change",
                              "parents": [base]}
        state.branches[head] = sha
        number = state.add_pr(head, base, "a change outside the train", "")
        state.merge_now(number, merged_at=when)
        return number

    def root(self):
        folder = tempfile.mkdtemp(prefix="wire-d-merged-")
        self.addCleanup(shutil.rmtree, folder, True)
        state_root = os.path.join(folder, "state")
        os.makedirs(state_root)
        return folder, state_root

    def moment(self, text):
        return host_module.stamp(text).timestamp()

    def lined(self, out):
        return [str(one.get("subject"))
                for one in out.get("merged_outside") or []]

    def one_dialect(self, dialect):
        state, host, base = self.world(dialect)
        number = self.merge(state, base, "2026-12-28T00:00:00Z")
        folder, state_root = self.root()
        sink = Sink(os.path.join(folder, "pages.json"))
        hook = self.hook(host, base, state_root, sink)
        # a PR merged into this base is not on the open side a real host lists
        self.assertNotIn(number, [one.number for one in host.list_prs(base)])
        first = hook.tick(now=self.moment("2026-12-27T00:00:00Z"))
        self.assertEqual(self.lined(first), [str(number)])
        self.assertEqual(
            [str(one.get("subject"))
             for one in (first["train"] or {}).get("outside_train") or ()],
            [str(number)], "the train's own answer carries it too")
        self.assertEqual(len(sink.keys), 1, sink.keys)
        # r1: this page used to carry a stem (`outside_train:<n>`) the real
        # writer refuses; it now carries the gov/ key, and the stem still names
        # the condition inside it
        self.assertTrue(sink.keys[0].startswith(
            "bvh:page:bar:outside_train_merge:"), sink.keys)
        # the watermark is a fact of the state file: a second tick reads from it
        again = self.hook(host, base, state_root, sink)
        second = again.tick(now=self.moment("2026-12-27T01:00:00Z"))
        self.assertEqual(self.lined(second), [str(number)],
                         "the row is read again from the inclusive bound")
        self.assertEqual(len(sink.keys), 1, "and it is never a second page")
        # r1: the page's key is the gov/ one -- a `bvh:` intent id built from
        # the reason (`_page_key`), so the writer accepts it; the stem
        # `outside_train` still names the condition, and the PR it is about
        # travels in the digest
        self.assertTrue(sink.keys[0].startswith(
            "bvh:page:bar:outside_train_merge:"), sink.keys)

    def test_github(self):
        self.one_dialect("github")

    def test_bitbucket(self):
        self.one_dialect("bitbucket")

    def test_a_merge_while_the_train_runs_waits_for_its_record(self):
        """The train's own merge is on the host before it is in its record."""
        state, host, base = self.world("github")
        folder, state_root = self.root()
        sink = Sink(os.path.join(folder, "pages.json"))
        hook = self.hook(host, base, state_root, sink)
        hook._train = lambda: ({"state": "running", "batches": []}, ())
        hook.tick(now=self.moment("2026-12-27T00:00:00Z"))
        ours = self.merge(state, base, "2026-12-27T00:05:00Z")
        other = self.merge(state, base, "2026-12-27T00:06:00Z")
        held = hook.tick(now=self.moment("2026-12-27T00:10:00Z"))
        self.assertEqual(self.lined(held), [])
        self.assertEqual(sink.keys, [])

        def recorded():
            hook._landed.add(ours)
            return {"batches": [{"merges": [ours]}]}, ()
        hook._train = recorded
        out = hook.tick(now=self.moment("2026-12-27T00:20:00Z"))
        self.assertEqual(self.lined(out), [str(other)])
        self.assertEqual(len(sink.keys), 1, sink.keys)

    def test_the_first_read_pages_nothing_older_than_its_start(self):
        """Point 2: the first read is a starting point, not the history."""
        state, host, base = self.world("github")
        old = self.merge(state, base, "2026-12-01T00:00:00Z")
        folder, state_root = self.root()
        sink = Sink(os.path.join(folder, "pages.json"))
        hook = self.hook(host, base, state_root, sink)
        # the governor's own clock is past the merge: it is history, not news
        first = hook.tick(now=self.moment("2026-12-27T00:00:00Z"))
        self.assertEqual(self.lined(first), [], first.get("merged_outside"))
        self.assertEqual(sink.keys, [])
        self.assertEqual(
            hook._merged_from.get(base),
            host_module.iso_at(self.moment("2026-12-27T00:00:00Z")),
            "the starting point is this read's own instant")
        # a merge after the starting point is news, and only that one is
        later = self.merge(state, base, "2026-12-29T00:00:00Z")
        second = hook.tick(now=self.moment("2026-12-30T00:00:00Z"))
        self.assertEqual(self.lined(second), [str(later)])
        self.assertNotIn(str(old), self.lined(second))

    def test_an_old_merge_with_a_fresh_comment_does_not_end_the_walk(self):
        """Point 1: the walk ends on `updated`, a skip on the merge time."""
        state, host, base = self.world("github")
        old = self.merge(state, base, "2026-12-01T00:00:00Z")
        new = self.merge(state, base, "2026-12-20T00:00:00Z")
        # a comment on the oldest one puts it on top of the updated order
        state.touch(old, "2026-12-30T00:00:00Z")
        folder, state_root = self.root()
        sink = Sink(os.path.join(folder, "pages.json"))
        hook = self.hook(host, base, state_root, sink)
        hook._merged_from[base] = host_module.iso_at("2026-12-10T00:00:00Z")
        out = hook.tick(now=self.moment("2026-12-31T00:00:00Z"))
        self.assertEqual(self.lined(out), [str(new)],
                         "the newer merge behind the fresh comment is missed")

    def test_a_closed_pr_without_a_merge_costs_no_read(self):
        state, host, base = self.world("github")
        self.merge(state, base, "2026-12-28T00:00:00Z")
        closed = "step/closed"
        state.branches[closed] = state.branches[base]
        number = state.add_pr(closed, base, "never landed", "")
        state.prs[number] = dict(state.prs[number], state="closed")
        folder, state_root = self.root()
        sink = Sink(os.path.join(folder, "pages.json"))
        hook = self.hook(host, base, state_root, sink)
        hook.tick(now=self.moment("2026-12-27T00:00:00Z"))
        reads = [url for method, url in state.calls
                 if method == "GET"
                 and url.rstrip("/").endswith("/pulls/%d" % number)]
        self.assertEqual(reads, [], "a closed row cost a pr_state read")

    def report(self, state_root, folder, batches, name="train-report"):
        """The run's marker and its printed report: what the tick was left with.

        The marker names a run the way `bar/train.start_script` writes one -- a
        positive pid, the instant it began and the report it prints to -- because
        a marker without those fields is unreadable and held (`_marker_problem`).
        The pid is this process's with no creation time, so `gov/stop.alive`
        reads it as a process that is not this one.
        """
        path = os.path.join(folder, "%s-%d.json" % (name, len(os.listdir(folder))))
        Path(path).write_text(json.dumps(
            {"state": "done", "batches": batches, "landed": []}),
            encoding="utf-8")
        Path(state_root, "train-run.json").write_text(json.dumps(
            {"pid": os.getpid(), "created_at": None, "started_at": 1.0,
             "timeout_s": 0, "exit_code": 0, "report": path, "stderr": ""}),
            encoding="utf-8")

    def land(self, state_root, base, numbers, folder):
        """One landed batch, as the train writes it: a record, and the run's marker.

        LED-4: the record is the evidence, so the fixture writes what the train
        writes -- `merge_train.RecordStore`, in the folder the shipped command
        writes it to (`<work>/records`), with the fields the landing sets. The
        printed report this run left says nothing landed: a report alone must not
        be a landing here either.
        """
        import merge_train as merge_train_module
        import train as train_module
        store = merge_train_module.RecordStore(
            train_module.records_of(self.train_block(base, state_root)))
        store.begin({
            "batch": 1, "base_ref": base, "base_sha": None, "state": "landed",
            "landed": True, "void": False, "dry_run": False,
            "merges": [{"number": number} for number in numbers],
            "would_merge": list(numbers), "composed_sha": None,
            "composed_tree": None, "readback": {"on_base": True}})
        self.report(state_root, folder, [])

    def test_a_batch_that_landed_nothing_does_not_claim_its_candidates(self):
        """`merges: []` is the record's own answer: its candidates are not it."""
        state, host, base = self.world("github")
        number = self.merge(state, base, "2026-12-28T00:00:00Z")
        folder, state_root = self.root()
        sink = Sink(os.path.join(folder, "pages.json"))
        hook = self.hook(host, base, state_root, sink)
        hook._merged_from[base] = host_module.iso_at("2026-12-01T00:00:00Z")
        self.report(state_root, folder,
                    [{"state": "landed", "merges": [], "landed_numbers": [],
                      "prs": [{"number": number}]}])
        out = hook.tick(now=self.moment("2026-12-27T00:00:00Z"))
        self.assertEqual(hook._landed, set(),
                         "the batch's candidates were read as landed")
        self.assertEqual(self.lined(out), [str(number)])

    def test_a_landed_merge_is_never_paged_outside_across_batches_and_restarts(self):
        """Point 3: the comparison is with everything the train ever landed."""
        state, host, base = self.world("github")
        five = self.merge(state, base, "2026-12-02T00:00:00Z")
        folder, state_root = self.root()
        sink = Sink(os.path.join(folder, "pages.json"))
        hook = self.hook(host, base, state_root, sink)
        hook._merged_from[base] = host_module.iso_at("2026-12-01T00:00:00Z")
        self.land(state_root, base, [five], folder)
        out = hook.tick(now=self.moment("2026-12-03T00:00:00Z"))
        self.assertEqual(self.lined(out), [])
        # a second batch in another process: the state file carries the first
        other = self.hook(host, base, state_root, sink)
        six = self.merge(state, base, "2026-12-04T00:00:00Z")
        self.land(state_root, base, [six], folder)
        out = other.tick(now=self.moment("2026-12-05T00:00:00Z"))
        self.assertEqual(self.lined(out), [], "a landed merge read as outside")
        # a merge by hand, between the batches, is the one page
        seven = self.merge(state, base, "2026-12-04T12:00:00Z")
        out = other.tick(now=self.moment("2026-12-06T00:00:00Z"))
        self.assertEqual(self.lined(out), [str(seven)])
        third = self.hook(host, base, state_root, sink)
        out = third.tick(now=self.moment("2026-12-07T00:00:00Z"))
        self.assertEqual(self.lined(out), [str(seven)],
                         "one page, after a restart")
        self.assertEqual(len(sink.keys), 1, sink.keys)

    def test_a_landed_batch_attributes_its_merges_and_the_fact_survives_a_restart(self):
        # LED-4#5, its own node: the attribution itself, not only its
        # consequence. `_batch_numbers` names the numbers a batch's `merges`
        # landed, `_train` adds them to `_landed`, `_save` writes them to the
        # bar's `landed`, and the next process reads that list back. Cut any of
        # those three and this node is red where the "never paged outside"
        # nodes could still pass by reading nothing.
        state, host, base = self.world("github")
        five = self.merge(state, base, "2026-12-02T00:00:00Z")
        folder, state_root = self.root()
        sink = Sink(os.path.join(folder, "pages.json"))
        hook = self.hook(host, base, state_root, sink)
        hook._merged_from[base] = host_module.iso_at("2026-12-01T00:00:00Z")
        self.land(state_root, base, [five], folder)
        hook.tick(now=self.moment("2026-12-03T00:00:00Z"))
        self.assertEqual(hook._landed, {five},
                         "the batch's record named a merge and it was not kept")
        saved = json.loads(Path(state_root, "bar-drift.json").read_text(
            encoding="utf-8"))["bar"]
        self.assertIn(five, [int(one) for one in
                             (self.scope_of(saved, base, state_root)
                              .get("landed") or ())],
                      "the attribution was not written for the next process")
        after = self.hook(host, base, state_root, sink)
        after.tick(now=self.moment("2026-12-03T01:00:00Z"))
        self.assertIn(five, after._landed,
                      "a restarted governor did not read the landed fact back")

    def test_a_landing_printed_only_in_a_report_lands_nothing(self):
        """r1: the report is not the evidence -- a printed landing is no landing.

        The run below left a report whose batch says `landed` and names a merge,
        and no batch record on disk. Before LED-4 the report was read and that
        merge was kept; now the record is the only evidence, so nothing is kept
        and the merge the report claims is read as one outside the train.
        """
        state, host, base = self.world("github")
        number = self.merge(state, base, "2026-12-28T00:00:00Z")
        folder, state_root = self.root()
        sink = Sink(os.path.join(folder, "pages.json"))
        hook = self.hook(host, base, state_root, sink)
        hook._merged_from[base] = host_module.iso_at("2026-12-01T00:00:00Z")
        self.report(state_root, folder,
                    [{"state": "landed", "merges": [{"number": number}]}])
        out = hook.tick(now=self.moment("2026-12-27T00:00:00Z"))
        self.assertEqual(hook._landed, set(),
                         "a landing printed only in a report was kept: %r"
                         % (hook._landed,))
        self.assertEqual(self.lined(out), [str(number)],
                         "the merge the report claimed is not read as outside")

    def test_a_kill_between_the_page_and_the_save_loses_nothing(self):
        """Point 5: the watermark moves after the pages, and the key is stable."""
        state, host, base = self.world("github")
        number = self.merge(state, base, "2026-12-28T00:00:00Z")
        folder, state_root = self.root()
        sink = Sink(os.path.join(folder, "pages.json"))

        def killed(reason, key):
            sink(reason, key)
            raise Killed()

        hook = self.hook(host, base, state_root, sink)
        hook.page = killed
        with self.assertRaises(Killed):
            hook.tick(now=self.moment("2026-12-27T00:00:00Z"))
        state_file = Path(state_root, "bar-drift.json")
        saved = (json.loads(state_file.read_text(encoding="utf-8"))["bar"]
                 if state_file.exists() else {})
        self.assertEqual((self.scope_of(saved, base, state_root)
                          .get("merged_through", {})), {},
                         "the watermark moved before the state was saved")
        again = self.hook(host, base, state_root, sink)
        out = again.tick(now=self.moment("2026-12-27T01:00:00Z"))
        self.assertEqual(self.lined(out), [str(number)], "the merge was lost")
        self.assertEqual(len(sink.keys), 1, sink.keys)

    def test_a_microsecond_stamp_from_another_offset_is_a_later_time(self):
        """Point 5: two words for two instants compare as times, not as text."""
        state, host, base = self.world("bitbucket")
        plain = self.merge(state, base, "2026-12-27T23:00:00Z")
        later = self.merge(state, base, "2026-12-28T00:00:00.500000+00:00")
        folder, state_root = self.root()
        sink = Sink(os.path.join(folder, "pages.json"))
        hook = self.hook(host, base, state_root, sink)
        hook._merged_from[base] = host_module.iso_at("2026-12-01T00:00:00Z")
        # the fact as GitHub states it, against a row as Bitbucket states it:
        # as text, `...T00:00:00.500000+00:00` sorts BEFORE `...T00:00:00Z`
        hook._merged_through[base] = "2026-12-28T00:00:00Z"
        out = hook.tick(now=self.moment("2026-12-29T00:00:00Z"))
        self.assertEqual(self.lined(out), [str(later)],
                         "a half-second later merge read as older than the bound")
        self.assertNotIn(str(plain), self.lined(out))


class LandThroughTheTick(TrainTick):
    """MRG-3 S5: a batch that LANDS through the tick — compose, eject, recompose.

    Every tick test before this one is a dry run with a single PR; the train's own
    rules (a conflicting PR left out at once, the rest composed again, one batch
    pushed) were only exercised by `core/merge_train.py`'s own tests. Here two PRs
    reach the queue through `Hook.tick`, the second conflicts with the first, and
    the batch that lands is the one composed again without it.
    """

    def conflicting_repo(self, folder):
        """A bare remote with the base, pr/1 and a pr/2 that edits the same line."""
        remote, sha = bare_repo(folder)
        work = os.path.join(folder, "work")
        base = git(work, "rev-parse", "integration/t")
        git(work, "checkout", "-q", "-b", "pr/2", base)
        Path(work, "src.py").write_text("print('the other change')\n",
                                        encoding="utf-8")
        git(work, "add", "-A")
        git(work, "commit", "-q", "-m", "a change to the same line")
        git(work, "push", "-q", "origin", "pr/2")
        return remote, sha, git(work, "rev-parse", "HEAD")

    def test_a_conflicting_pr_is_ejected_and_the_rest_lands(self):
        folder = tempfile.mkdtemp(prefix="wire-d-land-")
        self.addCleanup(shutil.rmtree, folder, True)
        remote, one_sha, two_sha = self.conflicting_repo(folder)
        work = os.path.join(folder, "scratch")
        os.makedirs(work)
        host_runs = {}
        # the run each PR entered on: a green answer on its own head
        runs_dir = os.path.join(folder, "runs")
        os.makedirs(runs_dir)
        for number, sha in ((1, one_sha), (2, two_sha)):
            run_id = "run-%d" % (number,)
            host_runs[("org/name", sha)] = run_id
            Path(runs_dir, run_id + ".json").write_text(json.dumps(
                {"run_id": run_id, "sha": sha, "status": "success",
                 "log": "green"}), encoding="utf-8")
        Host.runs = host_runs
        host = self.host_with([Pr(1, "pr/1", one_sha),
                               Pr(2, "pr/2", two_sha)])
        hook = self.hook(host, {"branch": "integration/t", "app": "svc-bvh-gov",
                                "remote": remote, "work": work,
                                "run_cmd": "python -c pass", "land": True,
                                "runs": runs_dir,
                                "lease": os.path.join(folder, "train-lease.json")})
        first = hook.tick(now=1000.0)
        self.assertEqual(first["train"]["state"], "started", first["train"])
        self.wait(hook)
        report = hook.tick(now=1060.0)["train"]
        self.assertFalse(report.get("dry_run"), report)
        self.assertIn([1], report.get("landed") or [], report)
        batch = (report.get("batches") or [])[0]
        self.assertEqual(batch.get("state"), "landed", batch)
        decisions = {one["number"]: one["decision"] for one in batch["prs"]}
        self.assertIn("conflict", decisions[2], decisions)
        self.assertEqual(batch["merges"][0]["number"], 1, batch["merges"])
        # the batch that landed is one ref, tested once, composed again without
        # pr/2 — and the integration branch moved by the platform's merge, not
        # by the train, so the batch ref is what the train pushed
        pushes = report.get("pushes") or []
        self.assertEqual(len(pushes), 1, pushes)
        self.assertTrue(pushes[0]["ref"].startswith("train/"), pushes)
        self.assertEqual(git(remote, "rev-parse",
                             "refs/heads/%s" % pushes[0]["ref"]),
                         pushes[0]["sha"])
        self.assertIn("print('ok')",
                      git(remote, "show", "%s:src.py" % pushes[0]["ref"]),
                      "pr/1's change is in the batch")
        self.assertTrue(report["batches"][0]["readback"]["on_base"],
                        report["batches"][0]["readback"])


class Child(unittest.TestCase):
    """The train's child: stderr apart, one run at a time, a kill that reaches
    the run command's children, an exit code that decides done from failed."""

    SCRIPT = ("import json, os, subprocess, sys, time\n"
              "child = subprocess.Popen([sys.executable, '-c',\n"
              "    'import time; time.sleep(30)'])\n"
              "handle = open(os.path.join(os.path.dirname(__file__), 'pids.json'), 'w')\n"
              "handle.write(json.dumps([os.getpid(), child.pid]))\n"
              "handle.close()\n"
              "sys.stderr.write('warning: a child is running\\n')\n"
              "time.sleep(30)\n")

    def body(self, folder, run_cmd="python -c pass"):
        return {"branch": "integration/t", "app": "svc-bvh-gov",
                "remote": os.path.join(folder, "remote.git"),
                "work": folder, "run_cmd": run_cmd, "land": False}

    def test_a_warning_on_stderr_does_not_spoil_the_report(self):
        import sys as _sys
        folder = tempfile.mkdtemp(prefix="wire-child-")
        self.addCleanup(shutil.rmtree, folder, True)

        def starter(argv, **kwargs):
            return subprocess.Popen(
                [_sys.executable, "-c",
                 "import json, sys; sys.stderr.write('warning: noisy\\n'); "
                 "print(json.dumps({'base_ref': 'integration/t'}))"],
                **kwargs)

        proc = t.start_script(self.body(folder), os.path.join(folder, "q.json"),
                              folder, starter=starter)
        proc.wait(timeout=60)
        state, report, why, code = t.read_script(
            folder, alive=lambda identity: False, exit_code=proc.returncode)
        self.assertEqual(state, "done", why)
        self.assertEqual(report["base_ref"], "integration/t")
        with open(json.loads(Path(os.path.join(folder, t.RUN_NAME)).read_text(
                encoding="utf-8"))["stderr"], encoding="utf-8") as one:
            self.assertIn("warning: noisy", one.readline())

    def test_one_train_at_a_time_across_a_restart(self):
        folder = tempfile.mkdtemp(prefix="wire-one-")
        self.addCleanup(shutil.rmtree, folder, True)
        remote, sha = bare_repo(folder)
        work = os.path.join(folder, "work")
        path = os.path.join(work, "slow.py")
        with open(path, "w", encoding="utf-8", newline="\n") as handle:
            handle.write("import time\ntime.sleep(6)\n")
        body = self.body(folder, run_cmd="python " + path)
        body.update(remote=remote, work=work)
        first = t.start_script(body, os.path.join(folder, "q.json"), folder,
                               timeout_s=60)
        marker = os.path.join(folder, t.RUN_NAME)
        with open(marker, encoding="utf-8") as handle:
            seen = json.load(handle)
        # a restarted governor: a new reader, no handle on the child
        state, _report, why, _code = t.read_script(
            folder, alive=self.alive_with(stop_module.alive))
        self.assertIn(state, ("running", "timeout"), why)
        self.assertTrue(os.path.isfile(marker), "the marker stays while it lives")
        with open(marker, encoding="utf-8") as handle:
            self.assertEqual(json.load(handle)["pid"], seen["pid"])
        first.wait(timeout=60)

    def test_a_reused_pid_is_not_ours(self):
        import os as _os
        import sys as _sys
        folder = tempfile.mkdtemp(prefix="wire-pid-")
        self.addCleanup(shutil.rmtree, folder, True)
        marker = os.path.join(folder, t.RUN_NAME)
        with open(marker, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(json.dumps({"pid": _os.getpid(), "created_at": "1",
                                     "started_at": 0, "timeout_s": 60,
                                     "report": "", "stderr": ""}))
        state, _report, _why, _code = t.read_script(
            folder, alive=stop_module.alive)
        self.assertNotEqual(state, "running",
                            "a pid with another creation time is not ours")

    def test_the_kill_reaches_the_run_commands_children(self):
        import sys as _sys
        folder = tempfile.mkdtemp(prefix="wire-tree-")
        self.addCleanup(shutil.rmtree, folder, True)
        script = os.path.join(folder, "hang.py")
        with open(script, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(self.SCRIPT)
        proc = stop_module.start(
            [_sys.executable, script], cwd=folder,
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.addCleanup(lambda: stop_module.kill_tree(proc))
        pids_file = os.path.join(folder, "pids.json")
        for _ in range(100):
            if os.path.isfile(pids_file) and os.path.getsize(pids_file):
                break
            time.sleep(0.1)
        with open(pids_file, encoding="utf-8") as handle:
            pids = json.load(handle)
        self.assertEqual(len(pids), 2)
        self.assertTrue(stop_module.kill_tree(proc))
        time.sleep(0.5)
        for pid in pids:
            self.assertFalse(stop_module.alive(
                ifc.ProcessIdentity(pid, ifc.process_creation_time(pid))),
                "pid %d outlived the kill" % pid)

    @staticmethod
    def alive_with(rule):
        return rule


if __name__ == "__main__":
    unittest.main()
